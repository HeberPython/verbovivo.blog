import unittest
from unittest.mock import patch, MagicMock
from automation.editorial_agent.mail import reserve_lesson_api_attempt


class PersistentCallBudgetTests(unittest.TestCase):
    def client(self, flags=b'', readback=b'VVLessonCall1', identity=b'<test>'):
        client=MagicMock()
        client.uid.side_effect=[
            ('OK',[(b'1 (FLAGS ('+flags+b') BODY[HEADER.FIELDS (MESSAGE-ID)] {24}',b'Message-ID: '+identity+b'\r\n\r\n'),b')']),
            ('OK',[b'ok']),('OK',[b'1 (FLAGS ('+readback+b'))'])]
        return client

    def test_first_call_persisted_without_seen(self):
        client=self.client()
        with patch('imaplib.IMAP4_SSL',return_value=client):
            reserve_lesson_api_attempt('137','<test>')
        self.assertEqual(client.uid.call_args_list[1].args,('STORE','137','+FLAGS','(VVLessonCall1)'))
        self.assertNotIn('Seen',str(client.uid.call_args_list))

    def test_next_runner_uses_previous_counter(self):
        client=self.client(b'VVLessonCall1 VVLessonCall2',b'VVLessonCall3')
        with patch('imaplib.IMAP4_SSL',return_value=client):
            reserve_lesson_api_attempt('137','<test>')
        self.assertEqual(client.uid.call_args_list[1].args[-1],'(VVLessonCall3)')

    def test_ninth_call_is_last_across_restarts(self):
        client=self.client(b'VVLessonCall9')
        with patch('imaplib.IMAP4_SSL',return_value=client), self.assertRaisesRegex(RuntimeError,'exhausted'):
            reserve_lesson_api_attempt('137','<test>')
        self.assertEqual(client.uid.call_count,1)

    def test_uid_reuse_cannot_charge_another_message(self):
        client=self.client(identity=b'<different>')
        with patch('imaplib.IMAP4_SSL',return_value=client), self.assertRaisesRegex(RuntimeError,'identity'):
            reserve_lesson_api_attempt('137','<test>')
        self.assertEqual(client.uid.call_count,1)

    def test_missing_identity_blocks_before_login(self):
        with patch('imaplib.IMAP4_SSL') as client, self.assertRaises(RuntimeError):
            reserve_lesson_api_attempt('137','')
        client.assert_not_called()

    def test_unconfirmed_persistence_blocks_paid_call(self):
        client=self.client(readback=b'')
        with patch('imaplib.IMAP4_SSL',return_value=client), self.assertRaisesRegex(RuntimeError,'readback'):
            reserve_lesson_api_attempt('137','<test>')
