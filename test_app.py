#!/usr/bin/env python3
"""Tests for Snapchat Spotlight Tracker."""

import json
import os
import subprocess
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import app as tracker
import pytest


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(tracker, "WATCHLIST_PATH", tmp_path / "watchlist.txt")
    monkeypatch.setattr(tracker, "SCRAPE_DELAY_MIN", 0)
    monkeypatch.setattr(tracker, "SCRAPE_DELAY_MAX", 0)
    monkeypatch.delenv("SNAPCHAT_READER_TOKEN_FILE", raising=False)
    monkeypatch.delenv("SNAPCHAT_OPERATOR_TOKEN_FILE", raising=False)
    for role in ("READER", "OPERATOR"):
        monkeypatch.setenv("SNAPCHAT_" + role + "_TOKEN", "fixture-" + role.lower())

    def deny(*args, **kwargs):
        pytest.fail("Unexpected external collection")

    monkeypatch.setattr(tracker, "scrape_profile", deny)
    tracker.init_db()


@pytest.fixture
def client():
    tracker.app.config["TESTING"] = True
    with tracker.app.test_client() as c:
        c.environ_base.update(
            HTTP_AUTHORIZATION="Basic b3BlcmF0b3I6Zml4dHVyZS1vcGVyYXRvcg==", HTTP_X_DASHBOARD_REQUEST="1"
        )
        yield c


def wait_job(client, response):
    assert response.status_code == 202
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        reply = client.get(response.json["status_url"])
        if reply.json["state"] != "running":
            return reply
        time.sleep(0.01)
    pytest.fail("Job did not finish")


# --- Outlier scoring ---


class TestOutlierScoring:
    def test_single_item_gets_score_1(self, client):
        db = tracker.get_db()
        db.execute(
            "INSERT INTO spotlights (id, creator_username, view_count, share_count, metadata_complete) VALUES ('a', 'user1', 1000, 10, 1)"
        )
        db.commit()
        tracker.recalculate_outlier_scores(db, "user1")
        row = db.execute("SELECT outlier_score FROM spotlights WHERE id='a'").fetchone()
        assert row[0] == 1.0
        db.close()

    def test_outlier_gets_high_score(self, client):
        db = tracker.get_db()
        # Insert several normal + one outlier
        for i in range(5):
            db.execute(
                "INSERT INTO spotlights (id, creator_username, view_count, share_count, metadata_complete) VALUES (?, 'user1', ?, 0, 1)",
                (f"n{i}", 1000),
            )
        db.execute(
            "INSERT INTO spotlights (id, creator_username, view_count, share_count, metadata_complete) VALUES ('outlier', 'user1', 100000, 0, 1)"
        )
        db.commit()
        tracker.recalculate_outlier_scores(db, "user1")
        outlier = db.execute("SELECT outlier_score FROM spotlights WHERE id='outlier'").fetchone()
        normal = db.execute("SELECT outlier_score FROM spotlights WHERE id='n0'").fetchone()
        assert outlier[0] > normal[0]
        assert outlier[0] >= 7.0  # Should be high
        db.close()

    def test_scores_bounded_0_to_10(self, client):
        db = tracker.get_db()
        db.execute(
            "INSERT INTO spotlights (id, creator_username, view_count, share_count, metadata_complete) VALUES ('low', 'u', 0, 0, 1)"
        )
        db.execute(
            "INSERT INTO spotlights (id, creator_username, view_count, share_count, metadata_complete) VALUES ('high', 'u', 999999999, 0, 1)"
        )
        db.commit()
        tracker.recalculate_outlier_scores(db, "u")
        rows = db.execute("SELECT outlier_score FROM spotlights").fetchall()
        for r in rows:
            assert 0 <= r[0] <= 10
        db.close()


# --- API endpoints ---


