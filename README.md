# FinTech Intelligence Agent

A daily 09:00 IST briefing on Indian banks and asset managers. Reads ~32 sources, keeps the
handful of stories that matter, and emails them with a synopsis, the publication name and a
link — excluding share-price moves, conference coverage and general market news.

```
                    ┌─ watermark ─ learned weights ─ calendar ─┐
  load_context ─────┴──> ingest ──> prefilter ──> dedupe ──┬──> classify ──> summarize
   (LangGraph)          32 feeds    no LLM,       cluster  │    DeepSeek     + grounding
                        async,      auditable     events   │                   gate
                        breakers                           │
                                                           └──> (nothing survived)
                                                                      │
        record <── deliver <── compose <── rank <─────────────────────┘
      watermark    Gmail API    HTML +     learned
      seen-set     → SMTP       plain      multipliers
      audit log    → disk       text
```

## Setup (5 minutes)

```bash
make setup                      # venv + deps, creates .env
$EDITOR .env                    # DEEPSEEK_API_KEY, RECIPIENT_EMAIL
make demo                       # full pipeline, sends nothing, writes samples/
```

`make demo` runs end-to-end without any credentials — no key means the heuristic classifier
runs instead of DeepSeek and the digest says so. Gmail is only needed for `make send`.

For real delivery, create an OAuth client in Google Cloud Console of type **Desktop app** —
not Web application, whose exact-redirect-URI rule rejects the random localhost port the
consent flow binds — enable the **Gmail API** and **Google Calendar API**, add yourself under
*Test users*, then download the JSON to `credentials.json` in the project root. Scopes:
`gmail.send`, `gmail.readonly`, `calendar.readonly`. The client id and secret live inside
that JSON; they are not `.env` variables.

The first `make send` opens a browser once and caches `token.json`; every run after that is
non-interactive. If OAuth fails, the SMTP app-password settings in `.env` are used instead;
if both fail the digest is written to `data/outbox/` and the failure is logged loudly.

## Commands

| | |
|---|---|
| `make demo` | full pipeline, nothing sent, writes `samples/` |
| `make schedule` | run all four cron jobs (send · deadman · learn · breaking) |
| `make test` | 65 offline tests — no network, no API key |
| `make send` | generate and email today's briefing |
| `make learn` | read 👍/👎 replies from the inbox, update the weights |
| `make breaking` | materiality-5 interrupt sweep — max 2/day, silent within 90 min of the digest |
| `make deadman` | watchdog — if no digest went out today, send a degraded one |
| `make drill` | failure drill: three sources dead, digest must still ship |
| `python -m agent --replay 2026-08-20` | re-run a past day against current weights |

## Configuration

Everything editorial lives in YAML, not in code or in a prompt:

- **`config/watchlist.yaml`** — 31 banks, AMCs and regulators with aliases and tickers.
- **`config/sources.yaml`** — feeds with `tier` (1 regulator/wire · 2 national daily ·
  3 search), timeout and `enabled`. Tier feeds the ranking prior and decides which outlet's
  version of a story is shown.
- **`config/policy.yaml`** — the exclusion rules as named regexes, category weights, caps
  and thresholds. The brief's three exclusions are here, readable and testable, rather than
  buried in a prompt.
- **`prompts/*.md`** — classifier and summariser prompts, editable without touching Python.

## How it decides

Score is `materiality × source_score × entity_weight × category_weight × freshness ×
corroboration × penalties`. Every multiplier except materiality and freshness is *learned*,
and the full breakdown is kept on each story — so "why was this third?" has a real answer.

The exclusion that matters most is price movement. `"HDFC Bank shares fall 4% after CEO
resigns"` trips every price keyword and is the most important story of the day, so price
patterns only **flag**; the classifier decides whether the price move is the story or its
context. Market wraps and conference coverage are hard drops. See
`tests/test_exclusions.py`.

## Learning

Each story carries 👍/👎 `mailto:` links. The `learn` job reads the agent's own inbox through
the Gmail API it is already authenticated for — no web server, no click tracker — and updates
four things: publication scores (Beta-Bernoulli with a shrinkage prior, so one annoyed click
nudges rather than erases), entity weights (EWMA, decaying toward neutral after 14 days),
category weights, and **exemplars** — 👎'd headlines become negative few-shots in the next
day's classifier prompt. That last one changes the agent's judgment, not just its arithmetic.

The email footer states what moved overnight, so the loop is visible without opening the
database.

## Layout

```
config/          watchlist, sources, policy — all editorial knobs
prompts/         classifier + summariser prompts
src/agent/
  graph.py       LangGraph wiring; nodes are pure State -> State
  nodes/         ingest · prefilter · dedupe · classify · rank · compose · deliver · record · learn
  tools/         feeds.py · llm.py (DeepSeek + repair + cache) · gmail.py (send/feedback/calendar)
  store/db.py    SQLite: seen-set, watermark, weights, feedback, run log
  scheduler.py   when to act; reads the calendar at run time, not at schedule time
templates/       digest.html.j2 (CSS inlined at render — Gmail strips <style>)
tests/           65 offline tests
samples/         rendered digests
.github/workflows/daily.yml   the cron that survives the laptop being shut
```

`make schedule` is the calendar-aware path and needs a machine that is awake; the workflow
is the one that runs regardless. They coexist because `--send` is idempotent on `digest_id`
— whichever gets there first sends, the other is a no-op.

See `WRITEUP.md` for the decisions, the edge cases, and what I'd do with more time.
