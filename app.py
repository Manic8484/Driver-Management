import os, re, hmac
from datetime import datetime, timezone
from html.parser import HTMLParser
from flask import Flask, request, jsonify, g, render_template, redirect, url_for
from board_auth import init_board_auth, BOARD_AUTH_MODE
from automation import run as run_automation, next_session_anchor
from datetime import date, time, timedelta
from zoneinfo import ZoneInfo
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

app = Flask(__name__)
init_board_auth(app)
app.config['MAX_CONTENT_LENGTH'] = 1024 * 1024
EVENTS = {'logon':'LOGON','logoff':'LOGOFF','onbreak':'BREAK_START','offbreak':'BREAK_END'}
class EmailHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True); self.parts=[]
    def handle_data(self, data): self.parts.append(data)
    def handle_starttag(self, tag, attrs):
        if tag in ('br','p','div','tr'): self.parts.append('\n')
    def handle_endtag(self, tag):
        if tag in ('p','div','tr'): self.parts.append('\n')

def parse_body(body):
    if re.search(r'<(?:html|body|br|p|div)\b',body,re.I):
        parser=EmailHTML(); parser.feed(body); body=''.join(parser.parts)
    fields={}
    for line in body.splitlines():
        m=re.match(r'^\s*Driver\s+(Reference|Callsign|Firstname|Lastname|Status)\s*:\s*(.*?)\s*$',line,re.I)
        if m: fields[m[1].lower()]=m[2]
    if not fields.get('reference') or fields.get('status','').lower() not in EVENTS or '[' in fields['reference']:
        raise ValueError('Missing driver reference or invalid driver status')
    return fields

def transition(current, previous, event):
    if event=='LOGON': return current if current in ('AVAILABLE','UNAVAILABLE','BREAK') else 'UNAVAILABLE'
    if event=='LOGOFF': return 'LOGGED_OFF'
    if event=='BREAK_START': return 'BREAK'
    if event=='BREAK_END':
        if current=='BREAK': return previous if previous in ('AVAILABLE','UNAVAILABLE') else 'UNAVAILABLE'
        return current if current in ('AVAILABLE','UNAVAILABLE') else 'UNAVAILABLE'

@app.get('/health')
def health(): return jsonify(status='ok')

@app.post('/form-email')
def ingest():
    token=os.environ.get('INGEST_TOKEN','')
    if not token or not hmac.compare_digest(request.headers.get('X-Ingest-Token','').encode(),token.encode()):
        return jsonify(error='Unauthorized'),401
    try:
        payload=request.get_json(silent=True)
        if not isinstance(payload,dict): raise ValueError('JSON object required')
        mid=payload['message_id']; body=payload['body']; stamp=payload['message_time']
        if not all(isinstance(x,str) and x.strip() for x in (mid,body,stamp)): raise ValueError('Required fields must be nonempty strings')
        at=datetime.fromisoformat(stamp.replace('Z','+00:00'))
        if at.tzinfo is None: raise ValueError('Timestamp requires timezone')
        at=at.astimezone(timezone.utc); f=parse_body(body)
    except (ValueError,KeyError,TypeError) as exc: return jsonify(error=str(exc)),400
    ref=f['reference']; event=EVENTS[f['status'].lower()]
    try:
        with psycopg.connect(
            dbname=os.environ['DATABASE'],
            user=os.environ['DATABASE_USER'],
            password=os.environ['DATABASE_USER_PASSWORD'],
            host=f"/cloudsql/{os.environ['INSTANCE_CONNECTION_NAME']}",
            row_factory=dict_row
        ) as conn:
            with conn.cursor() as cur:
                # Serialize retries by message ID, and all events for a driver by row lock.
                cur.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',(mid,))
                cur.execute('SELECT event_id FROM public.driver_status_events WHERE message_id=%s',(mid,))
                existing=cur.fetchone()
                if existing: return jsonify(duplicate=True,event_id=existing['event_id'])
                cur.execute('''INSERT INTO public.drivers AS d (driver_reference,driver_callsign,driver_firstname,driver_lastname,identity_updated_at)
                    VALUES (%s,%s,%s,%s,%s) ON CONFLICT (driver_reference) DO UPDATE SET
                    driver_callsign=COALESCE(EXCLUDED.driver_callsign,d.driver_callsign),
                    driver_firstname=COALESCE(EXCLUDED.driver_firstname,d.driver_firstname),
                    driver_lastname=COALESCE(EXCLUDED.driver_lastname,d.driver_lastname),identity_updated_at=EXCLUDED.identity_updated_at,updated_at=now()
                    WHERE d.identity_updated_at IS NULL OR EXCLUDED.identity_updated_at>d.identity_updated_at''',
                    (ref,f.get('callsign') or None,f.get('firstname') or None,f.get('lastname') or None,at))
                cur.execute('INSERT INTO public.driver_current_status(driver_reference) VALUES (%s) ON CONFLICT DO NOTHING',(ref,))
                cur.execute('SELECT * FROM public.driver_current_status WHERE driver_reference=%s FOR UPDATE',(ref,)); s=cur.fetchone()
                old=s['current_status']; stale=s['last_event_at'] is not None and at<=s['last_event_at']
                new=old if stale else transition(old,s['previous_status'],event)
                if not stale and old=='LOGGED_OFF' and event in ('BREAK_START','BREAK_END'):
                    # A break notification alone must not revive a logged-off session.
                    new=old
                cur.execute('''INSERT INTO public.driver_status_events(driver_reference,driver_callsign,event_type,source,event_at,effective_at,message_id,previous_status,resulting_status,notes,raw_payload)
                    VALUES (%s,%s,%s,'FREEDOM_EMAIL',%s,%s,%s,%s,%s,%s,%s) RETURNING event_id''',
                    (ref,f.get('callsign'),event,at,None if stale else at,mid,old,new,'Late or equal timestamp; history only' if stale else None,Jsonb(payload)))
                eid=cur.fetchone()['event_id']
                if not stale:
                    changed=old!=new
                    previous=old if changed else s['previous_status']
                    break_at=(at if old!='BREAK' else s['break_started_at']) if new=='BREAK' else None
                    cur.execute('''UPDATE public.driver_current_status SET current_status=%s,previous_status=%s,status_since=%s,last_logon_at=%s,last_logoff_at=%s,break_started_at=%s,last_event_id=%s,last_event_at=%s,updated_at=now() WHERE driver_reference=%s''',
                        (new,previous,at if changed or s['status_since'] is None else s['status_since'],next_session_anchor(s,new,at),at if event=='LOGOFF' else s['last_logoff_at'],break_at,eid,at,ref))
        return jsonify(event_id=eid,driver_reference=ref,status=new,history_only=stale,duplicate=False)
    except Exception:
        app.logger.exception('Driver status ingestion failed')
        return jsonify(error='Ingestion failed'),500

