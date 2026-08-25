"""Persist the run. The node that makes tomorrow's run smarter than today's.

Three things get written, and each one buys something specific:

* **articles** — the seen-set, so a story that ran yesterday is not re-surfaced tomorrow
  when a slow outlet finally picks it up.
* **digest + digest_items** — the audit trail, the `--replay` corpus, and the join target
  for `FEEDBACK <digest_id> <story_id>` replies. Without the items row, feedback has
  nothing to attach to and the learning loop is dead on arrival.
* **watermark** — advanced only on a successful send, and only to the newest timestamp we
  actually processed. That is what turns a missed day into a caught-up backlog instead of
  a silently skipped one.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from ..config import get_settings
from ..state import DigestState
from ..store.db import Store

log = logging.getLogger(__name__)


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def _watermark(state: DigestState) -> datetime | None:
    """Newest publication time we actually saw, clamped to the window end.

    Deliberately *not* `now`. If the feeds were an hour behind, advancing to `now` would
    silently skip whatever they published in that hour.
    """
    seen = [a.published_at for a in state.articles
            if a.published_at and not a.published_estimated]
    if not seen:
        return state.window_end
    newest = max(seen)
    if state.window_end and newest > state.window_end:
        return state.window_end
    return newest


def _log_run(state: DigestState, status: str) -> None:
    """One JSON object per run. Cheap observability that survives the process."""
    settings = get_settings()
    path = Path(settings.log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "run_id": state.run_id,
        "digest_id": state.digest_id,
        "at": datetime.now(timezone.utc).isoformat(),
        "mode": state.mode,
        "status": status,
        "transport": state.transport,
        "window": [_iso(state.window_start), _iso(state.window_end)],
        "catching_up": state.catching_up,
        "stories": len(state.stories),
        "also_noted": len(state.also_noted),
        "sources_ok": sum(1 for s in state.source_health if s.ok),
        "sources_total": len(state.source_health),
        "drops": state.drops,
        "stats": state.stats,
        "errors": state.errors[:10],
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def record(state: DigestState, store: Store) -> DigestState:
    now = datetime.now(timezone.utc).isoformat()

    delivered = state.sent and state.transport not in ("dry_run", "file")

    # 1. seen-set -- every in-window candidate, kept or screened out, so a reprint
    #    tomorrow isn't re-evaluated. Written only when the digest actually went out:
    #    a dry run that marked items seen would silently blank the next real briefing.
    if delivered and state.seen_candidates:
        store.record_articles([
            {**row, "first_seen_at": now} for row in state.seen_candidates
        ])

    # 2. the digest itself, plus its items (the feedback join target).
    if state.digest is not None:
        store.record_digest(
            digest_id=state.digest_id,
            mode=state.digest.mode,
            story_count=len(state.stories),
            payload=state.html,
            sent=state.sent,
            transport=state.transport,
        )
        store.record_digest_items(state.digest_id, [
            {
                "digest_id": state.digest_id, "story_id": s.id, "rank": i,
                "title": s.title, "url": s.url, "publication": s.publication,
                "entity": s.classification.entity,
                "category": s.classification.category.value,
                "score": round(s.score, 4),
            }
            for i, s in enumerate(state.stories + state.also_noted)
        ])

    # 3. watermark -- only on a real send. A dry run must not consume the window, or the
    #    next real run would think the news had already been delivered.
    if delivered:
        wm = _watermark(state)
        if wm:
            store.set_watermark(wm)
            log.info("watermark advanced to %s", wm.isoformat())
    elif state.transport == "dry_run":
        log.info("dry run — watermark left at its previous value")

    status = "ok" if state.sent else ("dry_run" if state.transport == "dry_run" else "degraded")
    stats = {
        **state.stats,
        "stories": len(state.stories),
        "also_noted": len(state.also_noted),
        "drops": sum(state.drops.values()),
    }
    store.finish_run(state.run_id, status, stats, error="; ".join(state.errors[:5]))
    _log_run(state, status)
    return state
