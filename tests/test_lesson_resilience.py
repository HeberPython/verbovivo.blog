import io
import json
import unittest
import urllib.error
import urllib.request
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from automation.editorial_agent import lessons, worker
from automation.editorial_agent.lesson_api import LessonAPIError, request_json


def response(value=None, finish='STOP'):
    result = {'candidates': [{'finishReason': finish, 'content': {'parts': [
        {'text': json.dumps(value or {'number': 10, 'title': 'Title'})}]}}]}
    stream = io.BytesIO(json.dumps(result).encode())
    return stream


class LessonResilienceTests(unittest.TestCase):
    def setUp(self):
        self.request = urllib.request.Request('https://example.test', data=b'{}')

    def test_transient_statuses_recover_with_bounded_backoff(self):
        for status in (429, 500, 502, 503, 504):
            with self.subTest(status=status), patch('urllib.request.urlopen', side_effect=[
                urllib.error.HTTPError('https://example.test', status, '', {}, io.BytesIO(b'{}')),
                response()]) as call, patch('time.sleep') as sleep:
                self.assertEqual(request_json(self.request)['number'], 10)
                self.assertEqual(call.call_count, 2)
                sleep.assert_called_once()

    def test_billing_failure_is_not_retried_or_leaked(self):
        error = urllib.error.HTTPError('https://example.test', 429, '', {},
                                      io.BytesIO(b'insufficient_quota PRIVATE_SECRET'))
        with patch('urllib.request.urlopen', side_effect=error) as call:
            with self.assertRaisesRegex(LessonAPIError, 'quota_or_billing') as caught:
                request_json(self.request)
            self.assertNotIn('PRIVATE_SECRET', str(caught.exception))
            self.assertEqual(call.call_count, 1)

    def test_permanent_statuses_are_not_retried(self):
        for status in (400, 401, 403, 404, 413):
            with self.subTest(status=status), patch('urllib.request.urlopen', side_effect=
                urllib.error.HTTPError('https://example.test', status, '', {}, io.BytesIO())) as call:
                with self.assertRaises(LessonAPIError):
                    request_json(self.request)
                self.assertEqual(call.call_count, 1)

    def test_timeouts_stop_after_three_attempts(self):
        with patch('urllib.request.urlopen', side_effect=TimeoutError) as call, patch('time.sleep'):
            with self.assertRaisesRegex(LessonAPIError, 'timeout'):
                request_json(self.request)
            self.assertEqual(call.call_count, 3)

    def test_connection_failure_recovers(self):
        with patch('urllib.request.urlopen', side_effect=[urllib.error.URLError('private'), response()]), patch('time.sleep'):
            self.assertEqual(request_json(self.request)['number'], 10)

    def test_invalid_json_is_bounded(self):
        with patch('urllib.request.urlopen', side_effect=lambda *a, **k: io.BytesIO(b'not json')) as call, patch('time.sleep'):
            with self.assertRaisesRegex(LessonAPIError, 'invalid_json'):
                request_json(self.request)
            self.assertEqual(call.call_count, 3)

    def test_truncated_response_is_not_published(self):
        with patch('urllib.request.urlopen', side_effect=lambda *a, **k: response(finish='MAX_TOKENS')), patch('time.sleep'):
            with self.assertRaisesRegex(LessonAPIError, 'incomplete_response'):
                request_json(self.request)

    def test_reservation_happens_before_paid_call(self):
        with patch('urllib.request.urlopen') as call:
            with self.assertRaisesRegex(RuntimeError, 'budget'):
                request_json(self.request, reserve=lambda: (_ for _ in ()).throw(RuntimeError('budget')))
            call.assert_not_called()

    def test_images_preserve_mime_order_and_are_bounded(self):
        attachments = []
        for i, name in enumerate(('10.jpg', '2.jpg', '1.jpg', '8.jpg', '7.jpg', '6.jpg', '5.jpg', '4.jpg')):
            output = io.BytesIO()
            Image.new('RGB', (3200, 2200), (i * 30, 0, 0)).save(output, 'JPEG')
            attachments.append(SimpleNamespace(filename=name, content_type='image/jpeg', payload=output.getvalue()))
        message = SimpleNamespace(subject='Lição 10', attachments=attachments)
        with patch.object(lessons, 'settings', SimpleNamespace(gemini_api_key='test', gemini_text_model='test')), \
                patch('automation.editorial_agent.lesson_api.request_json', return_value={'source_pages': [{'attachment': i, 'printed_page': i} for i in range(1, 9)]}) as call:
            lessons.gemini_json_from_images(message, 10)
            payload = call.call_args.args[0].data
            parts = json.loads(payload)['contents'][0]['parts'][1:]
            self.assertEqual(len(parts), 8)
            self.assertLess(len(payload), 18_000_000)
            import base64
            reds = [Image.open(io.BytesIO(base64.b64decode(p['inlineData']['data']))).getpixel((0, 0))[0] for p in parts]
            self.assertEqual(reds, sorted(reds))

    def test_no_images_and_corrupt_images_do_not_call_api(self):
        for attachments in ([], [SimpleNamespace(filename='page.jpg', payload=b'corrupt', content_type='image/jpeg')]):
            with patch.object(lessons, 'settings', SimpleNamespace(gemini_api_key='test')), \
                    patch('automation.editorial_agent.lesson_api.request_json') as call:
                with self.assertRaises(Exception):
                    lessons.gemini_json_from_images(SimpleNamespace(subject='Lição 10', attachments=attachments), 10)
                call.assert_not_called()

    def test_bad_message_does_not_block_following_message(self):
        with patch.object(worker, 'unread_messages', return_value=[SimpleNamespace(uid=1), SimpleNamespace(uid=2)]), \
                patch.object(worker, 'process_article_message', side_effect=[ValueError('secret'), True]) as process:
            with self.assertRaises(Exception):
                worker.poll_once()
            self.assertEqual(process.call_count, 2)

    def test_catalog_and_sitemap_failure_block_upload(self):
        lesson = lessons.LessonSummary(number=10, title='Test', year=2026, quarter=4)
        with patch.object(lessons, 'remote_text', side_effect=RuntimeError('offline')):
            for operation in (lessons.update_lesson_index, lessons.update_lesson_sitemap):
                with self.assertRaises(RuntimeError):
                    operation(lesson)

    def test_verified_lesson_reprocessing_never_calls_ocr(self):
        lesson = lessons.LessonSummary(number=10, title='Test', year=2026, quarter=4)
        with patch.object(lessons, 'existing_verified_lesson', return_value=lesson), \
                patch.object(lessons, 'gemini_json_from_images') as ocr:
            result = lessons.publish_lesson_from_message(SimpleNamespace(subject='Lição 10'))
            self.assertIs(result, lesson)
            ocr.assert_not_called()

    def test_duplicate_editorial_identity_blocks_new_generation(self):
        catalog = 'licoes/2026-t4-licao-10-a.html licoes/2026-t4-licao-10-b.html'
        with patch.object(lessons, 'remote_text', return_value=catalog):
            with self.assertRaisesRegex(RuntimeError, 'duplicada'):
                lessons.existing_verified_lesson(2026, 4, 10)

    def test_wrong_cycle_prevents_ocr(self):
        with patch.object(lessons, 'gemini_json_from_images') as ocr:
            with self.assertRaises(RuntimeError):
                lessons.publish_lesson_from_message(SimpleNamespace(subject='Lição 10 1 trimestre 2027'))
            ocr.assert_not_called()


if __name__ == '__main__':
    unittest.main()
