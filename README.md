# Snapchat Spotlight Viral Tracker

The tracker stores public profile and Spotlight observations in SQLite. The dashboard shows within-creator view scores on a 0–10 scale. Only identity-matched observations participate in scoring. A single observed story scores 1. Current counts and peak counts are stored separately.

## Local use

Install `requirements.txt` in a Python 3.12 virtual environment. Set `SNAPCHAT_READER_TOKEN_FILE` and `SNAPCHAT_OPERATOR_TOKEN_FILE` to private files containing distinct tokens. For local use the application also accepts the matching `*_TOKEN` settings. Run `python app.py` and open the loopback dashboard on port 5000. Sign in with HTTP Basic using username `reader` or `operator`. Use HTTPS for access through a remote reverse proxy.

## Docker Compose

The supplied configuration publishes on 127.0.0.1:5007. Provision the data directory (`SNAPCHAT_DATA_DIR`, default `./data`) writable by UID/GID 10001 and use token files readable by that UID. The existing database name is `snapchat_tracker.db`. The service migrates existing tables at startup. Historical metrics that relied on positional matching are excluded from scores until a verified refresh.

`SNAPCHAT_WATCHLIST_DIR` defaults to `./watchlists` and contains `watchlist.txt`. The repository's top-level filename links to that canonical file for host-side callers. When migrating an existing deployment, put its current watchlist in the dedicated directory. Mount the directory read-only so the tracker sees atomic replacements by the virality worker. Both projects must point at the same host watchlist directory. Run `docker compose up -d --build` with the paths configured.

## API and scheduler

Readers can view the dashboard, stats, creators, watchlist and Spotlight summaries. Both collection read endpoints accept `limit` from 1 to 100 and a nonnegative `offset`. Operators can POST a username to `/api/scrape`, save a manual entry at `/api/manual`, or submit `/api/scrape-watchlist` and `/api/scrape-all`. Send `X-Dashboard-Request: 1` on authenticated API writes.

A batch accepts up to 50 targets and returns HTTP 202 with an ID and status URL. A shared lock serializes batches and individual collection requests. Poll the status URL for success, partial (207), failed (502) or interrupted (503). A second active collection returns 409. The batch collection budget is 300 seconds. `/health` checks process liveness and `/ready` checks the active database with a rolled-back write.

For scheduling, set `SNAPCHAT_NETRC` to an operator netrc file with mode 0600 and run `./scrape-watchlist.sh`. It polls the configured loopback service and exits 0 for success, 2 for partial completion, or nonzero for failure. Its optional argument accepts a loopback host and port or an HTTPS origin.

## Offline tests

Install `requirements-test.txt` and run `python -m pytest -q`. The suite uses temporary SQLite databases, Flask's in-process client and synthetic observations.
