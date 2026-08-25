"""Node 9: build the Digest and render it to HTML + plain text."""
from __future__ import annotations

from datetime import datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, select_autoescape

from ..config import ROOT, get_settings, load_policy
from ..models import Digest
from ..state import DigestState

TEMPLATES = ROOT / "templates"


def _env(digest_id: str, recipient: str) -> Environment:
    policy = load_policy()
    tz = ZoneInfo(policy["digest"]["timezone"])
    labels = {k: v["label"] for k, v in policy["categories"].items()}

    env = Environment(
        loader=FileSystemLoader(TEMPLATES),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )

    def ist(value: datetime | None, fmt: str = "%d %b %H:%M") -> str:
        return value.astimezone(tz).strftime(fmt) if value else "—"

    def label(category) -> str:
        key = getattr(category, "value", str(category))
        return labels.get(key, key.replace("_", " ").title())

    def feedback(story, signal: str) -> str:
        """mailto: feedback link.

        Deliberately not a tracking pixel or a hosted endpoint: a mailto needs no server,
        no domain and no consent banner, and the agent already holds Gmail credentials to
        read the reply. One tap on a phone, and the loop closes.
        """
        subject = quote(f"FEEDBACK {digest_id} {story.id} {signal}")
        body = quote(f"(Optional) why?\n\nStory: {story.title}\n")
        return f"mailto:{recipient}?subject={subject}&body={body}"

    env.filters["ist"] = ist
    env.filters["label"] = label
    env.filters["feedback"] = feedback
    return env


def _headline(digest: Digest) -> tuple[str, str]:
    """Subject-line-grade summary of the morning."""
    n = len(digest.stories)
    if digest.mode == "degraded":
        return "Digest degraded", "The pipeline failed this morning. Raw headlines below."
    if n == 0:
        return "A quiet morning", "Nothing in the last 24 hours meets the bar for your attention."
    top = digest.stories[0]
    entity = top.classification.entity or top.publication
    lead = f"{entity} leads today"
    tail = "1 story" if n == 1 else f"{n} stories"
    extra = f", {len(digest.also_noted)} also noted" if digest.also_noted else ""
    return lead, f"{tail}{extra} from the last 24 hours."


def _quiet_message(digest: Digest) -> str:
    scanned = digest.stats.get("fetched", 0)
    if digest.has_outage:
        return (
            f"Nothing cleared the bar this morning. Note that "
            f"{digest.sources_total - digest.sources_ok} of {digest.sources_total} sources "
            f"were unavailable, so this may be an incomplete picture rather than a quiet day."
        )
    return (
        f"We scanned {scanned} items across {digest.sources_ok} sources and nothing met the "
        f"threshold — no regulatory action, no leadership changes, no material developments "
        f"at the institutions you follow. This is a real result, not a delivery failure."
    )


def subject_line(digest: Digest) -> str:
    tz = ZoneInfo(load_policy()["digest"]["timezone"])
    date = digest.window_end.astimezone(tz).strftime("%d %b")
    if digest.mode == "degraded":
        return f"[Degraded] Fintech Brief — {date}"
    if digest.mode == "breaking":
        top = digest.stories[0].title if digest.stories else "Breaking"
        return f"[Breaking] {top[:80]}"
    if not digest.stories:
        # "A quiet morning" is a claim about the news, and it is false when we could not
        # see a chunk of it. The subject line is the only part some recipients read, so
        # the distinction between "nothing happened" and "we could not tell" belongs
        # there, not only in the footer.
        if digest.has_outage:
            return (f"Fintech Brief — {date} — nothing to report "
                    f"({digest.sources_total - digest.sources_ok} sources down)")
        return f"Fintech Brief — {date} — a quiet morning"
    top = digest.stories[0]
    entity = top.classification.entity or top.publication
    return f"Fintech Brief — {date} — {entity} leads, {len(digest.stories)} stories"


def render_text(digest: Digest) -> str:
    """Plain-text alternative. Required: some clients refuse HTML, and it is the
    fallback body for the dead-man's switch."""
    tz = ZoneInfo(load_policy()["digest"]["timezone"])
    out = [
        f"FINTECH INTELLIGENCE — {digest.window_end.astimezone(tz):%A, %d %B %Y}",
        "=" * 62, "",
    ]
    if not digest.stories:
        out += [_quiet_message(digest), ""]
    for i, story in enumerate(digest.stories, 1):
        published = story.cluster.canonical.published_at
        when = published.astimezone(tz).strftime("%H:%M IST") if published else "—"
        out += [
            f"{i}. {story.title}",
            f"   {story.publication} · {when}",
            f"   {story.synopsis}",
        ]
        if story.why_it_matters:
            out.append(f"   Why it matters: {story.why_it_matters}")
        out += [f"   {story.url}", ""]
    if digest.also_noted:
        out += ["ALSO NOTED", "-" * 62]
        out += [f"· {s.title} — {s.publication}" for s in digest.also_noted]
        out.append("")
    out += [
        "-" * 62,
        f"Scanned {digest.stats.get('fetched', 0)} items from {digest.sources_ok} of "
        f"{digest.sources_total} sources.",
    ]
    if digest.has_outage:
        out.append(
            f"WARNING: {digest.sources_total - digest.sources_ok} sources unavailable — "
            f"coverage may be incomplete."
        )
    if digest.learning_note:
        out.append(digest.learning_note)
    return "\n".join(out)


def render_html(digest: Digest, recipient: str) -> str:
    env = _env(digest.digest_id, recipient)
    headline, subhead = _headline(digest)
    failed = ", ".join(
        sorted({h.name for h in digest.source_health if not h.ok})
    )[:120]
    html = env.get_template("digest.html.j2").render(
        digest=digest,
        headline=headline,
        subhead=subhead,
        quiet_message=_quiet_message(digest),
        failed_sources=failed,
    )
    try:
        from premailer import transform
        return transform(html, remove_classes=True, keep_style_tags=False)
    except Exception:
        return html          # inlining is a nicety; never fail a send over it


def compose(state: DigestState) -> DigestState:
    settings = get_settings()
    digest = Digest(
        digest_id=state.digest_id,
        generated_at=datetime.now(tz=ZoneInfo("UTC")),
        window_start=state.window_start,
        window_end=state.window_end,
        stories=state.stories,
        also_noted=state.also_noted,
        source_health=state.source_health,
        learning_note=state.learning_note,
        mode="quiet" if not state.stories else state.mode,
        catching_up=state.catching_up,
        stats=state.stats,
    )
    state.digest = digest
    return state
