from __future__ import annotations

import smtplib
import imaplib
import ssl
import time
import re
import email
from email.message import EmailMessage
from html import escape

from imap_tools import AND, MailBox

from .config import settings
from .content import author_socials_html
from .models import ArticleDraft


IMAP_CLOSE_ERRORS = (imaplib.IMAP4.abort, ssl.SSLError, OSError)


def reserve_lesson_api_attempt(uid, message_id, maximum=9):
    """Persist a paid-call budget in the original mailbox, across ephemeral runners.

    The editorial workflow's shared concurrency group serializes reservations.
    Fail closed when identity, flags or durable readback cannot be verified.
    BODY.PEEK and +FLAGS do not set Seen. Never reset budgets automatically.
    """
    if not message_id:
        raise RuntimeError('Missing Message-ID; paid call forbidden')
    client = imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port, timeout=30)
    try:
        client.login(settings.imap_user, settings.imap_password)
        client.select('INBOX')
        status, rows = client.uid('FETCH', str(uid), '(FLAGS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])')
        if status != 'OK':
            raise RuntimeError('Message reservation read failed')
        headers = [part[1] for part in rows if isinstance(part, tuple)]
        if len(headers) != 1 or str(email.message_from_bytes(headers[0]).get('Message-ID', '')).strip() != message_id.strip():
            raise RuntimeError('Message identity changed; paid call forbidden')
        flags = b' '.join(part[0] if isinstance(part,tuple) else part for part in rows if part)
        attempts = [int(value) for value in re.findall(rb'VVLessonCall(\d+)\b', flags)]
        attempt = max(attempts, default=0) + 1
        if attempt > maximum:
            raise RuntimeError('Persistent lesson API budget exhausted; intervention required')
        keyword = f'VVLessonCall{attempt}'
        status, _ = client.uid('STORE', str(uid), '+FLAGS', '(' + keyword + ')')
        if status != 'OK':
            raise RuntimeError('Paid-call reservation could not be persisted')
        status, rows = client.uid('FETCH', str(uid), '(FLAGS)')
        stored = b' '.join(part for part in rows if isinstance(part,bytes))
        if status != 'OK' or keyword.encode() not in stored:
            raise RuntimeError('Paid-call reservation readback failed')
    finally:
        try:
            client.logout()
        except IMAP_CLOSE_ERRORS:
            pass


def _fetch_read_only(host: str, port: int, user: str, password: str, **options):
    # Retry only fully buffered, read-only operations; never repeat SMTP or publication.
    for attempt in range(3):
        mailbox = None
        try:
            mailbox = MailBox(host, port, timeout=30)
            mailbox.login(user, password)
            return list(mailbox.fetch(mark_seen=False, **options))
        except ssl.SSLCertVerificationError:
            raise
        except IMAP_CLOSE_ERRORS as exc:
            print(f'IMAP read connection interrupted: {exc.__class__.__name__}; attempt={attempt + 1}/3', flush=True)
            if attempt == 2:
                raise
        finally:
            if mailbox is not None:
                try:
                    mailbox.logout()
                except IMAP_CLOSE_ERRORS as exc:
                    print(f'Warning: IMAP logout ignored after read: {exc.__class__.__name__}')
        time.sleep(3 * (attempt + 1))


def _fetch_unread(host: str, port: int, user: str, password: str, limit: int | None = None):
    return _fetch_read_only(host, port, user, password, criteria=AND(seen=False), limit=limit)


def unread_messages(limit: int | None = None):
    return _fetch_unread(settings.imap_host, settings.imap_port, settings.imap_user, settings.imap_password, limit=limit)


def recent_article_messages(limit: int = 25):
    return _fetch_read_only(settings.imap_host, settings.imap_port, settings.imap_user,
                           settings.imap_password, limit=limit, reverse=True)


def unread_publish_messages():
    return _fetch_unread(
        settings.publish_imap_host,
        settings.publish_imap_port,
        settings.publish_imap_user,
        settings.publish_imap_password,
    )


def recent_publish_messages(limit: int = 25):
    return _fetch_read_only(settings.publish_imap_host, settings.publish_imap_port,
                           settings.publish_imap_user, settings.publish_imap_password,
                           limit=limit, reverse=True, headers_only=True)


def publish_message_by_uid(uid: str | int):
    messages = _fetch_read_only(settings.publish_imap_host, settings.publish_imap_port,
                               settings.publish_imap_user, settings.publish_imap_password,
                               criteria=AND(uid=str(uid)), limit=1)
    return messages[0] if messages else None


def mark_seen(inbox: str, uid: str | int) -> None:
    if inbox == "publicar@verbovivo.blog":
        host = settings.publish_imap_host
        port = settings.publish_imap_port
        user = settings.publish_imap_user
        password = settings.publish_imap_password
    else:
        host = settings.imap_host
        port = settings.imap_port
        user = settings.imap_user
        password = settings.imap_password
    imap = imaplib.IMAP4_SSL(host, port)
    try:
        imap.login(user, password)
        imap.select("INBOX")
        status, _ = imap.uid("STORE", str(uid), "+FLAGS", r"(\Seen)")
        if status != "OK":
            raise RuntimeError(f"Could not mark message {uid} as seen in {inbox}.")
    finally:
        try:
            imap.logout()
        except IMAP_CLOSE_ERRORS as exc:
            print(f"Warning: IMAP logout ignored after mark_seen: {exc.__class__.__name__}")


