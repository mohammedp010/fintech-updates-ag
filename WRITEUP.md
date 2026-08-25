# FinTech Intelligence Agent — write-up

## Decisions

**The exclusions filter the *subject* of a story, not its words.** `"HDFC Bank shares fall
4% after CEO resigns"` trips every price keyword and is the most important story of the day.
Price patterns therefore only *flag*; the classifier decides whether the move is the story or
its context. Market wraps and conference coverage have no such context and are hard drops.
Both are golden tests.

**Deterministic filtering runs before any token is spent.** The exclusions are named regexes
in `config/policy.yaml`, not prompt text — auditable, and they cut ~80% of items before the
LLM sees them. Every drop is attributed and logged, so a run can be explained, not defended.

**The window is a watermark, not `now − 24h`.** Under a fixed lookback an outage silently
deletes a day of news: those stories never existed from the agent's point of view. The
watermark is the newest publication time actually *seen* — never advanced by a guessed date —
so an outage becomes a backlog labelled "catching up". The seen-set follows the same logic and
is written **only on a real send**; a dry run that marks stories sent empties tomorrow's
digest. This build hit that. It is now a test.

**Dedupe is lexical, deliberately** — no torch for what URL hashing, entity-gated
`token_set_ratio` and an amount fingerprint mostly do. "Mostly" is measured: the true
duplicate *"SBI eyes $10 bn…"* / *"SBI To Garner Nearly $10 Billion…"* scores **72.4**, the
genuinely different *"RBI fines Federal Bank Rs 2 crore"* / *"RBI penalises Kotak Rs 2 crore"*
scores **76.7**. No threshold separates them, and lowering it merges two distinct enforcement
actions — a factual error, worse than a missed merge. An LLM-assigned `event_key` closes the
residue, and does so observably: in the run that produced `samples/`, *"Federal Bank clarifies
on Jana SFB merger report"* and *"Federal Bank falls 4% on report of Jana SFB stake
acquisition"* — two of six slots on the heuristic path — collapsed into one lead item. I did
not over-build a deterministic fallback where the measurement says deterministic cannot work.

## Getting smarter

👍/👎 `mailto:` links prefill a subject the `learn` job reads back through the Gmail API the
agent already holds — no web server, no click tracker. Four things move: publication scores
(Beta-Bernoulli with a shrinkage prior, so one annoyed click nudges rather than erases),
entity weights (EWMA, decaying to neutral after 14 days), category weights, and **exemplars** —
👎'd headlines become negative few-shots in tomorrow's prompt. The last changes the agent's
judgment; the rest change its arithmetic.

`make learning-demo` runs the claim end to end against a throwaway database — real `learn`
node, real `rank` node, only the inbox faked — and prints the diff:

```
before  1. [regulatory 0.963] SBI eyes $10 bn ...            — Business Standard
        3. [ma         0.857] Federal Bank clarifies ...     — Fortune India
after   1. [ma         0.820] Federal Bank clarifies ...     — Fortune India
        3. [regulatory 0.428] SBI eyes $10 bn ...            — Business Standard
```

The footer states what moved overnight — *"down-weighted Business Standard (2×👎), raised
Fortune India (2×👍), less regulatory"* — so the loop is visible without opening the database;
`--replay <date>` re-runs any past day against current weights.

## Edge cases

| | |
|---|---|
| Nothing qualifies | 3-line quiet-day note. **Silence is indistinguishable from a crash.** |
| 40 stories / 9 outlets on one | Hard cap 6 + "also noted", both entity-diversity constrained; clusters elect by source tier. **Topic** diversity is not constrained — see below |
| RBI's invalid RFC-822 dates | `feedparser` returns `None`; a `dateutil` fallback rescues them. Without it every regulator story — the highest-signal items — silently leaves the window |
| Missing `pubDate` | Flagged estimated: trusted to *exclude*, never to admit or advance the watermark |
| Google News base64 links | Publisher URL isn't recoverable server-side; election prefers direct feeds, aggregator items are discounted and labelled |
| Hallucinated figure | Numbers absent from source drop the synopsis. Small bare integers are exempt, small integers *with a unit* are not — "Rs 25 crore" vs "Rs 2.5 crore" is a 10× error the reader cannot catch |
| Bad JSON · duplicate send | Validate → repair → 2 retries → drop the item, not the run; sends are idempotent on `digest_id = date + recipient` |
| Exec's 08:30 meeting | Calendar read moves the send earlier |

## When things go wrong

Circuit breakers per source (3 failures → open 6h); partial fetch is a *success*, and the
footer discloses the gap so a degraded run is never read as a quiet news day. Delivery walks
a ladder: Gmail API → SMTP → `outbox/` and a loud log. A separate 10:00 watchdog sends raw
headlines if nothing went out at 09:00 — **degrade, never disappear.** Checkpoint threads are
keyed on `(mode, day)`, not on the run id: a per-invocation key is one the relaunched process
can never rejoin, which is how a checkpointer ends up looking wired while doing nothing.

Drilled: `make drill` points three feeds at a dead port → **29/32 sources, digest still
ships**, footer reads *"WARNING: 3 sources unavailable — coverage may be incomplete."* The
revoked-token and killed-mid-classify drills sit in `tests/test_resilience.py`, at the seams
that decide them — what `send()` does when Gmail raises `invalid_grant`, and whether an
interrupted thread is continued with `invoke(None)` or silently restarted.

## With more time

**The gap I can see in my own sample first.** In `samples/digest-20260825.html`, four of nine items are variants of *"Indian bank raises offshore debt"*, and item 4 covers a bank already named in item 2. Diversity is constrained on entity, not on theme, so a genuinely busy morning in one funding market crowds out the rest of the sector — the exact failure the six-story cap exists to prevent. The fix is a per-category slot budget in `rank.py`. I left it out rather than tune a constraint on one day's data, but a digest that can go monothematic is a real editorial defect, not a polish item.

Click-through as implicit feedback — far denser than explicit 👍/👎. A labelled relevance set
and eval harness, so prompt changes are measured rather than eyeballed. Embeddings as a
*second* clustering pass where `event_key` and the lexical result disagree, so the two methods
check each other. And resolving Google News redirects through a headless fetch, so every link
points at the publisher.