class TestAPI:
    def test_health(self, client):
        r = client.get("/health")
        assert r.status_code == 200
        assert r.json["status"] == "ok"

    def test_dashboard(self, client):
        r = client.get("/")
        assert r.status_code == 200
        assert b"Snapchat Spotlight Tracker" in r.data

    def test_stats_empty(self, client):
        r = client.get("/api/stats")
        assert r.status_code == 200
        assert r.json["total_spotlights"] == 0

    def test_spotlights_empty(self, client):
        r = client.get("/api/spotlights")
        assert r.status_code == 200
        assert r.json == []

    def test_creators_empty(self, client):
        r = client.get("/api/creators")
        assert r.status_code == 200
        assert r.json == []

    def test_scrape_missing_username(self, client):
        r = client.post("/api/scrape", json={})
        assert r.status_code == 400

    @patch("app.scrape_profile")
    def test_scrape_success(self, mock_scrape, client):
        mock_scrape.return_value = {
            "userProfile": {
                "publicProfileInfo": {"username": "testuser", "title": "Test", "subscriberCount": "100"}
            },
            "spotlightHighlights": [
                {
                    "storyId": {"value": "story1"},
                    "snapList": [{"snapId": {"value": "snap1"}, "snapUrls": {"mediaUrl": "http://x"}}],
                    "thumbnailUrl": {"value": "http://thumb"},
                }
            ],
            "spotlightStoryMetadata": [
                {
                    "storyId": "story1",
                    "videoMetadata": {"viewCount": "5000", "shareCount": "50", "durationMs": "15000"},
                    "hashtags": ["funny"],
                }
            ],
        }
        r = client.post("/api/scrape", json={"username": "testuser"})
        assert r.status_code == 200
        assert r.json["count"] == 1

        # Verify data stored
        r2 = client.get("/api/creators")
        assert len(r2.json) == 1
        assert r2.json[0]["username"] == "testuser"

    @patch("app.scrape_profile")
    def test_scrape_error_logged(self, mock_scrape, client):
        mock_scrape.side_effect = Exception("network error")
        r = client.post("/api/scrape", json={"username": "baduser"})
        assert r.status_code == 500


# --- DB operations ---


class TestDB:
    def test_init_creates_tables(self, client):
        db = tracker.get_db()
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        names = {t[0] for t in tables}
        assert "creators" in names
        assert "spotlights" in names
        assert "scrape_log" in names
        assert "manual_entries" in names
        db.close()

    def test_creator_upsert(self, client):
        db = tracker.get_db()
        db.execute(
            "INSERT INTO creators (username, display_name, last_scraped_at) VALUES ('u1', 'First', datetime('now'))"
        )
        db.execute(
            "INSERT INTO creators (username, display_name, last_scraped_at) VALUES ('u1', 'Updated', datetime('now')) ON CONFLICT(username) DO UPDATE SET display_name=excluded.display_name"
        )
        db.commit()
        row = db.execute("SELECT display_name FROM creators WHERE username='u1'").fetchone()
        assert row[0] == "Updated"
        db.close()


# --- Manual entries ---


class TestManualEntry:
    def test_create_manual_entry(self, client):
        r = client.post(
            "/api/manual",
            json={
                "url": "https://snapchat.com/spotlight/xxx",
                "creator_username": "someone",
                "estimated_views": 50000,
                "description": "Funny cat video",
            },
        )
        assert r.status_code == 200
        assert "saved" in r.json["message"].lower()

        db = tracker.get_db()
        row = db.execute("SELECT * FROM manual_entries").fetchone()
        assert row is not None
        assert row["estimated_views"] == 50000
        db.close()


# --- Watchlist ---


class TestWatchlist:
    def test_load_watchlist(self, tmp_path):
        wl = tmp_path / "watchlist.txt"
        wl.write_text("# comment\nmrbeast\n\ncharlidamelio\n")
        tracker.WATCHLIST_PATH = wl
        names = tracker.load_watchlist()
        assert names == ["mrbeast", "charlidamelio"]

    def test_watchlist_api(self, client, tmp_path):
        wl = tmp_path / "watchlist.txt"
        wl.write_text("user1\nuser2\n")
        tracker.WATCHLIST_PATH = wl
        r = client.get("/api/watchlist")
        assert r.status_code == 200
        assert r.json["usernames"] == ["user1", "user2"]

    @patch("app.scrape_profile")
    def test_scrape_watchlist(self, mock_scrape, client, tmp_path):
        wl = tmp_path / "watchlist.txt"
        wl.write_text("testuser\n")
        tracker.WATCHLIST_PATH = wl
        mock_scrape.return_value = {
            "userProfile": {
                "publicProfileInfo": {"username": "testuser", "title": "T", "subscriberCount": "10"}
            },
            "spotlightHighlights": [],
            "spotlightStoryMetadata": [],
        }
        r = wait_job(client, client.post("/api/scrape-watchlist"))
        assert r.status_code == 200
        assert r.json["summary"]["scraped"] == 1