def email_article_preview(draft: ArticleDraft, review_url: str) -> str:
    image_html = ""
    if draft.image_filename:
        image_url = f"https://verbovivo.blog/images/articles/{escape(draft.image_filename)}"
        image_html = (
            f'<img src="{image_url}" alt="{escape(draft.title)}" '
            'style="display:block;width:100%;max-width:720px;border:1px solid #d8d0bf;margin:18px 0;" />'
        )

    approve_url = f"{review_url}#aprovar"
    correct_url = f"{review_url}#corrigir"
    return f"""
    <div style="background:#fbfaf6;color:#17201b;font-family:Arial,Helvetica,sans-serif;padding:24px;">
      <div style="max-width:760px;margin:0 auto;background:#fffdf8;border:1px solid #d8d0bf;padding:24px;">
        <p style="color:#4f7059;font-size:12px;font-weight:800;letter-spacing:.08em;text-transform:uppercase;margin:0 0 10px;">Verbo Vivo</p>
        <h1 style="font-family:Georgia,'Times New Roman',serif;font-size:34px;line-height:1.05;margin:0 0 12px;">
          {escape(draft.title)}
        </h1>
        <p style="color:#59645c;font-size:16px;line-height:1.6;margin:0 0 14px;">{escape(draft.excerpt)}</p>
        <p style="color:#a9792e;font-weight:800;margin:0 0 8px;">Por {escape(draft.author)}</p>
        <div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;margin:0 0 18px;">{author_socials_html(draft.author_socials)}</div>
        {image_html}
        <div style="font-family:Georgia,'Times New Roman',serif;color:#2d3831;font-size:17px;line-height:1.75;">
          {draft.body_html}
        </div>
        <div style="border-top:1px solid #d8d0bf;margin-top:26px;padding-top:20px;">
          <a href="{approve_url}" style="display:inline-block;background:#4f7059;color:#fffdf8;text-decoration:none;font-weight:800;padding:13px 18px;margin:0 10px 10px 0;">
            Aprovar e publicar
          </a>
          <a href="{correct_url}" style="display:inline-block;background:#a9792e;color:#fffdf8;text-decoration:none;font-weight:800;padding:13px 18px;margin:0 0 10px 0;">
            Corrigir antes de publicar
          </a>
          <p style="color:#59645c;font-size:13px;line-height:1.5;margin:12px 0 0;">
            Por seguranca, a publicacao e feita no site do Verbo Vivo apos o clique. Correcoes abrem a caixa de edicao no navegador.
          </p>
        </div>
      </div>
    </div>
    """


def send_review_email(to_email: str, draft: ArticleDraft, review_url: str) -> None:
    msg = EmailMessage()
    msg["Subject"] = f"Artigo pronto para aprovação: {draft.title}"
    msg["From"] = settings.smtp_user
    msg["To"] = to_email
    msg.set_content(
        f"Artigo pronto para revisão: {draft.title}\n\n"
        f"Aprovar e publicar: {review_url}#aprovar\n"
        f"Corrigir antes de publicar: {review_url}#corrigir\n"
    )
    msg.add_alternative(email_article_preview(draft, review_url), subtype="html")
    with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port) as smtp:
        smtp.login(settings.smtp_user, settings.smtp_password)
        smtp.send_message(msg)


def send_authorization_request(to_email: str, sender: str, subject: str, inbox: str, temporary_url: str, permanent_url: str) -> None:
    msg = EmailMessage()
    msg["Subject"] = f"Autorizar remetente no Verbo Vivo: {sender}"
    msg["From"] = settings.smtp_user
    msg["To"] = to_email
    msg.set_content(
        "Um remetente ainda nao aprovado tentou enviar conteudo para o Verbo Vivo.\n\n"
        f"Remetente: {sender}\n"
        f"Caixa: {inbox}\n"
        f"Assunto: {subject}\n\n"
        f"Autorizar somente esta mensagem: {temporary_url}\n"
        f"Autorizar remetente permanente: {permanent_url}\n"
    )
    msg.add_alternative(
        f"""
        <div style="font-family:Arial,Helvetica,sans-serif;background:#fbfaf6;color:#17201b;padding:24px;">
          <div style="max-width:680px;margin:0 auto;background:#fffdf8;border:1px solid #d8d0bf;padding:24px;">
            <p style="color:#4f7059;font-size:12px;font-weight:800;letter-spacing:.08em;text-transform:uppercase;">Verbo Vivo</p>
            <h1 style="font-family:Georgia,'Times New Roman',serif;">Autorizar novo remetente?</h1>
            <p><strong>Remetente:</strong> {escape(sender)}</p>
            <p><strong>Caixa:</strong> {escape(inbox)}</p>
            <p><strong>Assunto:</strong> {escape(subject)}</p>
            <p>O agente bloqueou este envio porque o remetente ainda nao esta na lista aprovada.</p>
            <p>
              <a href="{escape(temporary_url)}" style="display:inline-block;background:#a9792e;color:#fffdf8;text-decoration:none;font-weight:800;padding:13px 18px;margin:0 10px 10px 0;">Autorizar somente este artigo</a>
              <a href="{escape(permanent_url)}" style="display:inline-block;background:#4f7059;color:#fffdf8;text-decoration:none;font-weight:800;padding:13px 18px;">Autorizar remetente permanente</a>
            </p>
          </div>
        </div>
        """,
        subtype="html",
    )
    with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port) as smtp:
        smtp.login(settings.smtp_user, settings.smtp_password)
        smtp.send_message(msg)
