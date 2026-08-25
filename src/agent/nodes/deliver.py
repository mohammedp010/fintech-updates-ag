"""Render and send. The one node whose failure the executive actually notices.

Three rules govern everything here:

1. **Idempotent.** A retry, a checkpoint resume, or a second cron fire on the same day must
   not send twice. `digest_id` is the key; `store.digest_exists` is the guard.
2. **Never raise.** A delivery failure downgrades the run, it does not abort it. `record`
   still runs, the failure lands in the `runs` table, and the dead-man's switch sees it.
3. **Never lose the payload.** If both transports fail, the digest is written to
   `data/outbox/` so it can be sent by hand and is not gone.
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from ..config import DATA_DIR, ROOT, get_settings
from ..nodes.compose import render_html, render_text, subject_line
from ..state import DigestState
from ..store.db import Store

log = logging.getLogger(__name__)

SAMPLES_DIR = ROOT / "samples"
OUTBOX_DIR = DATA_DIR / "outbox"


def _write(directory: Path, digest_id: str, html: str, text: str) -> str:
    directory.mkdir(parents=True, exist_ok=True)
    html_path = directory / f"{digest_id}.html"
    html_path.write_text(html, encoding="utf-8")
    (directory / f"{digest_id}.txt").write_text(text, encoding="utf-8")
    return str(html_path)


def deliver(state: DigestState, store: Store, dry_run: bool | None = None) -> DigestState:
    settings = get_settings()
    dry_run = settings.dry_run if dry_run is None else dry_run
    digest = state.digest
    if digest is None:                         # compose never fails, but don't assume it
        state.errors.append("deliver: no digest to send")
        state.transport = "none"
        return state

    recipient = settings.recipient_email
    state.subject = subject_line(digest)
    state.text = render_text(digest)
    state.html = render_html(digest, recipient)

    # --- idempotency ------------------------------------------------------------------
    # Checkpoint resume and duplicate cron fires both land here with the same digest_id.
    if store.digest_exists(digest.digest_id):
        log.info("digest %s already sent; skipping", digest.digest_id)
        state.transport = "skipped_duplicate"
        state.sent = True
        state.note("duplicate_send_suppressed", 1)
        return state

    if dry_run:
        state.output_path = _write(SAMPLES_DIR, digest.digest_id, state.html, state.text)
        state.transport = "dry_run"
        state.sent = False
        log.info("dry run -> %s", state.output_path)
        return state

    if not recipient:
        state.errors.append("deliver: RECIPIENT_EMAIL is not configured")
        state.output_path = _write(OUTBOX_DIR, digest.digest_id, state.html, state.text)
        state.transport = "file"
        return state

    # --- the transport ladder ---------------------------------------------------------
    from ..tools.gmail import TransportError, send

    sender = f"{settings.sender_name} <{settings.smtp_user or 'me'}>"
    try:
        transport, detail = send(
            to=recipient, subject=state.subject, html=state.html,
            text=state.text, sender=sender,
        )
        state.transport = transport
        state.sent = True
        log.info("sent %s via %s (%s)", digest.digest_id, transport, detail)
    except TransportError as exc:
        # Both Gmail and SMTP are down. Keep the payload, mark the run degraded, carry on.
        state.errors.append(f"deliver: all transports failed — {exc}")
        state.output_path = _write(OUTBOX_DIR, digest.digest_id, state.html, state.text)
        state.transport = "file"
        state.sent = False
        log.error("delivery failed, payload saved to %s", state.output_path)
    return state


def deliver_deadman(state: DigestState, store: Store) -> DigestState:
    """Degraded send: raw headlines, plain text, no LLM involved.

    Fired by the 10:00 IST watchdog when no digest was recorded for today. The point is
    that an executive who got nothing at 09:00 learns *why* rather than assuming a quiet
    news day. Degrade, never disappear.
    """
    settings = get_settings()
    lines = [
        "DIGEST DEGRADED",
        "",
        "The 9:00 AM briefing could not be generated normally today.",
        "Raw headlines matched in the window are below, unranked and unsummarised.",
        "",
    ]
    for art in state.articles[:25]:
        when = art.published_at.strftime("%H:%M") if art.published_at else "  ?  "
        lines.append(f"- [{when}] {art.title} — {art.publication}\n  {art.canonical_url}")
    if not state.articles:
        lines.append("- (no articles could be retrieved)")
    if state.errors:
        lines += ["", "Errors:"] + [f"- {e}" for e in state.errors[:10]]
    body = "\n".join(lines)

    subject = f"[Degraded] FinTech Brief — {datetime.now().strftime('%d %b')}"
    state.subject, state.text, state.html = subject, body, f"<pre>{body}</pre>"

    if settings.dry_run or not settings.recipient_email:
        state.output_path = _write(SAMPLES_DIR, "digest-degraded", state.html, body)
        state.transport = "dry_run"
        return state

    from ..tools.gmail import TransportError, send
    try:
        transport, _ = send(
            to=settings.recipient_email, subject=subject, html=state.html,
            text=body, sender=f"{settings.sender_name} <{settings.smtp_user or 'me'}>",
        )
        state.transport, state.sent = transport, True
    except TransportError as exc:
        state.errors.append(f"deadman: {exc}")
        state.output_path = _write(OUTBOX_DIR, "degraded", state.html, body)
        state.transport = "file"
    return state
