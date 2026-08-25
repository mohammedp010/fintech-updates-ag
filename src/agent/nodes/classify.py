"""Node 5-6: relevance classification and grounded summarization.

Batched ~10 stories per call: one round trip per batch instead of per story keeps a
150-cluster run to ~15 calls. Batches fail independently, so one malformed response
costs ten stories, not the run.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

from ..config import CONFIG_DIR, load_policy
from ..models import Category, Classification, DropReason, Story
from ..state import DigestState
from ..tools.llm import LLM

log = logging.getLogger(__name__)
PROMPTS = CONFIG_DIR.parent / "prompts"

BATCH = 10
_NUM = re.compile(r"\d[\d,.]*")
# A figure carrying a magnitude unit is material whatever its digit count -- the
# small-int exemption below must never cover it. "Rs 25 crore" vs "Rs 2.5 crore" is a
# 10x error the reader cannot catch, and "25" is two digits.
_UNIT_NUM = re.compile(
    r"(\d[\d,.]*)\s*(?:%|per ?cent|bps|basis points?|crore|lakh|billion|million|trillion|bn|mn|trn|cr\b)",
    re.IGNORECASE,
)


def _prompt(name: str) -> str:
    return (PROMPTS / name).read_text(encoding="utf-8")


def _exemplar_block(state: DigestState) -> str:
    """Inject learned exemplars as few-shots.

    This is the mechanism by which feedback actually changes behaviour: a thumbs-down
    becomes a negative example in the next morning's classifier prompt. No fine-tuning,
    and a reviewer can read exactly what the agent learned.
    """
    if not state.exemplars:
        return ""
    lines = [
        "\n## Learned from this reader's feedback\n",
        "These are real verdicts from the executive on past stories. Weight them heavily.\n",
    ]
    for ex in state.exemplars:
        verdict = "KEEP" if ex["label"] == "keep" else "DROP"
        reason = f" — {ex['reason']}" if ex.get("reason") else ""
        lines.append(f"- `{ex['headline']}` → **{verdict}**{reason}")
    return "\n".join(lines)


def _render_batch(clusters, field: str = "brief") -> str:
    out = []
    for i, c in enumerate(clusters, 1):
        a = c.canonical
        flag = "  [contains a price-movement phrase — apply the critical rule]" if a.price_flagged else ""
        body = a.summary[:1200] if field == "full" else a.summary[:400]
        out.append(
            f"### Story {i}{flag}\n"
            f"Headline: {a.title}\n"
            f"Publication: {a.publication}\n"
            f"Entities detected: {', '.join(a.entities) or 'none'}\n"
            f"Source text: {body or '(no summary text available)'}\n"
        )
    return "\n".join(out)


def _heuristic(cluster) -> Classification:
    """Fallback when the LLM is unreachable.

    Deliberately conservative: keep the item, assign a low-but-nonzero materiality, and let
    ranking sort it out. A degraded digest of plausible stories beats no digest at all.
    """
    a = cluster.canonical
    text = f"{a.title} {a.summary}".lower()
    rules = [
        (Category.ENFORCEMENT, 4, ("penalt", "fine", "bars ", "barred", "restrict", "order against", "show cause")),
        (Category.REGULATORY, 4, ("rbi ", "sebi", "circular", "norms", "guidelines", "framework", "directive")),
        (Category.MA, 4, ("acquir", "merger", "stake buy", "takeover", "acquisition")),
        (Category.LEADERSHIP, 4, ("ceo", "managing director", "chairman", "resign", "appoint", "steps down")),
        (Category.CREDIT_QUALITY, 3, ("npa", "bad loan", "asset quality", "slippage", "provision", "default")),
        (Category.CAPITAL, 3, ("raise", "bond", "capital", "qip", "fund-rais", "tier-1", "tier 1")),
        (Category.RESULTS, 3, ("q1", "q2", "q3", "q4", "profit", "earnings", "net interest")),
        (Category.PRODUCT, 2, ("launch", "partner", "tie-up", "scheme", "fund")),
    ]
    # "Judge the subject, not the words" has to hold on the degraded path too. Without the
    # LLM we can't tell "shares fall after CEO resigns" from "why shares are falling today",
    # so a price-flagged item keeps its category but loses the materiality that would put it
    # in the top six -- unless a hard event word (fine, merger, resignation) is also present.
    substantive = {Category.ENFORCEMENT, Category.MA, Category.LEADERSHIP,
                   Category.CREDIT_QUALITY}
    for category, materiality, needles in rules:
        if any(n in text for n in needles):
            if a.price_flagged and category not in substantive:
                materiality = min(materiality, 2)
            return Classification(
                relevant=True, entity=a.entities[0] if a.entities else None,
                category=category, materiality=materiality,
                reason="heuristic fallback (LLM unavailable)",
            )
    return Classification(
        relevant=True, entity=a.entities[0] if a.entities else None,
        category=Category.OTHER, materiality=2, reason="heuristic fallback (LLM unavailable)",
    )


def classify(state: DigestState, llm: LLM) -> DigestState:
    system = _prompt("classify.md") + _exemplar_block(state)
    stories: list[Story] = []
    degraded = False

    for start in range(0, len(state.clusters), BATCH):
        batch = state.clusters[start : start + BATCH]
        result = llm.json(system, _render_batch(batch)) if llm.available else None

        if not isinstance(result, list):
            if llm.available:
                log.warning("classify batch %d failed; falling back to heuristic", start // BATCH)
                state.drop(DropReason.CLASSIFY_FAILED, 0)
            degraded = True
            for cluster in batch:
                stories.append(Story(cluster=cluster, classification=_heuristic(cluster)))
            continue

        by_n = {}
        for item in result:
            if isinstance(item, dict) and "n" in item:
                try:
                    by_n[int(item["n"])] = item
                except (TypeError, ValueError):
                    continue

        for i, cluster in enumerate(batch, 1):
            raw = by_n.get(i)
            if raw is None:
                stories.append(Story(cluster=cluster, classification=_heuristic(cluster)))
                continue
            try:
                classification = Classification(**{
                    k: v for k, v in raw.items()
                    if k in {"relevant", "entity", "category", "materiality", "reason", "event_key"}
                })
            except Exception:
                classification = _heuristic(cluster)
            if not classification.relevant:
                state.drop(DropReason.NOT_RELEVANT)
                continue
            stories.append(Story(cluster=cluster, classification=classification))

    if degraded and llm.available:
        state.errors.append("classifier degraded to heuristics for some batches")
    elif not llm.available:
        state.errors.append("LLM unavailable — entire run used heuristic classification")

    state.stories = _merge_events(state, stories)
    state.note("after_classify", len(state.stories))
    return state



def _merge_events(state: DigestState, stories: list[Story]) -> list[Story]:
    """Second-pass dedupe on the classifier's event_key.

    Lexical clustering provably cannot reach this case. "No material event requiring
    disclosure: Federal Bank clarifies on Jana SFB merger" and "Federal Bank slips 4% as
    lender clarifies on Jana SFB acquisition" score in the fifties on token overlap and
    share no figure -- but they are one event, and left alone they take two of six slots.
    The classifier already read both; asking it for a slug costs nothing extra.
    """
    merged: dict[str, Story] = {}
    out: list[Story] = []
    for story in stories:
        key = (story.classification.event_key or "").strip().lower()
        if not key:
            out.append(story)
            continue
        first = merged.get(key)
        if first is None:
            merged[key] = story
            out.append(story)
            continue
        # Fold the later article into the earlier story's cluster and keep the higher
        # materiality -- one outlet may have understood the significance better.
        first.cluster.others.append(story.cluster.canonical)
        first.cluster.others.extend(story.cluster.others)
        first.classification.materiality = max(
            first.classification.materiality, story.classification.materiality
        )
        state.drop(DropReason.DUPLICATE)
    return out

def _is_grounded(text: str, source: str) -> bool:
    """Reject summaries containing numbers absent from the source.

    Cheap, and it catches the failure mode that actually matters in a briefing: a
    confidently invented figure. Numbers only — prose paraphrase is legitimate, an
    invented basis-point count is not.
    """
    def _clean(n: str) -> str:
        return n.replace(",", "").rstrip(".")

    source_numbers = {_clean(n) for n in _NUM.findall(source)}
    material = {_clean(n) for n in _UNIT_NUM.findall(text)}

    for num in _NUM.findall(text):
        cleaned = _clean(num)
        # Small bare integers ("3 new directors", "Q2") appear everywhere and would gut
        # the digest with false rejections. Small integers *with a unit* do not get the
        # exemption -- see _UNIT_NUM.
        if len(cleaned) <= 2 and cleaned.isdigit() and cleaned not in material:
            continue
        if cleaned not in source_numbers:
            return False
    return True


def summarize(state: DigestState, llm: LLM) -> DigestState:
    """Summarize only the stories that can still make the digest.

    Ranking runs first on materiality alone, so we pay for summaries of ~12 candidates
    rather than all 150 survivors.
    """
    policy = load_policy()["digest"]
    budget = policy["max_stories"] + policy["max_also_noted"] + 4
    candidates = sorted(
        state.stories, key=lambda s: s.classification.materiality, reverse=True
    )[:budget]

    system = _prompt("summarize.md")
    for start in range(0, len(candidates), BATCH):
        batch = candidates[start : start + BATCH]
        result = llm.json(system, _render_batch([s.cluster for s in batch], field="full")) \
            if llm.available else None

        if not isinstance(result, list):
            for story in batch:                   # degrade to the publisher's own summary
                story.synopsis = (story.cluster.canonical.summary or story.title)[:320]
                story.why_it_matters = ""
            continue

        by_n = {int(i["n"]): i for i in result if isinstance(i, dict) and "n" in i}
        for i, story in enumerate(batch, 1):
            raw = by_n.get(i, {})
            synopsis = str(raw.get("synopsis") or "").strip()
            why = str(raw.get("why_it_matters") or "").strip()
            source = story.cluster.canonical.text_for_grounding

            if synopsis and not _is_grounded(synopsis, source):
                story.grounded = False
                synopsis = (story.cluster.canonical.summary or story.title)[:320]
                why = ""
            story.synopsis = synopsis or (story.cluster.canonical.summary or story.title)[:320]
            story.why_it_matters = why

    state.stories = candidates
    state.note("summarized", len(candidates))
    return state
