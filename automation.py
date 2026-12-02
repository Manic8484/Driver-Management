"""Scheduled driver housekeeping. No Freedom API; uses mirrored job snapshots.

All writes are transactional. The caller provides an operations DB connection.
"""
import os
import re
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from html import unescape

LONDON = ZoneInfo('Europe/London')
ACTIVE = ('UNAVAILABLE', 'AVAILABLE', 'BREAK')
OFF_TYPES = ('DAY_OFF', 'HOLIDAY', 'SICKNESS')


def snapshot_identity(raw):
    """Parse the identity from an actual Freedom snapshot, not the retained job ref.

    Job Monitor's mirror can retain driver_reference when a job is unallocated;
    a blank callsign in the actual snapshot means there is no current assignment.
    Return (known, assigned_ref). Unknown/malformed snapshots are not evidence.
    """
    if not isinstance(raw, str):
        return False, None
    value = unescape(raw)
    value = re.sub(r'(?i)<br\s*/?>|</p\s*>|</div\s*>', '\n', value)
    value = re.sub(r'<[^>]+>', '', value)
    fields = {}
    for line in value.splitlines():
        m = re.match(r'^\s*(Driver Reference|Driver Callsign|Cancelled)\s*:\s*(.*?)\s*$', line, re.I)
        if m:
            fields[m[1].lower()] = m[2]
    if 'driver callsign' not in fields:
        return False, None
    cancelled = False
    for fmt in ('%d %b %Y %H:%M','%d %b %y %H:%M:%S','%d %b %Y %H:%M:%S'):
        try:
            datetime.strptime(fields.get('cancelled',''),fmt)
            cancelled = True
            break
        except ValueError:
            pass
    if not fields['driver callsign'] or cancelled:
        return True, None
    ref = fields.get('driver reference', '')
    if not ref or '[' in ref or '[' in fields['driver callsign']:
        return False, None
    return True, ref


def uk_day(at):
    return at.astimezone(LONDON).date()


def day_bounds(day):
    return (datetime.combine(day, time.min, LONDON),
            datetime.combine(day + timedelta(days=1), time.min, LONDON))


def session_anchor(s):
    """last_logon_at is the current session anchor; preserve across repeat logons.

    V02 allowed repeated logons to reset this field. Existing rows cannot be
    repaired perfectly without reconstructing history; fall back when absent.
    """
    a = s.get('last_logon_at')
    off = s.get('last_logoff_at')
    if a and (not off or a >= off):
        return a
    return s.get('status_since') or s.get('last_event_at')


def next_session_anchor(s, new, at):
    if new not in ACTIVE:
        return s.get('last_logon_at')
    if s.get('current_status') not in ACTIVE:
        return at
    return session_anchor(s) or at


def schedule(c, ref, day, duty_type):
    row = c.execute('''SELECT schedule_type, expected_start, expected_finish
        FROM public.driver_duty_schedule WHERE driver_reference=%s AND duty_date=%s''', (ref, day)).fetchone()
    if row and row['schedule_type'] in OFF_TYPES:
        return None, None, True
    pattern = None
    if duty_type == 'REGULAR':
        pattern = c.execute('''SELECT start_time, finish_time FROM public.driver_duty_patterns
            WHERE driver_reference=%s AND day_of_week=%s AND is_active''', (ref, day.isoweekday())).fetchone()
    start = (row or {}).get('expected_start') or (pattern or {}).get('start_time')
    finish = (row or {}).get('expected_finish') or (pattern or {}).get('finish_time')
    return start, finish, False


def lock_driver(c, ref):
    d = c.execute('SELECT * FROM public.drivers WHERE driver_reference=%s AND is_active FOR UPDATE', (ref,)).fetchone()
    if not d:
        return None, None
    c.execute('INSERT INTO public.driver_current_status(driver_reference) VALUES (%s) ON CONFLICT DO NOTHING', (ref,))
    s = c.execute('SELECT * FROM public.driver_current_status WHERE driver_reference=%s FOR UPDATE', (ref,)).fetchone()
    return d, s


