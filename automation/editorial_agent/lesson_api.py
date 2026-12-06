"""Bounded OCR calls. Provider bodies and credentials never enter logs."""
import json
import random
import time
import urllib.error
import urllib.request


class LessonAPIError(RuntimeError):
    def __init__(self, reason, transient=False):
        self.reason = reason
        self.transient = transient
        super().__init__('Lesson provider: ' + reason)


def request_json(request, attempts=3, reserve=None):
    for attempt in range(attempts):
        if reserve:
            reserve()  # Durable accounting BEFORE every potentially paid call.
        delay = 2 ** (attempt + 1) + random.uniform(0, 2)
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                data = json.loads(response.read().decode('utf-8'))
            candidates = data.get('candidates', [])
            if not candidates or candidates[0].get('finishReason') != 'STOP':
                raise LessonAPIError('incomplete_response', True)
            parts = candidates[0].get('content', {}).get('parts', [])
            text = ''.join(p.get('text', '') for p in parts if not p.get('thought'))
            result = json.loads(text)
            if not isinstance(result, dict):
                raise LessonAPIError('invalid_json', True)
            return result
        except urllib.error.HTTPError as exc:
            # Inspect for classification, never include provider payload in errors.
            detail = exc.read(65536).decode('utf-8', errors='replace').lower()
            billing = any(s in detail for s in ('insufficient_quota', 'credit_balance_exhausted',
                                               'billing', 'exceeded your current quota'))
            reason = ('quota_or_billing' if billing else
                      'authentication' if exc.code in (401, 403) else
                      'model_unavailable' if exc.code == 404 else
                      'request_too_large' if exc.code == 413 else
                      'rate_limit' if exc.code == 429 else 'http_' + str(exc.code))
            failure = LessonAPIError(reason, not billing and exc.code in (429, 500, 502, 503, 504))
            retry_after = exc.headers.get('Retry-After', '') if exc.headers else ''
            if retry_after.isdigit():
                delay = max(delay, min(60, int(retry_after)))
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            failure = LessonAPIError('connection_or_timeout', True)
        except (json.JSONDecodeError, UnicodeDecodeError, AttributeError, TypeError):
            failure = LessonAPIError('invalid_json', True)
        except LessonAPIError as exc:
            failure = exc
        if not failure.transient or attempt + 1 >= attempts:
            raise failure from None
        time.sleep(delay)
    raise AssertionError('Unreachable')
