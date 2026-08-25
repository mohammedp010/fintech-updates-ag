"""Gmail API transport, with an SMTP fallback.

The brief offers the Gmail API, so that is the primary path. But OAuth tokens expire,
consent gets revoked, and a refresh can fail at 08:59 -- so `send()` walks a ladder:
Gmail API -> SMTP app password -> write to disk and shout. The executive gets the email,
or we know exactly why they didn't.

Gmail is also how feedback comes back in: the digest's thumbs links are `mailto:`, so
replies land in the same mailbox we already hold credentials for. No web server needed.
"""
from __future__ import annotations

import base64
import logging
import re
import smtplib
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Optional

from ..config import ROOT, get_settings

log = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.readonly",
]
CALENDAR_SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]

# "FEEDBACK digest-20260825 a1b2c3d4e5f6a7b8 up"
FEEDBACK_RE = re.compile(
    r"FEEDBACK\s+(?P<digest>[\w-]+)\s+(?P<story>[0-9a-f]{6,32})\s+(?P<signal>up|down)",
    re.IGNORECASE,
)


class CalendarUnavailable(RuntimeError):
    """We could not read the calendar. Distinct from "the calendar is empty" -- the
    scheduler must not log "no conflicting meeting" when it never got to look."""


class TransportError(RuntimeError):
    pass


def _credentials(scopes: list[str]):
    """Load or refresh OAuth credentials. Raises if the user hasn't authorised yet."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    settings = get_settings()
    token_path = ROOT / settings.gmail_token_path
    creds_path = ROOT / settings.gmail_credentials_path

    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), scopes)
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            token_path.write_text(creds.to_json())
            return creds
        except Exception as exc:
            log.warning("token refresh failed: %s", exc)
    if not creds_path.exists():
        raise TransportError(
            f"{creds_path.name} not found — download OAuth client credentials from "
            f"Google Cloud Console and place them at {creds_path}"
        )
    # Interactive consent. Only ever runs on a human's machine, never in cron.
    flow = InstalledAppFlow.from_client_secrets_file(str(creds_path), scopes)
    creds = flow.run_local_server(port=0)
    token_path.write_text(creds.to_json())
    return creds


def _service(api: str, version: str, scopes: list[str]):
    from googleapiclient.discovery import build
    return build(api, version, credentials=_credentials(scopes), cache_discovery=False)


def _build_message(to: str, subject: str, html: str, text: str, sender: str) -> EmailMessage:
    msg = EmailMessage()
    msg["To"] = to
    msg["From"] = sender
    msg["Subject"] = subject
    msg.set_content(text)                 # plain-text alternative first
    msg.add_alternative(html, subtype="html")
    return msg


def send_via_gmail(to: str, subject: str, html: str, text: str, sender: str) -> str:
    service = _service("gmail", "v1", SCOPES)
    msg = _build_message(to, subject, html, text, sender)
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    sent = service.users().messages().send(userId="me", body={"raw": raw}).execute()
    return sent.get("id", "sent")


def send_via_smtp(to: str, subject: str, html: str, text: str, sender: str) -> str:
    settings = get_settings()
    if not (settings.smtp_user and settings.smtp_password):
        raise TransportError("SMTP fallback not configured (SMTP_USER / SMTP_PASSWORD)")
    msg = _build_message(to, subject, html, text, settings.smtp_user)
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as server:
        server.starttls()
        server.login(settings.smtp_user, settings.smtp_password)
        server.send_message(msg)
    return "smtp"


def send(to: str, subject: str, html: str, text: str, sender: str) -> tuple[str, str]:
    """Walk the transport ladder. Returns (transport, detail); raises only if all fail."""
    errors = []
    for name, fn in (("gmail_api", send_via_gmail), ("smtp", send_via_smtp)):
        try:
            return name, fn(to, subject, html, text, sender)
        except Exception as exc:                          # noqa: BLE001
            log.warning("%s transport failed: %s", name, exc)
            errors.append(f"{name}: {exc}")
    raise TransportError(" | ".join(errors))


def fetch_feedback(max_results: int = 50) -> list[dict[str, Any]]:
    """Read FEEDBACK replies out of the mailbox. Returns [] if Gmail is unreachable."""
    try:
        service = _service("gmail", "v1", SCOPES)
        listing = service.users().messages().list(
            userId="me", q="subject:FEEDBACK newer_than:14d", maxResults=max_results
        ).execute()
    except Exception as exc:                              # noqa: BLE001
        log.warning("could not read feedback mailbox: %s", exc)
        return []

    out: list[dict[str, Any]] = []
    for ref in listing.get("messages", []):
        try:
            msg = service.users().messages().get(
                userId="me", id=ref["id"], format="metadata",
                metadataHeaders=["Subject"],
            ).execute()
        except Exception:
            continue
        headers = msg.get("payload", {}).get("headers", [])
        subject = next(
            (h["value"] for h in headers if h["name"].lower() == "subject"), ""
        )
        match = FEEDBACK_RE.search(subject)
        if match:
            out.append({
                "message_id": ref["id"],
                "digest_id": match.group("digest"),
                "story_id": match.group("story"),
                "signal": match.group("signal").lower(),
            })
    return out


def first_meeting_before(hour: int, minute: int = 0) -> Optional[Any]:
    """Earliest calendar event today that starts before the scheduled send time.

    Answers a case the brief doesn't cover: a 09:00 briefing is useless to someone whose
    board meeting starts at 08:30. Read-only.

    Returns None when the calendar is reachable and clear; raises CalendarUnavailable when
    it is not reachable at all. Callers treat both as "send at 09:00", but only one of them
    is a statement about the reader's morning.
    """
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from ..config import load_policy

    tz = ZoneInfo(load_policy()["digest"]["timezone"])
    now = datetime.now(tz)
    cutoff = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    try:
        service = _service("calendar", "v3", CALENDAR_SCOPES)
        events = service.events().list(
            calendarId="primary",
            timeMin=now.replace(hour=0, minute=0, second=0).isoformat(),
            timeMax=(cutoff + timedelta(minutes=1)).isoformat(),
            singleEvents=True, orderBy="startTime", maxResults=10,
        ).execute().get("items", [])
    except Exception as exc:                              # noqa: BLE001
        log.info("calendar unavailable (non-fatal): %s", exc)
        raise CalendarUnavailable(str(exc)) from exc

    for event in events:
        start = event.get("start", {}).get("dateTime")
        if not start:
            continue                                      # all-day events don't move the send
        try:
            starts_at = datetime.fromisoformat(start).astimezone(tz)
        except ValueError:
            continue
        if now < starts_at < cutoff:
            return {"summary": event.get("summary", "(busy)"), "start": starts_at}
    return None
