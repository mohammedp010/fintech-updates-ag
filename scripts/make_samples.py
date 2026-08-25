"""Render the three states a recipient can actually receive.

A single happy-path sample says nothing about the two mornings that decide whether an
executive keeps trusting the agent: the day there is genuinely no news, and the day the
pipeline is hurt. Both go through the same compose/render path as a real send -- these are
renders, not mockups.

    python scripts/make_samples.py
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent.config import get_settings                       # noqa: E402
from agent.models import Digest, SourceHealth               # noqa: E402
from agent.nodes.compose import render_html, render_text, subject_line  # noqa: E402

NOW = datetime.now(timezone.utc)
SAMPLES = ROOT / "samples"


def _write(name: str, digest: Digest, recipient: str) -> None:
    (SAMPLES / f"{name}.html").write_text(render_html(digest, recipient))
    (SAMPLES / f"{name}.txt").write_text(render_text(digest))
    print(f"{name:24} {subject_line(digest)}")


def _base(**kw) -> Digest:
    return Digest(
        digest_id=kw.pop("digest_id", "sample"),
        generated_at=NOW,
        window_start=NOW - timedelta(hours=24),
        window_end=NOW,
        **kw,
    )


def main() -> int:
    SAMPLES.mkdir(exist_ok=True)
    recipient = get_settings().recipient_email or "reader@example.com"
    healthy = [SourceHealth(source_id=f"s{i}", name=f"Source {i}", ok=True, items=30)
               for i in range(32)]

    # Quiet day: everything worked, nothing cleared the bar. The point is that this is a
    # deliberate message rather than an empty inbox -- silence reads as a crash.
    _write("digest-quiet-day", _base(
        digest_id="quiet",
        source_health=healthy,
        stats={"fetched": 780, "after_prefilter": 41, "clusters": 33},
        learning_note="Tuned overnight on 3👍/1👎: raised Reserve Bank of India, more enforcement.",
    ), recipient)

    # Degraded: a third of the feeds are down. The footer has to say so, or a thin digest
    # gets mistaken for a quiet news day and the outage goes unreported for a week.
    hurt = healthy[:21] + [
        SourceHealth(source_id=f"s{i}", name=f"Source {i}", ok=False,
                     error="ConnectError: connection refused")
        for i in range(21, 32)
    ]
    _write("digest-degraded", _base(
        digest_id="degraded",
        source_health=hurt,
        catching_up=True,
        stats={"fetched": 240, "after_prefilter": 12, "clusters": 9},
    ), recipient)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