LONDON = ZoneInfo('Europe/London')
def db():
    return psycopg.connect(dbname=os.environ['DATABASE'], user=os.environ['DATABASE_USER'], password=os.environ['DATABASE_USER_PASSWORD'], host=f"/cloudsql/{os.environ['INSTANCE_CONNECTION_NAME']}", row_factory=dict_row, connect_timeout=8)

def actor():
    return f"{BOARD_AUTH_MODE}:{g.board_user['id']}:{g.board_user.get('email') or g.board_user.get('display_name') or ''}"

def serial(rows):
    return [{k:(v.isoformat() if isinstance(v,(datetime,date,time)) else v) for k,v in r.items()} for r in rows]

def payload():
    p=request.get_json(silent=True)
    if not isinstance(p,dict): raise ValueError('JSON object required')
    return p

def hhmm(v):
    return time.fromisoformat(v) if v else None

@app.errorhandler(ValueError)
def bad_value(e): return jsonify(error=str(e)),400

@app.get('/')
def home(): return redirect(url_for('board'))

@app.get('/board')
def board(): return render_template('board.html', mode=BOARD_AUTH_MODE)

@app.get('/api/drivers/status')
def status():
    today=datetime.now(LONDON).date()
    day=date.fromisoformat(request.args.get('date',today.isoformat()))
    with db() as c:
        rows=c.execute('''SELECT d.driver_reference,d.driver_callsign,d.driver_firstname,d.driver_lastname,d.duty_type,d.is_active,d.hours_monitored,
        COALESCE(s.current_status,'UNKNOWN') current_status,s.status_since,s.break_started_at,s.confirmed_duty_start_at,s.last_event_id,
        x.schedule_type,x.notes,
        CASE WHEN x.schedule_type IN ('DAY_OFF','HOLIDAY','SICKNESS') THEN NULL ELSE COALESCE(x.expected_start,p.start_time) END expected_start,
        CASE WHEN x.schedule_type IN ('DAY_OFF','HOLIDAY','SICKNESS') THEN NULL ELSE COALESCE(x.expected_finish,p.finish_time) END expected_finish,
        (
            SELECT max(e.event_at)
            FROM public.driver_status_events e
            WHERE e.driver_reference = d.driver_reference
              AND e.source = 'CONTROLLER'
              AND e.event_type = 'MARK_UNAVAILABLE'
              AND e.event_at >= GREATEST(
                  s.last_logon_at,
                  (%s::date::timestamp AT TIME ZONE 'Europe/London'),
                  (
                      SELECT max(a.event_at)
                      FROM public.driver_status_events a
                      WHERE a.driver_reference = d.driver_reference
                        AND a.resulting_status = 'AVAILABLE'
                        AND a.previous_status IS DISTINCT FROM 'AVAILABLE'
                        AND a.effective_at IS NOT NULL
                  )
              )
        ) AS last_checked_at,
        (SELECT count(*) FROM public.driver_status_queries q WHERE q.driver_reference=d.driver_reference AND q.query_status='OPEN') open_queries
        FROM public.drivers d LEFT JOIN public.driver_current_status s USING(driver_reference)
        LEFT JOIN public.driver_duty_patterns p ON p.driver_reference=d.driver_reference AND p.day_of_week=%s AND p.is_active AND d.duty_type='REGULAR'
        LEFT JOIN public.driver_duty_schedule x ON x.driver_reference=d.driver_reference AND x.duty_date=%s
        WHERE d.is_active ORDER BY d.driver_callsign NULLS LAST,d.driver_firstname,d.driver_reference''',(day,day.isoweekday(),day)).fetchall()
    now=datetime.now(LONDON)
    for r in rows:
        due=r['expected_start'] is not None
        confirmed=r['confirmed_duty_start_at']
        r['overdue']=day==today and due and now.time()>=r['expected_start'] and (r['expected_finish'] is None or now.time()<r['expected_finish']) and (not confirmed or confirmed.astimezone(LONDON).date()!=today) and r['current_status']!='BREAK'
        r['visible']=due or (day==today and r['current_status'] in ('AVAILABLE','UNAVAILABLE','BREAK'))
    return jsonify(date=day.isoformat(),today=today.isoformat(),drivers=serial(rows))

