import concurrent.futures
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from automation.editorial_agent.lesson_queue import LessonQueue, QueueBusy


class DurableQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'queue.sqlite'
        self.queue = LessonQueue(self.path)
        self.key = self.register()

    def register(self, year=2026, quarter=4, number=10, uid='137'):
        return self.queue.register(year, quarter, number, mailbox='test', uidvalidity='123', uid=uid,
                                   message_id='<test@example.test>', hashes=['a','b'])

    def test_duplicate_message_and_reordered_attachments_share_key(self):
        self.assertEqual(self.key, self.register(uid='138'))
        self.assertEqual(self.key, self.queue.register(2026,4,10,mailbox='test',uidvalidity='124',uid='1',
                                                      message_id='<other@example.test>',hashes=['b','a']))

    def test_editorial_identity_survives_year_and_quarter_transition(self):
        self.assertNotEqual(self.key,self.register(2027,1))
        self.assertNotEqual(self.key,self.register(2026,3))

    def test_different_originals_cannot_create_duplicate_publication(self):
        with self.assertRaises(ValueError):
            self.queue.register(2026,4,10,mailbox='test',uidvalidity='123',uid='138',
                                message_id='<test>',hashes=['different'])

    def test_restart_preserves_generated_content_without_new_paid_call(self):
        owner = self.queue.claim(self.key)
        self.queue.reserve_call(self.key, owner)
        self.queue.checkpoint(self.key, owner, 'CONTEUDO_GERADO', result={'number':10})
        self.queue.release(self.key, owner)
        fresh = LessonQueue(self.path)
        self.assertEqual(json.loads(fresh.get(self.key)['result']), {'number':10})
        self.assertEqual(fresh.get(self.key)['attempts'],1)

    def test_concurrent_claims_only_one_winner(self):
        def claim():
            try:
                return self.queue.claim(self.key)
            except QueueBusy:
                return None
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(lambda _:claim(),range(4)))
        self.assertEqual(sum(item is not None for item in results),1)

    def test_abandoned_lease_recovered_and_old_owner_fenced(self):
        owner=self.queue.claim(self.key,lease_seconds=-1)
        replacement=self.queue.claim(self.key)
        with self.assertRaises(QueueBusy):
            self.queue.checkpoint(self.key,owner,'PUBLICANDO',result={'number':10})
        self.queue.checkpoint(self.key,replacement,'VALIDADO')

    def test_interrupted_publication_keeps_checkpoint(self):
        owner=self.queue.claim(self.key)
        self.queue.checkpoint(self.key,owner,'CONTEUDO_GERADO',result={'number':10})
        self.queue.checkpoint(self.key,owner,'PUBLICANDO',url='https://example.test/lesson')
        self.queue.fail(self.key,owner,'sitemap_unavailable')
        record=LessonQueue(self.path).get(self.key)
        self.assertEqual(record['state'],'AGUARDANDO_REPROCESSAMENTO')
        self.assertIsNotNone(record['result'])
        self.assertGreater(record['next_attempt'],0)

    def test_verified_publication_is_terminal(self):
        owner=self.queue.claim(self.key)
        self.queue.checkpoint(self.key,owner,'PUBLICACAO_VERIFICADA',result={'number':10},url='https://example.test')
        self.queue.release(self.key,owner)
        with self.assertRaises(QueueBusy):
            self.queue.claim(self.key)

    def test_paid_budget_persists_and_is_bounded(self):
        owner=self.queue.claim(self.key)
        for _ in range(9):
            self.queue.reserve_call(self.key,owner)
        with self.assertRaises(QueueBusy):
            LessonQueue(self.path).reserve_call(self.key,owner)
        self.queue.fail(self.key,owner,'budget_exhausted')
        self.assertEqual(self.queue.get(self.key)['state'],'FALHA_CRITICA')

    def test_failed_lesson_does_not_block_another(self):
        owner=self.queue.claim(self.key)
        self.queue.fail(self.key,owner,'corrupt_image',transient=False)
        self.assertTrue(self.queue.claim(self.register(number=11)))

    def test_circuit_breaker_persists_and_recovers(self):
        for _ in range(3):
            self.queue.provider_failed('gemini')
        self.assertFalse(LessonQueue(self.path).provider_allowed('gemini'))
        self.queue.provider_recovered('gemini')
        self.assertTrue(self.queue.provider_allowed('gemini'))

    def test_billing_opens_circuit_immediately(self):
        self.queue.provider_failed('gemini',billing=True)
        self.assertFalse(self.queue.provider_allowed('gemini'))

    def test_retry_becomes_eligible_after_cooldown(self):
        owner=self.queue.claim(self.key)
        self.queue.fail(self.key,owner,'connection_failure')
        with self.assertRaises(QueueBusy):
            self.queue.claim(self.key)
        import time
        future=time.time()+4000
        with patch('time.time',return_value=future):
            self.assertTrue(self.queue.claim(self.key))

    def test_invalid_state_or_missing_identity_rejected(self):
        owner=self.queue.claim(self.key)
        with self.assertRaises(ValueError):
            self.queue.checkpoint(self.key,owner,'UNKNOWN')
        with self.assertRaises(ValueError):
            self.queue.checkpoint(self.key,owner,'PUBLICANDO')


if __name__ == '__main__':
    unittest.main()