def job_is_live(c, job_ref, ref, day, allocated_at):
    lo, hi = day_bounds(day)
    # Re-check the current assignment, not just a historic snapshot. Missing
    # stops are conservatively treated as incomplete (mirroring may be delayed).
    return c.execute('''SELECT 1 FROM public.freedom_jobs j
        WHERE j.job_ref=%s AND j.driver_reference=%s
          AND NULLIF(btrim(j.driver_callsign),'') IS NOT NULL AND j.cancelled_at IS NULL
          AND ((j.booked_at >= %s AND j.booked_at < %s)
             OR EXISTS (SELECT 1 FROM public.freedom_stops t WHERE t.job_ref=j.job_ref
                        AND t.required_from >= %s AND t.required_from < %s)
             OR (j.booked_at IS NULL AND j.last_received_at >= %s AND j.last_received_at < %s))
          AND (NOT EXISTS (SELECT 1 FROM public.freedom_stops t WHERE t.job_ref=j.job_ref)
               OR EXISTS (SELECT 1 FROM public.freedom_stops t WHERE t.job_ref=j.job_ref
                           AND (t.date_completed IS NULL OR t.date_completed >= %s)))''',
        (job_ref, ref, lo, hi, lo, hi, lo, hi, allocated_at)).fetchone() is not None


def has_work(c, ref, day):
    lo, hi = day_bounds(day)
    return c.execute('''SELECT 1 FROM public.freedom_jobs j
        WHERE j.driver_reference=%s AND NULLIF(btrim(j.driver_callsign),'') IS NOT NULL
          AND j.cancelled_at IS NULL
          AND ((j.booked_at >= %s AND j.booked_at < %s)
             OR EXISTS (SELECT 1 FROM public.freedom_stops t WHERE t.job_ref=j.job_ref
                        AND t.required_from >= %s AND t.required_from < %s)
             OR (j.booked_at IS NULL AND j.last_received_at >= %s AND j.last_received_at < %s))
          AND (NOT EXISTS (SELECT 1 FROM public.freedom_stops t WHERE t.job_ref=j.job_ref)
               OR EXISTS (SELECT 1 FROM public.freedom_stops t WHERE t.job_ref=j.job_ref AND t.date_completed IS NULL))
        LIMIT 1''', (ref, lo, hi, lo, hi, lo, hi)).fetchone() is not None


def allocate(c, e, ref, now):
    at = e['received_at']
    if not at or at > now or uk_day(at) != uk_day(now):
        return 'NOT_TODAY'
    d, s = lock_driver(c, ref)
    if not d:
        return 'UNKNOWN_DRIVER'
    day = uk_day(at)
    if not job_is_live(c, e['job_ref'], ref, day, at):
        return 'NO_CURRENT_TODAY_WORK'
    start, finish, off = schedule(c, ref, day, d['duty_type'])
    if off:
        return 'BOOKED_OFF'
    if start and at < datetime.combine(day, start, LONDON):
        return 'BEFORE_SHIFT'
    if not start and d['duty_type'] != 'ADHOC':
        return 'NO_SCHEDULE'
    old = s['current_status']
    if old == 'BREAK':
        return 'ON_BREAK'
    if old == 'AVAILABLE':
        return 'ALREADY_AVAILABLE'
    # Never overwrite a newer controller/app event. This also prevents a delayed
    # allocation notification from reviving a session that has been logged off.
    if s['last_event_at'] and at <= s['last_event_at']:
        return 'NEWER_STATUS_EXISTS'
    confirmed = s['confirmed_duty_start_at']
    if not confirmed or uk_day(confirmed) != day:
        confirmed = at
    eid = c.execute('''INSERT INTO public.driver_status_events
        (driver_reference,driver_callsign,event_type,source,event_at,effective_at,job_number,
         previous_status,resulting_status,recorded_by,notes)
        VALUES (%s,%s,'AUTO_AVAILABLE','JOB_ALLOCATION',%s,%s,%s,%s,'AVAILABLE','SYSTEM',%s)
        RETURNING event_id''', (ref,d['driver_callsign'],at,at,e['job_ref'],old,
        'New Freedom allocation; allocation timestamp is provisional duty evidence')).fetchone()['event_id']
    c.execute('''UPDATE public.driver_current_status SET current_status='AVAILABLE',previous_status=%s,
        status_since=%s,last_logon_at=%s,break_started_at=NULL,confirmed_duty_start_at=%s,
        last_event_id=%s,last_event_at=%s,updated_at=now() WHERE driver_reference=%s''',
        (old,at,next_session_anchor(s,'AVAILABLE',at),confirmed,eid,at,ref))
    return 'AUTO_AVAILABLE'


