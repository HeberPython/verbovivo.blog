import unittest
from datetime import datetime, timezone
from automation.editorial_agent.scheduler_watchdog import detect
from automation.editorial_agent import scheduler_watchdog as watchdog
from unittest.mock import patch


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.now=datetime(2026,12,6,15,0,tzinfo=timezone.utc)
        self.run={'status':'completed','conclusion':'success','display_title':'Editorial / all',
                  'created_at':'2026-12-06T14:55:00Z'}

    def test_valid_heartbeat(self):
        self.assertEqual(detect([self.run],200,self.now),[])

    def test_invalid_token_detected_even_with_recent_run(self):
        self.assertIn('dedicated_token_http_401',detect([self.run],401,self.now))

    def test_manual_audit_does_not_count_as_processing_heartbeat(self):
        self.run['display_title']='Editorial / email-audit'
        self.assertIn('processing_heartbeat_missing_over_20_minutes',detect([self.run],200,self.now))

    def test_active_job_is_not_interrupted(self):
        self.run['status']='in_progress'
        self.assertEqual(detect([self.run],200,self.now),[])

    def test_stalled_job(self):
        self.run.update(status='in_progress',created_at='2026-12-06T13:00:00Z')
        self.assertIn('workflow_stalled_over_60_minutes',detect([self.run],200,self.now))

    def test_consecutive_failures(self):
        self.run['conclusion']='failure'
        self.assertIn('three_consecutive_processing_failures',detect([self.run]*3,200,self.now))

    def test_quiet_hours(self):
        self.assertEqual(detect([],200,datetime(2026,12,6,5,0,tzinfo=timezone.utc)),[])

    def test_existing_incident_does_not_send_repeated_alerts(self):
        issue={'number':1,'title':watchdog.TITLE,'body':watchdog.MARKER}
        with patch.dict('os.environ',{'GITHUB_TOKEN':'test','EDITORIAL_DISPATCH_TOKEN':'test'}), \
                patch.object(watchdog,'api',side_effect=[{}, {'workflow_runs':[]}, [issue]]) as api, \
                patch.object(watchdog,'detect',return_value=['outage']):
            watchdog.main()
            self.assertEqual(api.call_count,3)

    def test_recovery_closes_incident(self):
        issue={'number':1,'title':watchdog.TITLE,'body':watchdog.MARKER}
        with patch.dict('os.environ',{'GITHUB_TOKEN':'test','EDITORIAL_DISPATCH_TOKEN':'test'}), \
                patch.object(watchdog,'api',side_effect=[{}, {'workflow_runs':[]}, [issue],{}]) as api, \
                patch.object(watchdog,'detect',return_value=[]):
            watchdog.main()
            self.assertEqual(api.call_args.args[2],'PATCH')
            self.assertEqual(api.call_args.args[3]['state'],'closed')
