"""Command line entrypoint.

    python -m agent --dry-run       # full pipeline, writes samples/, sends nothing
    python -m agent --send          # the real 09:00 briefing
    python -m agent --deadman       # 10:00 watchdog: did today's digest actually go out?
    python -m agent --breaking      # 30-min sweep, fires only on materiality-5 news
    python -m agent --learn         # read feedback replies, update weights
    python -m agent --replay 2026-08-24   # re-run a past day against current weights

Every mode shares one graph and one state object, so a failure drill (`--broken-sources`)
exercises exactly the code path the 09:00 run uses.
"""
from __future__ import annotations

import argparse
import logging
import sys
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .config import DATA_DIR, get_settings, load_policy
from .graph import build_graph
from .state import DigestState
from .store.db import Store
from .tools.llm import LLM

log = logging.getLogger("agent")


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )
    for noisy in ("httpx", "httpcore", "googleapiclient", "urllib3", "cssutils"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _checkpointer():
    """SqliteSaver, if available. A missing checkpointer degrades the run, not kills it."""
    try:
        from langgraph.checkpoint.sqlite import SqliteSaver
        import sqlite3
        conn = sqlite3.connect(str(DATA_DIR / "checkpoints.db"), check_same_thread=False)
        return SqliteSaver(conn)
    except Exception as exc:                                  # noqa: BLE001
        log.warning("checkpointing disabled: %s", exc)
        return None


def _run(mode: str, store: Store, llm: LLM, **overrides) -> DigestState:
    graph = build_graph(store, llm, checkpointer=_checkpointer())
    run_id = f"{mode}-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:6]}"
    store.start_run(run_id, mode)

    # The thread is keyed on (mode, day), not on run_id. A unique-per-invocation thread
    # would make the checkpointer decorative: a process killed mid-classify comes back as
    # a *new* process, and a new run_id means a new thread means re-fetching 30 feeds and
    # re-paying for every token. Keyed on the day, the relaunch finds the interrupted
    # thread and picks up at the node that never finished.
    thread = f"{mode}-{datetime.now(timezone.utc):%Y%m%d}"
    config = {"configurable": {"thread_id": thread}, "recursion_limit": 50}

    resuming = False
    if graph.checkpointer is not None:
        try:
            # `next` is the set of nodes that were still owed work when the checkpoint was
            # written. Non-empty means the last attempt on this thread died mid-graph.
            resuming = bool(graph.get_state(config).next)
        except Exception as exc:                              # noqa: BLE001
            log.warning("could not read checkpoint, starting fresh: %s", exc)

    if resuming:
        # `None` as input is what tells LangGraph to continue the existing thread rather
        # than start a new pass over it. Passing a fresh state here would silently discard
        # everything the dead process had already done.
        log.info("resuming interrupted run on thread %s", thread)
        final = graph.invoke(None, config=config)
        state = DigestState.model_validate(final)
        state.note("resumed_from_checkpoint", 1)
        return state

    state = DigestState(run_id=run_id, mode=mode, **overrides)
    final = graph.invoke(state, config=config)
    return DigestState.model_validate(final)


def _report(state: DigestState) -> None:
    ok = sum(1 for s in state.source_health if s.ok)
    print("\n" + "=" * 68)
    print(f"  {state.digest_id}   mode={state.digest.mode if state.digest else state.mode}")
    print("=" * 68)
    print(f"  window     {state.window_start:%d %b %H:%M} → {state.window_end:%d %b %H:%M} UTC"
          + ("   [catching up]" if state.catching_up else ""))
    print(f"  sources    {ok}/{len(state.source_health)} healthy")
    st = state.stats
    print(f"  articles   {st.get('fetched', 0)} fetched → {st.get('after_prefilter', 0)} candidates "
          f"→ {st.get('clusters', 0)} clusters → {len(state.stories)} lead "
          f"+ {len(state.also_noted)} also-noted")
    if state.drops:
        top = sorted(state.drops.items(), key=lambda kv: -kv[1])
        print("  dropped    " + ", ".join(f"{k}={v}" for k, v in top))
    # A suppressed interrupt has no transport, which would print as a blank line and read
    # like a bug. Say which gate stopped it instead.
    suppressed = next((k for k in state.stats if k.startswith("breaking_suppressed_")), None)
    if suppressed:
        print("  interrupt  suppressed — " + suppressed.removeprefix("breaking_suppressed_")
              .replace("_", " "))
    else:
        print(f"  transport  {state.transport}"
              + (f" → {state.output_path}" if state.output_path else ""))
    for i, s in enumerate(state.stories, 1):
        print(f"\n  {i}. [{s.classification.category.value}·m{s.classification.materiality}"
              f"·{s.score:.2f}] {s.title[:78]}")
        print(f"     {s.publication}")
    if state.errors:
        print("\n  errors:")
        for e in state.errors[:8]:
            print(f"    - {e}")
    print()


def _deadman(store: Store, llm: LLM) -> int:
    """Did today's briefing actually go out? If not, send raw headlines and say why.

    This runs as its own cron entry, not inside the daily graph -- a watchdog that shares a
    process with the thing it watches is not a watchdog.
    """
    from .nodes.deliver import deliver_deadman
    from .nodes.ingest import ingest, load_context
    from .nodes.prefilter import prefilter

    policy = load_policy()["digest"]
    today = datetime.now(ZoneInfo(policy["timezone"])).strftime("%Y%m%d")
    digest_id = f"digest-{today}"
    if store.digest_exists(digest_id):
        log.info("%s was delivered — watchdog stands down", digest_id)
        return 0

    log.warning("%s missing — sending degraded briefing", digest_id)
    run_id = f"deadman-{today}"
    store.start_run(run_id, "deadman")
    state = DigestState(run_id=run_id, mode="deadman", digest_id=f"deadman-{today}")
    try:
        state = prefilter(ingest(load_context(state, store), store), store)
    except Exception as exc:                                  # noqa: BLE001
        state.errors.append(f"deadman ingest failed: {exc}")
    state = deliver_deadman(state, store)
    store.finish_run(run_id, "degraded", {"articles": len(state.articles)},
                     error="; ".join(state.errors[:3]))
    print(f"degraded briefing → {state.transport} {state.output_path}")
    return 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agent", description="FinTech Intelligence Agent")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="run everything, send nothing")
    mode.add_argument("--send", action="store_true", help="generate and email the briefing")
    mode.add_argument("--breaking", action="store_true", help="materiality-5 interrupt sweep")
    mode.add_argument("--deadman", action="store_true", help="watchdog: was today's digest sent?")
    mode.add_argument("--learn", action="store_true", help="ingest feedback, update weights")
    mode.add_argument("--replay", metavar="YYYY-MM-DD", help="re-run a past day's window")
    p.add_argument("--broken-sources", type=int, default=0, metavar="N",
                   help="failure drill: point N sources at a dead port")
    p.add_argument("--no-llm", action="store_true", help="force the heuristic classifier")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)

    _setup_logging(args.verbose)
    settings = get_settings()
    if not (args.send or args.deadman or args.learn):
        settings.dry_run = True
    if args.no_llm:
        settings.deepseek_api_key = ""
    if not settings.llm_enabled:
        log.warning("DEEPSEEK_API_KEY not set — classification falls back to heuristics")

    if args.broken_sources:
        from .config import load_sources
        srcs = load_sources()["feeds"]
        for s in srcs[: args.broken_sources]:
            s["url"] = "http://127.0.0.1:1/dead.xml"
        log.warning("failure drill: %d sources pointed at a dead port", args.broken_sources)

    store = Store(settings.db_path)
    llm = LLM(settings)
    try:
        if args.deadman:
            return _deadman(store, llm)
        if args.learn:
            from .nodes.learn import learn
            note = learn(store)
            print(note or "no new feedback")
            return 0

        overrides: dict = {}
        if args.replay:
            day = datetime.strptime(args.replay, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            overrides = {
                "window_start": day,
                "window_end": day + timedelta(days=1),
                "digest_id": f"replay-{args.replay}",
            }
        state = _run("breaking" if args.breaking else "normal", store, llm, **overrides)
        _report(state)
        # A suppressed interrupt sets `fatal` to end the graph early, but it is a correct
        # outcome, not a failure -- exiting non-zero would make cron mail an alert every
        # hour on a quiet day, which is precisely what the gate exists to prevent.
        if args.breaking:
            return 0
        return 0 if not state.fatal else 2
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
