"""Explicit read-only incident inspection: no publication, SMTP or Seen writes."""
import hashlib
import json
from pathlib import Path

from imap_tools import AND
from .config import settings
from .mail import _fetch_read_only
from .lessons import gemini_json_from_images, image_attachments
from .security import is_sender_allowed


def main():
    messages = _fetch_read_only(settings.imap_host, settings.imap_port, settings.imap_user,
                               settings.imap_password, criteria=AND(uid='137'), limit=1)
    if len(messages) != 1 or not is_sender_allowed(messages[0].from_):
        raise RuntimeError('Incident message missing or sender unauthorized')
    message = messages[0]
    if message.subject.strip().rstrip('.') != 'Lição 10' or message.date.date().isoformat() != '2026-12-06':
        raise RuntimeError('Incident message identity mismatch')
    attachments = image_attachments(message)
    if len(attachments) != 8:
        raise RuntimeError('Expected exactly eight original images')
    result = gemini_json_from_images(message, 10)
    if int(result.get('number', 0)) != 10:
        raise RuntimeError('Wrong lesson number')
    output = Path('automation/_diagnostics/lesson10')
    output.mkdir(parents=True, exist_ok=True)
    (output / 'summary.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    safe = {'uid': 137, 'images': 8, 'original_bytes': sum(len(a.payload) for a in attachments),
            'sha256': [hashlib.sha256(a.payload).hexdigest() for a in attachments],
            'source_pages': result['source_pages'], 'model': settings.gemini_text_model,
            'publication_performed': False, 'seen_flag_changed': False}
    (output / 'validation.json').write_text(json.dumps(safe, indent=2), encoding='utf-8')
    print(json.dumps(safe))


if __name__ == '__main__':
    main()