@app.post('/api/drivers/status/update')
def update_status():
    p=payload(); ref=p.get('driver_reference'); event=p.get('event_type'); now=datetime.now(timezone.utc)
    if event not in ('LOGON','LOGOFF','BREAK_START','BREAK_END','CONFIRM_AVAILABLE','MARK_UNAVAILABLE'): raise ValueError('Invalid event')
    effective=now
    if p.get('effective_local'):
        local=datetime.fromisoformat(p['effective_local'])
        if local.tzinfo is not None: raise ValueError('Use UK local time')
        a=local.replace(tzinfo=LONDON,fold=0); b=local.replace(tzinfo=LONDON,fold=1)
        if a.utcoffset()!=b.utcoffset(): raise ValueError('Ambiguous or nonexistent UK time; use explicit offset')
        effective=a.astimezone(timezone.utc)
    if p.get('effective_at'):
        effective=datetime.fromisoformat(p['effective_at'])
        if effective.tzinfo is None: raise ValueError('Timezone required')
    with db() as c:
        d=c.execute('SELECT * FROM public.drivers WHERE driver_reference=%s AND is_active FOR UPDATE',(ref,)).fetchone()
        if not d:return jsonify(error='Driver not found'),404
        c.execute('INSERT INTO public.driver_current_status(driver_reference) VALUES (%s) ON CONFLICT DO NOTHING',(ref,))
        s=c.execute('SELECT * FROM public.driver_current_status WHERE driver_reference=%s FOR UPDATE',(ref,)).fetchone()
        if p.get('last_event_id')!=s['last_event_id']:return jsonify(error='Status changed; refresh and retry'),409
        old=s['current_status']; new={'CONFIRM_AVAILABLE':'AVAILABLE','MARK_UNAVAILABLE':'UNAVAILABLE'}.get(event) or transition(old,s['previous_status'],event)
        confirmed=s['confirmed_duty_start_at']
        if event=='CONFIRM_AVAILABLE' and (not confirmed or confirmed.astimezone(LONDON).date()!=effective.astimezone(LONDON).date()): confirmed=effective
        eid=c.execute('''INSERT INTO public.driver_status_events(driver_reference,driver_callsign,event_type,source,event_at,effective_at,previous_status,resulting_status,recorded_by,notes) VALUES (%s,%s,%s,'CONTROLLER',%s,%s,%s,%s,%s,%s) RETURNING event_id''',(ref,d['driver_callsign'],event,now,effective,old,new,actor(),p.get('notes'))).fetchone()['event_id']
        changed=old!=new
        c.execute('''UPDATE public.driver_current_status SET current_status=%s,previous_status=%s,status_since=%s,last_logon_at=%s,last_logoff_at=%s,break_started_at=%s,confirmed_duty_start_at=%s,last_event_id=%s,last_event_at=%s,updated_at=now() WHERE driver_reference=%s''',(new,old if changed else s['previous_status'],effective if changed else s['status_since'],next_session_anchor(s,new,min(effective,now)),effective if event=='LOGOFF' else s['last_logoff_at'],(s['break_started_at'] if old=='BREAK' else effective) if new=='BREAK' else None,confirmed,eid,now,ref))
    return jsonify(ok=True)

