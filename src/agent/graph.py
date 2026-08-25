"""LangGraph wiring.

Nodes are pure `DigestState -> DigestState` functions defined in `agent/nodes/`. They have
no LangGraph imports and are unit-tested directly. This module only binds dependencies and
declares the topology, retries and checkpointing.

The checkpointer is not decoration: `ingest` fetches 30+ feeds and `classify` spends real
tokens, so a crash in `deliver` must not re-run either. Resuming with the same thread_id
replays from the last completed node.
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy

from .config import load_policy
from .nodes.breaking import gate as breaking_gate
from .nodes.classify import classify, summarize
from .nodes.compose import compose
from .nodes.dedupe import dedupe
from .nodes.deliver import deliver
from .nodes.ingest import ingest, load_context
from .nodes.prefilter import prefilter
from .nodes.rank import rank
from .nodes.record import record
from .state import DigestState
from .store.db import Store
from .tools.llm import LLM

log = logging.getLogger(__name__)


def _bind(fn: Callable, **deps: Any) -> Callable[[DigestState], DigestState]:
    """Adapt a dependency-taking node into LangGraph's single-argument signature."""
    def node(state: DigestState) -> DigestState:
        return fn(state, **deps)
    node.__name__ = fn.__name__
    return node


def _after_rank(state: DigestState) -> str:
    """Only an interrupt sweep passes through the gate; the daily digest goes straight on."""
    return "breaking_gate" if state.mode == "breaking" else "compose"


def _gate_verdict(state: DigestState) -> str:
    """A suppressed interrupt ends the run. Nothing is composed, nothing is sent, and
    `record` still writes the run log -- so "we looked and stayed quiet" is auditable."""
    return "record" if state.fatal else "compose"


def _has_candidates(state: DigestState) -> str:
    """Nothing survived filtering is a legitimate outcome, not an error.

    We still compose and send -- a quiet-day note. Silence would be indistinguishable
    from a crashed pipeline, which is the one thing a daily briefing must never be.
    """
    return "classify" if state.clusters else "compose"


def build_graph(store: Store, llm: LLM, checkpointer=None):
    policy = load_policy()["resilience"]
    # Transient network faults are retried; a bad config or a bug is not worth retrying.
    net_retry = RetryPolicy(max_attempts=policy["llm_max_retries"] + 1, initial_interval=2.0)

    g = StateGraph(DigestState)
    g.add_node("load_context", _bind(load_context, store=store))
    g.add_node("ingest", _bind(ingest, store=store), retry_policy=net_retry)
    g.add_node("prefilter", _bind(prefilter, store=store))
    g.add_node("dedupe", _bind(dedupe))
    g.add_node("classify", _bind(classify, llm=llm), retry_policy=net_retry)
    g.add_node("summarize", _bind(summarize, llm=llm), retry_policy=net_retry)
    g.add_node("rank", _bind(rank))
    g.add_node("breaking_gate", _bind(breaking_gate, store=store))
    g.add_node("compose", _bind(compose))
    g.add_node("deliver", _bind(deliver, store=store), retry_policy=net_retry)
    g.add_node("record", _bind(record, store=store))

    g.add_edge(START, "load_context")
    g.add_edge("load_context", "ingest")
    g.add_edge("ingest", "prefilter")
    g.add_edge("prefilter", "dedupe")
    g.add_conditional_edges("dedupe", _has_candidates,
                            {"classify": "classify", "compose": "compose"})
    g.add_edge("classify", "summarize")
    g.add_edge("summarize", "rank")
    g.add_conditional_edges("rank", _after_rank,
                            {"breaking_gate": "breaking_gate", "compose": "compose"})
    g.add_conditional_edges("breaking_gate", _gate_verdict,
                            {"record": "record", "compose": "compose"})
    g.add_edge("compose", "deliver")
    g.add_edge("deliver", "record")
    g.add_edge("record", END)

    return g.compile(checkpointer=checkpointer)
