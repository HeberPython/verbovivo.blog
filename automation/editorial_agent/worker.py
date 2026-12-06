from __future__ import annotations

import argparse
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from .ai import generate_cover_image, refine_with_openai
from .config import settings
from .content import ready_article_from_email, slugify
from .lessons import is_lesson_subject, publish_lesson_from_message
from .mail import (
    mark_seen,
    publish_message_by_uid,
    recent_article_messages,
    recent_publish_messages,
    send_review_email,
    unread_messages,
    unread_publish_messages,
)
from .publisher import article_publication_status, publish_article, upload_review_draft
from .security import request_authorization_if_needed
from .social_preview import sync_remote_home_social_preview
from .store import save_draft
from .text_quality import EditorialQuotaUnavailableError, EditorialTextError


class EmailHTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in {"br", "p", "div", "li", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"p", "div", "li", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def text(self) -> str:
        return "".join(self.parts).strip()


def text_from_html(value: str) -> str:
    parser = EmailHTMLTextExtractor()
    parser.feed(value)
    parser.close()
    return parser.text()


def extract_message_text(message) -> str:
    if message.text:
        return message.text
    if message.html:
        return text_from_html(message.html)
    parts = []
    for attachment in message.attachments:
        if attachment.filename.lower().endswith((".txt", ".md")):
            parts.append(attachment.payload.decode("utf-8", errors="replace"))
    return "\n\n".join(parts)


def standardize_article_image(payload: bytes, path: Path) -> bool:
    try:
        with Image.open(BytesIO(payload)) as source:
            image = ImageOps.exif_transpose(source)
            image = ImageOps.fit(image, (1600, 1000), method=Image.Resampling.LANCZOS)
            if image.mode in {"RGBA", "LA"}:
                background = Image.new("RGB", image.size, (251, 250, 246))
                background.paste(image, mask=image.getchannel("A"))
                image = background
            else:
                image = image.convert("RGB")
            image.save(path, format="JPEG", quality=88, optimize=True, progressive=True)
        return True
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        print(f"Ignored invalid image attachment for direct publish: {exc.__class__.__name__}")
        return False


def save_first_image_attachment(message, slug: str) -> tuple[str, str]:
    output_dir = Path("automation/_publish_images")
    output_dir.mkdir(parents=True, exist_ok=True)
    for attachment in message.attachments:
        name = attachment.filename.lower()
        if name.endswith((".png", ".jpg", ".jpeg", ".webp")):
            filename = f"{slug}.jpg"
            path = output_dir / filename
            if standardize_article_image(attachment.payload, path):
                return filename, str(path)
    return "", ""


def is_service_email(message) -> bool:
    return message.from_.endswith("@email.hostinger.com")


def process_article_message(message) -> bool:
    if is_service_email(message):
        print(f"Ignored service email: {message.subject}")
        mark_seen("artigo@verbovivo.blog", message.uid)
        return False
    if not request_authorization_if_needed(message.from_, message.subject or "Nova reflexão", "artigo@verbovivo.blog", str(message.uid)):
        return False
    lesson_hint = (message.subject or "").strip()
    if not is_lesson_subject(lesson_hint):
        # Mobile email clients may put "Lição 07" in the body and leave
        # Subject empty. Only route to the lesson publisher with images.
        body_hint = (message.text or "").strip()
        if not body_hint and message.html:
            body_hint = text_from_html(message.html).strip()
        if (
            not lesson_hint
            and is_lesson_subject(body_hint)
            and len(body_hint.split()) <= 12
            and any(
                (getattr(a, "content_type", "") or "").lower().startswith("image/")
                or (getattr(a, "filename", "") or "").lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"))
                for a in (getattr(message, "attachments", None) or [])
            )
        ):
            lesson_hint = body_hint
    if is_lesson_subject(lesson_hint):
        if not is_lesson_subject(message.subject or ""):
            # The lesson publisher reads message.subject to establish number
            # and cycle; supply a copy without mutating the original email.
            from copy import copy
            message = copy(message)
            message.subject = lesson_hint
        lesson = publish_lesson_from_message(message)
        mark_seen("artigo@verbovivo.blog", message.uid)
        print(f"Lesson published from images: Lição {lesson.number} -> {lesson.slug}")
        return True
    source_text = extract_message_text(message)
    if not source_text.strip():
        print(f"Ignored empty article message: {message.subject}")
        return False
    draft = refine_with_openai(source_text, message.subject or "Nova reflexão", message.from_)
    generate_cover_image(draft, Path("automation/_generated_images"))
    save_draft(draft)
    upload_review_draft(draft)
    recipient = settings.approver_email or message.from_
    review_url = f"{settings.approval_base_url}/revisao.php?token={draft.token}"
    send_review_email(recipient, draft, review_url)
    mark_seen("artigo@verbovivo.blog", message.uid)
    print(f"Draft created and verified: {draft.id} -> {review_url}")
    return True


def poll_once(limit: int | None = None) -> None:
    messages = unread_messages(limit=limit)
    if not messages:
        print("No unread messages in artigo@verbovivo.blog.")
        return
    print(f"Found {len(messages)} unread message(s) in artigo@verbovivo.blog.")
    failed = 0
    for message in messages:
        try:
            process_article_message(message)
        except EditorialQuotaUnavailableError:
            print('WARNING: Editorial text provider credits exhausted; remaining messages stay unread. Restore billing to resume.')
            break
        except EditorialTextError as exc:
            failed += 1
            print(f'Article remains unread for retry: {exc}')
        except Exception as exc:
            failed += 1
            print(f'Message UID {message.uid} remains unread for retry: {type(exc).__name__}: {exc}')
    if failed:
        raise EditorialTextError(f'{failed} article(s) awaiting valid text; not sent for approval.')


def recover_article_reviews(limit: int | None = None) -> None:
    messages = recent_article_messages(limit=limit or 10)
    if not messages:
        print("No recent messages found in artigo@verbovivo.blog for recovery.")
        return
    print(f"Recovering {len(messages)} recent artigo@ message(s).")
    for message in messages:
        process_article_message(message)


def publish_once() -> None:
    messages = {}
    unread_uids: set[str] = set()
    unread_publish = unread_publish_messages()
    if not unread_publish:
        print("No unread messages in publicar@verbovivo.blog.")
    else:
        print(f"Found {len(unread_publish)} unread message(s) in publicar@verbovivo.blog.")
    for message in unread_publish:
        uid = str(message.uid)
        unread_uids.add(uid)
        messages[uid] = message
    for message in recent_publish_messages():
        messages.setdefault(str(message.uid), message)
    for message in messages.values():
        if is_service_email(message):
            print(f"Ignored service email: {message.subject}")
            mark_seen("publicar@verbovivo.blog", message.uid)
            continue
        if not request_authorization_if_needed(message.from_, message.subject or "Nova reflexão", "publicar@verbovivo.blog", str(message.uid)):
            continue
        uid = str(message.uid)
        slug = slugify(message.subject or "nova-reflexao")
        publication_status = article_publication_status(slug)
        if publication_status is True:
            print(f"Already published and indexed: {slug}")
            if uid in unread_uids:
                mark_seen("publicar@verbovivo.blog", message.uid)
            continue
        if publication_status is None and uid not in unread_uids:
            print(f"Deferred read-message recovery because site verification is unavailable: {slug}")
            continue
        message = publish_message_by_uid(message.uid) or message
        source_text = extract_message_text(message)
        if not source_text.strip():
            continue
        image_filename, image_path = save_first_image_attachment(message, slug)
        draft = ready_article_from_email(message.subject or "Nova reflexão", source_text, message.from_, image_filename, image_path)
        save_draft(draft)
        publish_article(draft)
        mark_seen("publicar@verbovivo.blog", message.uid)
        print(f"Published directly: {draft.slug}")
    try:
        sync_remote_home_social_preview()
    except (OSError, RuntimeError, UnicodeError, ValueError) as exc:
        # Social preview is best-effort; publication and mail flags must not
        # be retried solely because the optional FTP preview sync failed.
        print(f"WARNING: social preview synchronization failed: {type(exc).__name__}: {exc}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["poll-once", "publish-once", "recover-artigo"])
    parser.add_argument("--limit", type=int, default=None, help="Processa no máximo esta quantidade de mensagens novas.")
    args = parser.parse_args()
    if args.command == "poll-once":
        poll_once(limit=args.limit)
    elif args.command == "publish-once":
        publish_once()
    elif args.command == "recover-artigo":
        recover_article_reviews(limit=args.limit)


if __name__ == "__main__":
    main()