def observation(views="20", other="4"):
    return {
        "userProfile": {
            "publicProfileInfo": {"username": "a", "title": "Name & Friends", "subscriberCount": "5"}
        },
        "spotlightHighlights": [{"storyId": "one"}, {"storyId": "two"}],
        "spotlightStoryMetadata": [
            {"storyId": "two", "videoMetadata": {"viewCount": other}},
            {"storyId": "one", "videoMetadata": {"viewCount": views, "embeddedTextCaption": "first"}},
        ],
    }


def test_identity_join_updates_current_peak_and_missing_fields(client):
    tracker.extract_and_store("a", observation())
    second = observation("11")
    del second["userProfile"]["publicProfileInfo"]["subscriberCount"]
    second["spotlightStoryMetadata"][1]["videoMetadata"]["embeddedTextCaption"] = "revised"
    del second["spotlightStoryMetadata"][0]["storyId"]
    tracker.extract_and_store("a", second)
    with closing(tracker.get_db()) as db:
        verified = db.execute(
            "SELECT view_count,peak_views,outlier_score FROM spotlights WHERE caption='revised'"
        ).fetchone()
        assert tuple(verified) == (11, 20, 1)
        assert (
            db.execute(
                "SELECT count(*) FROM spotlights WHERE metadata_complete=0 AND outlier_score IS NULL"
            ).fetchone()[0]
            == 1
        )
        assert db.execute("SELECT subscriber_count FROM creators").fetchone()[0] == 5
    spot = client.get("/api/spotlights").json[0]
    assert "media_url" not in spot and "snap_id" not in spot


def test_bad_observation_preserves_previous_success(client, monkeypatch):
    tracker.extract_and_store("a", observation())
    drifted = observation()
    drifted["userProfile"]["publicProfileInfo"] = {"username": "somebody_else"}
    monkeypatch.setattr(tracker, "scrape_profile", lambda *_: drifted)
    assert client.post("/api/scrape", json={"username": "a"}).status_code == 502
    with closing(tracker.get_db()) as db:
        assert db.execute("SELECT display_name FROM creators").fetchone()[0] == "Name & Friends"
        assert [r[0] for r in db.execute("SELECT status FROM scrape_log ORDER BY id")] == ["success", "error"]


def test_rollback_after_sql_failure_and_error_log(client, monkeypatch):
    monkeypatch.setattr(tracker, "scrape_profile", lambda *_: observation())
    with closing(tracker.get_db()) as db, db:
        db.execute(
            "CREATE TRIGGER fail_score BEFORE UPDATE OF outlier_score ON spotlights BEGIN SELECT RAISE(ABORT,'fixture failure'); END"
        )
    reply = client.post("/api/scrape", json={"username": "a"})
    assert reply.status_code == 500 and "fixture" not in reply.text
    with closing(tracker.get_db()) as db:
        assert db.execute("SELECT count(*) FROM creators").fetchone()[0] == 0
        assert db.execute("SELECT status FROM scrape_log").fetchone()[0] == "error"


def test_readiness_and_authorization(monkeypatch):
    client = tracker.app.test_client()
    assert client.get("/ready").status_code == 200 and client.get("/api/stats").status_code == 401
    reader = ("reader", "fixture-reader")
    reply = client.get("/", auth=reader)
    assert reply.status_code == 200 and b"scrapeForm" not in reply.data
    assert "frame-ancestors 'none'" in reply.headers["Content-Security-Policy"]
    assert client.post("/api/manual", json={}, auth=reader).status_code == 403
    assert client.post("/api/manual", json={}, auth=("operator", "fixture-operator")).status_code == 403
    assert client.get("/api/creators?limit=0", auth=reader).status_code == 400
    assert client.get("/api/spotlights?limit=101", auth=reader).status_code == 400
    source = client.get("/static/dashboard.js", auth=reader).text
    assert "textContent" in source and "innerHTML" not in source
    tracker.DB_PATH.unlink()
    assert client.get("/ready").status_code == 503 and not tracker.DB_PATH.exists()
    assert client.get("/health").status_code == 200