@app.get('/api/drivers/register')
def register():
    with db() as c:
        rows=c.execute('SELECT * FROM public.drivers ORDER BY driver_callsign NULLS LAST,driver_firstname').fetchall()
        patterns=c.execute('SELECT * FROM public.driver_duty_patterns WHERE is_active').fetchall()
    return jsonify(drivers=serial(rows),patterns=serial(patterns))

@app.post('/api/drivers/register')
def save_register():
    if BOARD_AUTH_MODE!='USER':return jsonify(error='Staff login required'),403
    p=payload(); ref=p.get('driver_reference'); kind=p.get('duty_type')
    if kind not in ('REGULAR','ADHOC','UNCONFIGURED'):raise ValueError('Invalid duty type')
    patterns=p.get('patterns',[]); parsed=[]
    for item in patterns:
        day=int(item['day']); start=hhmm(item['start']); end=hhmm(item['finish'])
        if not 1<=day<=7 or not start or not end or start>=end:raise ValueError('Use same-day start and finish times')
        parsed.append((day,start,end))
    with db() as c:
        if not c.execute('UPDATE public.drivers SET duty_type=%s,is_active=%s,hours_monitored=%s,updated_at=now() WHERE driver_reference=%s RETURNING driver_reference',(kind,p.get('is_active') is True,p.get('hours_monitored') is True,ref)).fetchone():return jsonify(error='Driver not found'),404
        c.execute('UPDATE public.driver_duty_patterns SET is_active=false,updated_by=%s,updated_at=now() WHERE driver_reference=%s',(actor(),ref))
        for day,start,end in parsed:
            c.execute('''INSERT INTO public.driver_duty_patterns(driver_reference,day_of_week,start_time,finish_time,updated_by) VALUES (%s,%s,%s,%s,%s) ON CONFLICT(driver_reference,day_of_week) DO UPDATE SET start_time=excluded.start_time,finish_time=excluded.finish_time,is_active=true,updated_by=excluded.updated_by,updated_at=now()''',(ref,day,start,end,actor()))
    return jsonify(ok=True)

@app.post('/api/drivers/schedule')
def save_schedule():
    p=payload(); day=date.fromisoformat(p['date']); kind=p.get('schedule_type'); ref=p.get('driver_reference')
    if day<datetime.now(LONDON).date():raise ValueError('Past dates not editable in this release')
    if kind not in ('AMENDED','ADDITIONAL','DAY_OFF','HOLIDAY','SICKNESS'):raise ValueError('Invalid schedule type')
    start=hhmm(p.get('start')); end=hhmm(p.get('finish'))
    if kind in ('AMENDED','ADDITIONAL') and (not start or not end or start>=end):raise ValueError('Both same-day times required')
    if kind not in ('AMENDED','ADDITIONAL'):start=end=None
    with db() as c:
        if not c.execute('SELECT 1 FROM public.drivers WHERE driver_reference=%s AND is_active',(ref,)).fetchone():return jsonify(error='Driver not found'),404
        c.execute('''INSERT INTO public.driver_duty_schedule(driver_reference,duty_date,schedule_type,expected_start,expected_finish,notes,created_by,updated_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(driver_reference,duty_date) DO UPDATE SET schedule_type=excluded.schedule_type,expected_start=excluded.expected_start,expected_finish=excluded.expected_finish,notes=excluded.notes,updated_by=excluded.updated_by,updated_at=now()''',(ref,day,kind,start,end,p.get('notes'),actor(),actor()))
    return jsonify(ok=True)

@app.get('/api/drivers/events')
def events():
    with db() as c:
        rows=c.execute('''SELECT event_id,driver_reference,driver_callsign,event_type,source,event_at,effective_at,received_at,previous_status,resulting_status,recorded_by,notes FROM public.driver_status_events WHERE (%s='' OR driver_reference=%s) ORDER BY event_at DESC,event_id DESC LIMIT 200''',(request.args.get('driver',''),request.args.get('driver',''))).fetchall()
    return jsonify(events=serial(rows))


@app.post('/automation/run')
def automation_run():
    if BOARD_AUTH_MODE != 'USER':
        return jsonify(error='Not available on device service'),404
    token=os.environ.get('DRIVER_AUTOMATION_TOKEN') or os.environ.get('INGEST_TOKEN','')
    if not token or not hmac.compare_digest(request.headers.get('X-Ingest-Token','').encode(),token.encode()):
        return jsonify(error='Unauthorized'),401
    try:
        with db() as c:
            result=run_automation(c)
        return jsonify(ok=True,**result)
    except Exception:
        app.logger.exception('Driver automation failed')
        return jsonify(error='Driver automation failed'),500
