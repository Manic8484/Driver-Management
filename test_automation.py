import unittest
from datetime import datetime, timezone, timedelta, time
from unittest.mock import patch
import automation as a

NOW = datetime(2026,12,2,18,30,tzinfo=timezone.utc)

def state(status='UNAVAILABLE', anchor=None, last=None):
    anchor=anchor or NOW-timedelta(hours=10)
    return dict(current_status=status, last_logon_at=anchor,last_logoff_at=None,
                status_since=anchor,last_event_at=last or anchor,confirmed_duty_start_at=None)

class Result:
    def __init__(self, rows): self.rows=rows
    def fetchone(self): return self.rows[0] if self.rows else None
    def fetchall(self): return self.rows

class DB:
    def __init__(self): self.calls=[]
    def execute(self,sql,args=()):
        self.calls.append((sql,args))
        if 'pg_try_advisory' in sql: return Result([{'locked':True}])
        if 'baseline_event_id' in sql and 'SELECT baseline' in sql: return Result([{'baseline_event_id':10}])
        if 'FROM public.freedom_events e' in sql: return Result([])
        if 'SELECT s.driver_reference' in sql: return Result([{'driver_reference':'D1'}])
        if 'RETURNING event_id' in sql: return Result([{'event_id':20}])
        return Result([])

class TestAutomation(unittest.TestCase):
    def test_snapshot(self):
        self.assertEqual(a.snapshot_identity('Driver Reference: D1<br>Driver Callsign: M12<br>Cancelled:'),(True,'D1'))
        self.assertEqual(a.snapshot_identity('Driver Reference: D1\nDriver Callsign: '),(True,None))
        self.assertEqual(a.snapshot_identity('Driver Reference: D1\nDriver Callsign: M12\nCancelled: 2 Dec 2026 12:00'),(True,None))
        self.assertEqual(a.snapshot_identity('Driver Callsign: M12'),(False,None))
    def test_anchor(self):
        s=state('AVAILABLE')
        self.assertEqual(a.next_session_anchor(s,'AVAILABLE',NOW),s['last_logon_at'])
        self.assertEqual(a.next_session_anchor(s,'BREAK',NOW),s['last_logon_at'])
        s['current_status']='LOGGED_OFF'
        self.assertEqual(a.next_session_anchor(s,'UNAVAILABLE',NOW),NOW)
    def test_automatic_availability(self):
        d={'driver_reference':'D1','driver_callsign':'M1','duty_type':'REGULAR'}
        e={'received_at':NOW-timedelta(hours=2),'job_ref':'J1'}
        s=state()
        db=DB()
        with patch.object(a,'lock_driver',return_value=(d,s)),patch.object(a,'job_is_live',return_value=True),patch.object(a,'schedule',return_value=(time(8),time(18),False)):
            self.assertEqual(a.allocate(db,e,'D1',NOW),'AUTO_AVAILABLE')
            self.assertTrue(any('AUTO_AVAILABLE' in sql for sql,_ in db.calls))
            s['current_status']='BREAK'; self.assertEqual(a.allocate(db,e,'D1',NOW),'ON_BREAK')
            s['current_status']='UNAVAILABLE'; s['last_event_at']=NOW; self.assertEqual(a.allocate(db,e,'D1',NOW),'NEWER_STATUS_EXISTS')
        with patch.object(a,'lock_driver',return_value=(d,state())),patch.object(a,'job_is_live',return_value=True),patch.object(a,'schedule',return_value=(time(17),time(20),False)):
            self.assertEqual(a.allocate(db,e,'D1',NOW),'BEFORE_SHIFT')
    def test_logout(self):
        d={'driver_reference':'D1','driver_callsign':'M1','duty_type':'REGULAR'}
        for work,expected in [(False,1),(True,0)]:
            with patch.object(a,'lock_driver',return_value=(d,state())),patch.object(a,'schedule',return_value=(time(8),time(18),False)),patch.object(a,'has_work',return_value=work):
                self.assertEqual(a.run(DB(),NOW)['logouts']['SHIFT_COMPLETE'],expected)
        d['duty_type']='ADHOC'
        with patch.object(a,'lock_driver',return_value=(d,state(anchor=NOW-timedelta(hours=20)))),patch.dict(a.os.environ,{'MAX_DRIVER_SESSION_HOURS':'20'}):
            self.assertEqual(a.run(DB(),NOW)['logouts']['MAX_SESSION_DURATION'],1)
        with patch.object(a,'lock_driver',return_value=(d,state())),patch.dict(a.os.environ,{'MAX_DRIVER_SESSION_HOURS':'20'}):
            self.assertEqual(a.run(DB(),NOW)['logouts']['MAX_SESSION_DURATION'],0)

if __name__=='__main__': unittest.main()