def test_batch_statuses_and_shared_lock(client, monkeypatch):
    tracker.WATCHLIST_PATH.write_text("a\nb\n")
    with tracker.acquire_slot():
        assert client.post("/api/scrape-watchlist").status_code == 409
        assert client.post("/api/scrape", json={"username": "a"}).status_code == 409
    monkeypatch.setattr(tracker, "scrape_profile", lambda *_: observation())
    assert wait_job(client, client.post("/api/scrape-watchlist")).status_code == 207
    tracker.WATCHLIST_PATH.write_text("b\n")
    failed = wait_job(client, client.post("/api/scrape-watchlist"))
    assert failed.status_code == 502 and failed.json["summary"]["errors"] == 1
    with closing(tracker.get_db()) as db, db:
        db.execute("INSERT INTO jobs(id,state) VALUES ('old','running')")
    assert client.get("/api/jobs/old").status_code == 503
    tracker.WATCHLIST_PATH.write_text("".join(f"account{i}\n" for i in range(51)))
    assert client.post("/api/scrape-watchlist").status_code == 400


def test_migrates_legacy_scores():
    with closing(tracker.get_db()) as db, db:
        for name in ("metadata_complete", "peak_views", "peak_shares"):
            db.execute("ALTER TABLE spotlights DROP COLUMN " + name)
        db.execute("INSERT INTO spotlights(id,view_count,share_count,outlier_score) VALUES ('legacy',15,2,5)")
    tracker.init_db()
    tracker.init_db()
    with closing(tracker.get_db()) as db:
        assert tuple(
            db.execute(
                "SELECT peak_views,peak_shares,metadata_complete,outlier_score FROM spotlights"
            ).fetchone()
        ) == (15, 2, 0, None)


@pytest.mark.parametrize(
    "outcome,expected", [("success", 0), ("partial", 2), ("failed", 1), ("transport", 22)]
)
def test_scheduler_uses_job_outcome(tmp_path, outcome, expected):
    curl = tmp_path / "curl"
    curl.write_text("""#!/bin/sh
case "$*" in
    *scrape-watchlist*) echo '{"id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}' ;;
    *jobs*) if [ "$FIXTURE_STATE" = transport ]; then exit 22; fi; echo "{\\"state\\":\\"$FIXTURE_STATE\\"}";;
esac
""")
    curl.chmod(0o700)
    env = {
        "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "FIXTURE_STATE": outcome,
        "SNAPCHAT_NETRC": str(tmp_path / "unused"),
    }
    result = subprocess.run(
        ["bash", str(Path(__file__).with_name("scrape-watchlist.sh"))], env=env, capture_output=True
    )
    if outcome == "transport":
        assert result.returncode != 0
    else:
        assert result.returncode == expected, result.stderr


def test_profile_transport_budget_and_content_type(monkeypatch):
    class Reply:
        headers = {"Content-Type": "text/html; charset=utf-8"}
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def raise_for_status(self):
            pass

        def iter_content(self, _):
            yield b'<script id="__NEXT_DATA__" type="application/json">{"props":{}}</script>'

    reply = Reply()

    def respond(*args, **kwargs):
        assert kwargs["stream"] and not kwargs["allow_redirects"]
        return reply

    monkeypatch.setattr(tracker.requests, "get", respond)
    assert json.loads(tracker._profile_json("fixture", time.monotonic() + 2)) == {"props": {}}
    reply.headers = {"Content-Type": "text/plain"}
    with pytest.raises(ValueError):
        tracker._profile_json("fixture", time.monotonic() + 2)
    reply.headers = {"Content-Type": "text/html"}
    monkeypatch.setattr(tracker, "MAX_PAGE_BYTES", 5)
    with pytest.raises(ValueError):
        tracker._profile_json("fixture", time.monotonic() + 2)
    with pytest.raises(TimeoutError):
        tracker._profile_json("fixture", time.monotonic() - 1)


def test_collection_pagination(client):
    with closing(tracker.get_db()) as db, db:
        db.executemany("INSERT INTO creators(username) VALUES (?)", [("a",), ("b",)])
    assert client.get("/api/creators?limit=1&offset=1").json[0]["username"] == "b"
    assert client.get("/api/spotlights?offset=-1").status_code == 400
