PY ?= python

.PHONY: install up demo test backfill samples doctor docker fixtures

install:
	$(PY) -m pip install -r requirements.txt

up:            ## the one command: watcher + pipeline + UI + WebSocket
	$(PY) -m concall up

demo:          ## UI/WebSocket demo from committed samples, no network or key needed
	$(PY) -m concall demo

test:
	$(PY) -m pytest

backfill:      ## last two concalls for every watch-list company, processed now
	$(PY) -m concall backfill --latest 2 --days 200

samples: backfill
	$(PY) -m concall export-samples

doctor:
	$(PY) -m concall doctor

docker:
	docker compose up --build

fixtures:
	$(PY) scripts/make_fixtures.py
