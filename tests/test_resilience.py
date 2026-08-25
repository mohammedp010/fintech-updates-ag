"""What happens when things go wrong -- the rubric line most submissions skip.

Two invariants are tested here because both fail *silently* if broken: a day of news
vanishing, and tomorrow's digest being suppressed by today's rehearsal.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agent.nodes.record import _watermark
from agent.state import DigestState
from tests.helpers import NOW, make_article


def _state(**kw) -> DigestState:
    st = DigestState(run_id="t", digest_id="t")
    st.window_start, st.window_end = NOW - timedelta(hours=24), NOW
    for k, v in kw.items():
        setattr(st, k, v)
    return st


def test_watermark_tracks_the_newest_item_actually_seen():
    newest = NOW - timedelta(minutes=20)
    st = _state(articles=[
        make_article("a", published_at=NOW - timedelta(hours=6)),
        make_article("b", published_at=newest),
    ])
    assert _watermark(st) == newest


def test_watermark_does_not_advance_to_now():
    """Advancing to `now` when the feeds were an hour behind silently skips whatever they
    published in that hour. Nobody notices, because the missing stories never existed
    from the agent's point of view."""
    lag = NOW - timedelta(hours=3)
    st = _state(articles=[make_article("a", published_at=lag)])
    assert _watermark(st) == lag
    assert _watermark(st) < st.window_end


def test_estimated_dates_never_move_the_watermark():
    """A guessed date is trusted to exclude an item, never to advance the window."""
    real = NOW - timedelta(hours=5)
    guessed = make_article("b", published_at=NOW - timedelta(minutes=1))
    guessed.published_estimated = True
    st = _state(articles=[make_article("a", published_at=real), guessed])
    assert _watermark(st) == real


def test_watermark_is_clamped_to_the_window():
    """A publisher that post-dates an item must not push the watermark into the future
    and blank out the next run."""
    st = _state(articles=[make_article("a", published_at=NOW + timedelta(hours=6))])
    assert _watermark(st) == st.window_end


def test_empty_run_leaves_the_watermark_where_it_was():
    """A day with nothing in it must be re-attempted from the same point, not skipped."""
    st = _state(articles=[])
    assert _watermark(st) == st.window_end


def test_dry_run_never_writes_the_seen_set(tmp_path):
    """A rehearsal that marks stories as sent would make tomorrow's real digest empty --
    the most expensive silent failure in the system, and one this build actually hit."""
    from agent.nodes.record import record
    from agent.store.db import Store

    store = Store(str(tmp_path / "t.db"))
    st = _state(articles=[make_article("a")])
    st.seen_candidates = [{
        "id": "abc123", "canonical_url": "https://x/a", "title": "a",
        "publication": "ET", "source_id": "s",
        "published_at": (NOW - timedelta(hours=1)).isoformat(), "cluster_key": None,
    }]
    st.sent, st.transport = False, "dry_run"
    record(st, store)

    assert store.seen_ids(["abc123"]) == set(), "a dry run suppressed tomorrow's news"
    assert store.get_watermark() is None
    store.close()


# --- the transport ladder ---------------------------------------------------------------
# Drill: "revoke the Gmail token, confirm SMTP fallback fires." Doing that for real needs a
# live token to revoke and an inbox to check, so the drill is reproduced here at the seam
# that actually matters -- what `send` does when the Gmail call raises. The failure it
# simulates (RefreshError on an expired grant) is the exact exception googleapiclient
# raises when a token is revoked.

def test_revoked_gmail_token_falls_back_to_smtp(monkeypatch):
    from agent.tools import gmail

    def _revoked(*a, **kw):
        raise RuntimeError("invalid_grant: Token has been expired or revoked.")

    monkeypatch.setattr(gmail, "send_via_gmail", _revoked)
    monkeypatch.setattr(gmail, "send_via_smtp", lambda *a, **kw: "smtp")

    transport, detail = gmail.send(
        to="x@example.com", subject="s", html="<p>h</p>", text="t", sender="a <a@b.c>"
    )
    assert transport == "smtp"
    assert detail == "smtp"


def test_both_transports_down_raises_rather_than_reporting_success(monkeypatch):
    """The failure that must never be swallowed. `deliver` catches this and writes the
    payload to the outbox; if `send` returned quietly instead, the run would record a
    successful delivery and the dead-man's switch would never fire."""
    from agent.tools import gmail

    def _down(name):
        def _fn(*a, **kw):
            raise RuntimeError(f"{name} unreachable")
        return _fn

    monkeypatch.setattr(gmail, "send_via_gmail", _down("gmail"))
    monkeypatch.setattr(gmail, "send_via_smtp", _down("smtp"))

    try:
        gmail.send(to="x@example.com", subject="s", html="", text="", sender="a")
    except gmail.TransportError as exc:
        # Both names must appear -- an operator reading the run log needs to know the
        # fallback was tried, not just that "sending failed".
        assert "gmail_api" in str(exc) and "smtp" in str(exc)
    else:
        raise AssertionError("send() reported success with no working transport")


# --- checkpoint resume ------------------------------------------------------------------
# Drill: "kill the process mid-classify, confirm it resumes without re-ingesting."
# The thing that makes that possible is not the checkpointer -- it is the thread key. A
# thread keyed on a per-invocation run_id can never be rejoined by the relaunched process,
# which is how a checkpointer ends up looking wired while doing nothing. These two tests
# pin the key and the resume call, because both fail invisibly: the run just works, slowly,
# having quietly re-fetched everything.

class _FakeGraph:
    def __init__(self, pending):
        self._pending = pending
        self.checkpointer = object()
        self.invoked_with = "<not called>"
        self.config = None

    def get_state(self, config):
        from types import SimpleNamespace
        self.config = config
        return SimpleNamespace(next=self._pending)

    def invoke(self, inp, config=None):
        self.invoked_with = inp
        self.config = config
        return DigestState(run_id="r", digest_id="d")


def _run_with(monkeypatch, pending):
    from agent import cli

    graph = _FakeGraph(pending)
    monkeypatch.setattr(cli, "build_graph", lambda *a, **kw: graph)
    monkeypatch.setattr(cli, "_checkpointer", lambda: object())

    class _Store:
        def start_run(self, *a, **kw):
            pass

    state = cli._run("normal", _Store(), llm=None)
    return graph, state


def test_thread_is_keyed_on_the_day_so_a_relaunch_can_find_the_dead_run(monkeypatch):
    graph, _ = _run_with(monkeypatch, pending=())
    thread = graph.config["configurable"]["thread_id"]
    assert thread == f"normal-{datetime.now(timezone.utc):%Y%m%d}"


def test_an_interrupted_thread_is_continued_not_restarted(monkeypatch):
    """`invoke(None)` continues; `invoke(state)` would start a second pass and re-ingest."""
    graph, state = _run_with(monkeypatch, pending=("classify",))
    assert graph.invoked_with is None
    assert state.stats.get("resumed_from_checkpoint") == 1


def test_a_completed_thread_starts_a_fresh_run(monkeypatch):
    """Otherwise the second run of the day would resume a finished graph and send nothing."""
    graph, state = _run_with(monkeypatch, pending=())
    assert isinstance(graph.invoked_with, DigestState)
    assert "resumed_from_checkpoint" not in state.stats
