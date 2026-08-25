# FinTech Intelligence Agent
PY := ./.venv/bin/python
export PYTHONPATH := src

.PHONY: help setup demo samples test send schedule learn learning-demo breaking deadman drill clean

help:
	@grep -E '^[a-z-]+:.*?## ' $(MAKEFILE_LIST) | awk -F':.*?## ' '{printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

setup:            ## create the venv and install dependencies
	python3.13 -m venv .venv
	$(PY) -m pip install -q -U pip
	$(PY) -m pip install -q -r requirements.txt
	@test -f .env || (cp .env.example .env && echo "created .env — add DEEPSEEK_API_KEY")

demo:             ## full pipeline, no email sent, writes samples/
	$(PY) -m agent --dry-run -v
	@echo "→ open samples/"

samples:          ## render the quiet-day and degraded states
	$(PY) scripts/make_samples.py

test:             ## offline test suite: no network, no API key
	$(PY) -m pytest tests/ -q

send:             ## generate and actually send today's 9am digest
	$(PY) -m agent --send

learning-demo:    ## prove the feedback loop reorders a digest (offline, throwaway DB)
	$(PY) scripts/learning_demo.py

schedule:         ## run the four cron jobs in the foreground (send/deadman/learn/breaking)
	$(PY) -m agent.scheduler

learn:            ## read feedback from the inbox and update the weights
	$(PY) -m agent --learn

breaking:         ## check for a materiality-5 story worth interrupting the day
	$(PY) -m agent --breaking

deadman:          ## watchdog: send a degraded digest if none went out today
	$(PY) -m agent --deadman

drill:            ## failure drill — three sources dead, digest must still ship
	$(PY) -m agent --dry-run --broken-sources 3

clean:            ## drop generated state (keeps learned weights)
	rm -f data/checkpoints.db samples/digest-*.html samples/digest-*.txt
