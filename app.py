import os, re, hmac
from datetime import datetime, timezone
from html.parser import HTMLParser
from flask import Flask, request, jsonify
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

app = Flask(__name__)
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
   import hmac

expected_token = os.environ.get("FORM_INGEST_TOKEN", "")
provided_token = request.headers.get("X-Ingest-Token", "")

if not expected_token or not hmac.compare_digest(
    provided_token, expected_token
):
    return jsonify({"error": "Unauthorized"}), 401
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
            dbname=os.environ["DATABASE"],
            user=os.environ["DATABASE_USER"],
            password=os.environ["DATABASE_USER_PASSWORD"],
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
                cur.execute('''INSERT INTO public.driver_status_events(driver_reference,driver_callsign,event_type,source,event_at,effective_at,message_id,previous_status,resulting_status,notes,raw_payload)
                    VALUES (%s,%s,%s,'FREEDOM_EMAIL',%s,%s,%s,%s,%s,%s,%s) RETURNING event_id''',
                    (ref,f.get('callsign'),event,at,None if stale else at,mid,old,new,'Late or equal timestamp; history only' if stale else None,Jsonb(payload)))
                eid=cur.fetchone()['event_id']
                if not stale:
                    changed=old!=new
                    previous=old if changed else s['previous_status']
                    break_at=(at if old!='BREAK' else s['break_started_at']) if new=='BREAK' else None
                    cur.execute('''UPDATE public.driver_current_status SET current_status=%s,previous_status=%s,status_since=%s,last_logon_at=%s,last_logoff_at=%s,break_started_at=%s,last_event_id=%s,last_event_at=%s,updated_at=now() WHERE driver_reference=%s''',
                        (new,previous,at if changed or s['status_since'] is None else s['status_since'],at if event=='LOGON' else s['last_logon_at'],at if event=='LOGOFF' else s['last_logoff_at'],break_at,eid,at,ref))
        return jsonify(event_id=eid,driver_reference=ref,status=new,history_only=stale,duplicate=False)
    except Exception:
        app.logger.exception('Driver status ingestion failed')
        return jsonify(error='Ingestion failed'),500
