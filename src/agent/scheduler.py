"""The clock. Everything that decides *when* the agent acts lives here.

Four jobs, and the split matters:

  send      09:00 IST, or earlier if the calendar says the reader is in a meeting by then
  deadman   10:00 IST -- did the 09:00 send actually happen?
  learn     05:40 IST -- fold yesterday's feedback in before today's digest is built
  breaking  hourly during the working day -- materiality-5 only

The send job is the only one that reads the calendar, and it reads it *at run time* rather
than at schedule time: a meeting added at 07:00 must still move the 09:00 briefing.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .config import load_policy

log = logging.getLogger("agent.scheduler")

# How far ahead of a meeting the briefing should land. Long enough to actually read six
# stories; short enough that it is still this morning's news.
LEAD_MINUTES = 45
# A briefing at 05:00 is not a favour to anyone -- past this, accept being late.
EARLIEST_HOUR = 6


def plan_send_time(now: datetime | None = None) -> tuple[datetime, str]:
    """(when to send today, why). Never raises -- a calendar failure means 09:00 as usual."""
    cfg = load_policy()["digest"]
    tz = ZoneInfo(cfg["timezone"])
    now = now or datetime.now(tz)
    scheduled = now.replace(hour=cfg["send_hour"], minute=cfg["send_minute"],
                            second=0, microsecond=0)

    try:
        from .tools.gmail import first_meeting_before
        meeting = first_meeting_before(cfg["send_hour"], cfg["send_minute"])
    except Exception as exc:                                   # noqa: BLE001
        log.info("calendar lookup failed, using %s (non-fatal): %s", scheduled.time(), exc)
        return scheduled, "calendar unavailable"

    if not meeting:
        return scheduled, "no conflicting meeting"

    starts_at = meeting["start"]
    if starts_at.tzinfo is None:
        starts_at = starts_at.replace(tzinfo=tz)
    proposed = starts_at.astimezone(tz) - timedelta(minutes=LEAD_MINUTES)

    if proposed <= now:
        # We are already inside the lead window -- send now rather than skipping the
        # adjustment entirely, which would deliver *during* the meeting.
        return now, f"'{meeting['summary']}' starts at {starts_at:%H:%M}; sending now"
    if proposed.hour < EARLIEST_HOUR:
        return scheduled, f"'{meeting['summary']}' is too early to pull the briefing forward"
    return proposed, f"{LEAD_MINUTES} min before '{meeting['summary']}' at {starts_at:%H:%M}"


def _send_job() -> None:
    """Wait out the calendar-derived offset, then send. Scheduled at the earliest hour the
    briefing could plausibly go, so pulling it *forward* is always possible."""
    from apscheduler.schedulers.background import BlockingScheduler  # noqa: F401
    from .cli import main

    when, why = plan_send_time()
    log.info("send planned for %s — %s", when.strftime("%H:%M"), why)
    delay = (when - datetime.now(when.tzinfo)).total_seconds()
    if delay > 0:
        import time
        time.sleep(delay)
    main(["--send"])


def build() -> "BlockingScheduler":                            # noqa: F821
    from apscheduler.schedulers.blocking import BlockingScheduler
    from apscheduler.triggers.cron import CronTrigger

    from .cli import main

    cfg = load_policy()["digest"]
    tz = ZoneInfo(cfg["timezone"])
    sched = BlockingScheduler(timezone=tz)

    # Wake at the earliest hour a calendar conflict could pull the briefing back to, then
    # let _send_job decide how long to wait. Scheduling at 09:00 would make it structurally
    # impossible to ever send earlier.
    sched.add_job(_send_job, CronTrigger(hour=EARLIEST_HOUR, minute=0),
                  id="send", misfire_grace_time=3600)
    sched.add_job(lambda: main(["--deadman"]), CronTrigger(hour=10, minute=0),
                  id="deadman", misfire_grace_time=1800)
    sched.add_job(lambda: main(["--learn"]), CronTrigger(hour=5, minute=40),
                  id="learn", misfire_grace_time=3600)
    sched.add_job(lambda: main(["--breaking"]), CronTrigger(hour="7-21", minute=20),
                  id="breaking", misfire_grace_time=600)
    return sched


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        datefmt="%H:%M:%S")
    sched = build()
    for job in sched.get_jobs():
        log.info("scheduled %-9s %s", job.id, job.trigger)
    try:
        sched.start()
    except (KeyboardInterrupt, SystemExit):
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