def logout(c, d, s, now, reason):
    ref = d['driver_reference']
    note = reason
    if s['current_status'] == 'BREAK':
        note += '; open break automatically closed; review for hours reporting'
    eid = c.execute('''INSERT INTO public.driver_status_events
        (driver_reference,driver_callsign,event_type,source,event_at,effective_at,
         previous_status,resulting_status,recorded_by,notes)
        VALUES (%s,%s,'SYSTEM_LOGOFF','SYSTEM',%s,%s,%s,'LOGGED_OFF','SYSTEM',%s)
        RETURNING event_id''', (ref,d['driver_callsign'],now,now,s['current_status'],note)).fetchone()['event_id']
    # Preserve the day's duty confirmation, for the board and later reporting.
    # SYSTEM_LOGOFF is not a statement of the driver's payable finishing time.
    c.execute('''UPDATE public.driver_current_status SET current_status='LOGGED_OFF',
        previous_status=%s,status_since=%s,last_logoff_at=%s,break_started_at=NULL,
        last_event_id=%s,last_event_at=%s,updated_at=now() WHERE driver_reference=%s''',
        (s['current_status'],now,now,eid,now,ref))


def run(c, now=None):
    now = now or datetime.now(timezone.utc)
    max_hours = int(os.getenv('MAX_DRIVER_SESSION_HOURS','20'))
    if not 1 <= max_hours <= 48:
        raise ValueError('MAX_DRIVER_SESSION_HOURS must be between 1 and 48')
    # A second scheduler invocation should not duplicate work or wait on a long run.
    if not c.execute("SELECT pg_try_advisory_xact_lock(hashtextextended('driver-management-automation-v1',0)) AS locked").fetchone()['locked']:
        return {'busy': True}
    baseline = c.execute('SELECT baseline_event_id FROM public.driver_automation_config WHERE singleton=true').fetchone()
    if not baseline:
        raise RuntimeError('Run V03 migration first')
    # No cursor advancement: a concurrent transaction that commits an earlier ID
    # later is still picked up. Each snapshot is processed only once.
    events = c.execute('''SELECT e.id,e.job_ref,e.raw_payload,e.received_at
        FROM public.freedom_events e
        WHERE e.id > %s AND e.processing_status='PROCESSED'
          AND NOT EXISTS (SELECT 1 FROM public.driver_automation_events a WHERE a.freedom_event_id=e.id)
        ORDER BY e.id LIMIT 500''', (baseline['baseline_event_id'],)).fetchall()
    counts = {}
    for e in events:
        known, ref = snapshot_identity(e['raw_payload'])
        outcome = 'NOT_ALLOCATED' if known else 'UNRECOGNISED_SNAPSHOT'
        if known and ref:
            prev = c.execute('''SELECT raw_payload FROM public.freedom_events
                WHERE job_ref=%s AND id < %s AND processing_status='PROCESSED'
                ORDER BY id DESC LIMIT 1''', (e['job_ref'],e['id'])).fetchone()
            prev_known, prev_ref = snapshot_identity(prev['raw_payload']) if prev else (True, None)
            if not prev_known:
                outcome = 'UNKNOWN_PREVIOUS_ASSIGNMENT'
            elif prev_ref == ref:
                outcome = 'UNCHANGED_ASSIGNMENT'
            else:
                outcome = allocate(c,e,ref,now)
        c.execute('''INSERT INTO public.driver_automation_events
            (freedom_event_id,job_ref,driver_reference,outcome) VALUES (%s,%s,%s,%s)''',
            (e['id'],e['job_ref'],ref,outcome))
        counts[outcome] = counts.get(outcome,0)+1
    refs = c.execute('''SELECT s.driver_reference FROM public.driver_current_status s
        JOIN public.drivers d USING(driver_reference)
        WHERE d.is_active AND s.current_status IN ('UNAVAILABLE','AVAILABLE','BREAK')
        ORDER BY s.driver_reference''').fetchall()
    logouts = {'SHIFT_COMPLETE':0,'MAX_SESSION_DURATION':0}
    for row in refs:
        d,s = lock_driver(c,row['driver_reference'])
        if not d or s['current_status'] not in ACTIVE:
            continue
        anchor = session_anchor(s)
        if not anchor or anchor > now:
            continue
        reason = None
        if now >= anchor.astimezone(timezone.utc) + timedelta(hours=max_hours):
            reason = 'MAX_SESSION_DURATION'
        elif d['duty_type'] == 'REGULAR':
            duty_day = uk_day(anchor)
            start, finish, off = schedule(c,d['driver_reference'],duty_day,d['duty_type'])
            if not off and finish and now >= datetime.combine(duty_day,finish,LONDON):
                if not has_work(c,d['driver_reference'],duty_day) and (duty_day == uk_day(now) or not has_work(c,d['driver_reference'],uk_day(now))):
                    reason = 'SHIFT_COMPLETE'
        if reason:
            logout(c,d,s,now,reason)
            logouts[reason] += 1
    return {'snapshots':len(events),'outcomes':counts,'logouts':logouts}
