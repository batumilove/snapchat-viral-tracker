#!/usr/bin/env python3
"""Snapchat Spotlight Viral Content Tracker.

Scrapes public Snapchat profiles via web (__NEXT_DATA__ JSON),
extracts Spotlight content with engagement metrics,
stores in SQLite, and calculates outlier scores.
"""

import fcntl
import hashlib
import json
import math
import os
import random
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import requests
from flask import Flask, abort, g, jsonify, render_template, request, url_for

from access import configure_access

DB_PATH = Path(os.getenv("SNAPCHAT_DB", "data/snapchat_tracker.db"))
WATCHLIST_PATH = Path(os.getenv("SNAPCHAT_WATCHLIST", "watchlist.txt"))
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

# Rate limit config from env
SCRAPE_DELAY_MIN = int(os.environ.get("SCRAPE_DELAY_MIN", 3))
SCRAPE_DELAY_MAX = int(os.environ.get("SCRAPE_DELAY_MAX", 8))
BACKOFF_BASE = 2
MAX_RETRIES = 3

USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")

app = Flask(__name__)
configure_access(
    app,
    {"dashboard", "static", "api_stats", "api_creators", "api_spotlights", "api_watchlist"},
    {"health", "ready"},
)
MAX_BATCH = 50
BATCH_SECONDS = 300
MAX_PAGE_BYTES = 4 * 1024 * 1024


def get_db(*, create=False):
    mode = "rwc" if create else "rw"
    db = sqlite3.connect(DB_PATH.resolve().as_uri() + "?mode=" + mode, uri=True)
    db.row_factory = sqlite3.Row
    return db


def init_db():
    with closing(get_db(create=True)) as db, db:
        _initialize(db)


def _initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS creators (
            username TEXT PRIMARY KEY,
            display_name TEXT,
            subscriber_count INTEGER DEFAULT 0,
            profile_picture_url TEXT,
            last_scraped_at TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS spotlights (
            id TEXT PRIMARY KEY,
            creator_username TEXT,
            snap_id TEXT,
            media_url TEXT,
            thumbnail_url TEXT,
            view_count INTEGER DEFAULT 0,
            share_count INTEGER DEFAULT 0,
            duration_ms INTEGER DEFAULT 0,
            width INTEGER,
            height INTEGER,
            caption TEXT,
            hashtags TEXT,
            upload_date_ms TEXT,
            uploaded_at TEXT,
            first_seen_at TEXT DEFAULT (datetime('now')),
            last_updated_at TEXT DEFAULT (datetime('now')),
            outlier_score REAL DEFAULT 0,
            FOREIGN KEY (creator_username) REFERENCES creators(username)
        );
        CREATE TABLE IF NOT EXISTS scrape_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT,
            status TEXT,
            spotlights_found INTEGER DEFAULT 0,
            error_message TEXT,
            scraped_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS manual_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT,
            creator_username TEXT,
            description TEXT,
            estimated_views INTEGER,
            estimated_shares INTEGER,
            category TEXT,
            notes TEXT,
            outlier_score REAL DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_spotlights_views ON spotlights(view_count DESC);
        CREATE INDEX IF NOT EXISTS idx_spotlights_score ON spotlights(outlier_score DESC);
        CREATE INDEX IF NOT EXISTS idx_spotlights_creator ON spotlights(creator_username);
    """)
    db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, state TEXT NOT NULL, result TEXT)")
    db.execute("BEGIN IMMEDIATE")
    job_columns = {r["name"] for r in db.execute("PRAGMA table_info(jobs)")}
    for field in ("scope", "finished_at"):
        if field not in job_columns:
            db.execute(f"ALTER TABLE jobs ADD COLUMN {field} TEXT")
    columns = {r["name"] for r in db.execute("PRAGMA table_info(spotlights)")}
    for name, source in (("peak_views", "view_count"), ("peak_shares", "share_count")):
        if name not in columns:
            db.execute(f"ALTER TABLE spotlights ADD COLUMN {name} INTEGER")
            db.execute(f"UPDATE spotlights SET {name} = {source}")
    if "metadata_complete" not in columns:
        # Historic rows used positional metadata. Treat them as unverified until refreshed.
        db.execute("ALTER TABLE spotlights ADD COLUMN metadata_complete INTEGER DEFAULT 0")
        db.execute("UPDATE spotlights SET outlier_score=NULL")


def load_watchlist() -> list[str]:
    if not WATCHLIST_PATH.exists():
        return []
    with WATCHLIST_PATH.open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("Watchlist exceeds 64 KiB")
    names = {}
    for line in raw.decode().splitlines():
        name = line.strip().removeprefix("@")
        if name and not name.startswith("#"):
            if not USERNAME_RE.fullmatch(name):
                raise ValueError("Invalid watchlist username")
            names.setdefault(name.lower(), name)
    if len(names) > MAX_BATCH:
        raise ValueError("Watchlist exceeds batch limit")
    return list(names.values())


def scrape_profile(username: str, deadline: float) -> dict:
    # A socket read timeout does not bound slow or interrupted transfers. The
    # child only retrieves a page and has no open SQLite transaction or job lock.
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Collection deadline reached")
    try:
        reply = subprocess.run(
            [sys.executable, __file__, "--read-profile", username],
            capture_output=True,
            timeout=remaining,
            check=True,
        )
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        raise ValueError("Profile unavailable") from exc
    return json.loads(reply.stdout)["props"]["pageProps"]


def _profile_json(username: str, deadline: float) -> bytes:
    if not USERNAME_RE.fullmatch(username):
        raise ValueError("Invalid username")
    url = f"https://www.snapchat.com/@{username}"
    for attempt in range(MAX_RETRIES):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Collection deadline reached")
        try:
            with requests.get(
                url,
                headers={"User-Agent": USER_AGENT},
                timeout=min(10, remaining),
                allow_redirects=False,
                stream=True,
            ) as resp:
                resp.raise_for_status()
                if (
                    resp.status_code != 200
                    or resp.headers.get("Content-Type", "").split(";")[0].lower() != "text/html"
                ):
                    raise ValueError("Unexpected profile response")
                page = bytearray()
                for chunk in resp.iter_content(32768):
                    if time.monotonic() >= deadline or len(page) + len(chunk) > MAX_PAGE_BYTES:
                        raise ValueError("Profile exceeded collection budget")
                    page.extend(chunk)
            break
        except (requests.ConnectionError, requests.Timeout):
            if attempt == MAX_RETRIES - 1:
                raise
            time.sleep(min(BACKOFF_BASE ** (attempt + 1), max(0, deadline - time.monotonic())))
    match = re.search(rb'__NEXT_DATA__[^>]*type="application/json"[^>]*>(.*?)</script>', page, re.S)
    if not match:
        raise ValueError("Missing profile data")
    return match.group(1)


def number(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not re.fullmatch(r"[0-9]{1,18}", str(value)):
        raise ValueError("Invalid numeric field")
    return int(value)


def string(value, limit=4096):
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError("Invalid text field")
    return value


def identifier(value):
    return string(value.get("value") if isinstance(value, dict) else value, 256)


def extract_and_store(username: str, props: dict) -> int:
    profile = props["userProfile"]["publicProfileInfo"]
    identity = profile.get("username") or props["userProfile"].get("username")
    if not isinstance(identity, str) or username.casefold() != identity.casefold():
        raise ValueError("Profile identity unavailable or mismatched")
    title = string(profile.get("title"), 512)
    subs = number(profile.get("subscriberCount"))
    picture = string(profile.get("profilePictureUrl"))
    if not any((title, subs is not None, picture)):
        raise ValueError("Missing public profile fields")
    highlights, metadata = props["spotlightHighlights"], props["spotlightStoryMetadata"]
    if not all(isinstance(items, list) and len(items) <= 500 for items in (highlights, metadata)):
        raise ValueError("Invalid spotlight collections")
    by_story = {}
    for item in metadata:
        story = identifier(item.get("storyId"))
        if story:
            by_story[story] = item if story not in by_story else None

    rows = []
    seen = set()
    for highlight in highlights:
        story = identifier(highlight.get("storyId"))
        if not story or story in seen:
            raise ValueError("Missing or duplicate story identity")
        seen.add(story)
        snaps = highlight.get("snapList") or []
        snap = snaps[0] if snaps else {}
        meta = by_story.get(story) or {}
        video = meta.get("videoMetadata", {})
        views = number(video.get("viewCount"))
        shares = number(video.get("shareCount"))
        tags = meta.get("hashtags")
        if tags is not None and (
            not isinstance(tags, list)
            or len(tags) > 100
            or not all(isinstance(t, str) and len(t) <= 128 for t in tags)
        ):
            raise ValueError("Invalid hashtags")
        stamp = number(video.get("uploadDateMs"))
        uploaded = datetime.fromtimestamp(stamp / 1000, tz=timezone.utc).isoformat() if stamp else None
        key = hashlib.md5(f"{username}:{story}".encode()).hexdigest()
        rows.append(
            (
                key,
                username,
                identifier(snap.get("snapId")),
                string(snap.get("snapUrls", {}).get("mediaUrl")),
                string(highlight.get("thumbnailUrl", {}).get("value")),
                views,
                shares,
                number(video.get("durationMs")),
                number(video.get("width")),
                number(video.get("height")),
                string(video.get("embeddedTextCaption")),
                json.dumps(tags) if tags is not None else None,
                stamp,
                uploaded,
                views,
                shares,
                int(views is not None),
            )
        )
    with closing(get_db()) as db, db:
        db.execute(
            """INSERT INTO creators(username,display_name,subscriber_count,profile_picture_url,last_scraped_at)
            VALUES (?,?,?,?,datetime('now')) ON CONFLICT(username) DO UPDATE SET
            display_name=coalesce(excluded.display_name, creators.display_name),
            subscriber_count=coalesce(excluded.subscriber_count, creators.subscriber_count),
            profile_picture_url=coalesce(excluded.profile_picture_url, creators.profile_picture_url),
            last_scraped_at=excluded.last_scraped_at""",
            (username, title, subs, picture),
        )
        fields = (
            "snap_id",
            "media_url",
            "thumbnail_url",
            "view_count",
            "share_count",
            "duration_ms",
            "width",
            "height",
            "caption",
            "hashtags",
            "upload_date_ms",
            "uploaded_at",
        )
        updates = ", ".join(f"{f}=coalesce(excluded.{f}, spotlights.{f})" for f in fields)
        db.executemany(
            f"""INSERT INTO spotlights(id,creator_username,{",".join(fields)},peak_views,peak_shares,metadata_complete)
            VALUES ({",".join("?" for _ in range(17))}) ON CONFLICT(id) DO UPDATE SET {updates},
            peak_views=coalesce(max(excluded.peak_views,spotlights.peak_views),excluded.peak_views,spotlights.peak_views),
            peak_shares=coalesce(max(excluded.peak_shares,spotlights.peak_shares),excluded.peak_shares,spotlights.peak_shares),
            metadata_complete=excluded.metadata_complete,last_updated_at=datetime('now')""",
            rows,
        )
        recalculate_outlier_scores(db, username)
        db.execute(
            "INSERT INTO scrape_log(username,status,spotlights_found) VALUES (?,'success',?)",
            (username, len(rows)),
        )
    return len(rows)


def recalculate_outlier_scores(db, username: Optional[str] = None):
    users = (
        [username]
        if username
        else [r[0] for r in db.execute("SELECT DISTINCT creator_username FROM spotlights")]
    )
    for user in users:
        db.execute(
            "UPDATE spotlights SET outlier_score=NULL WHERE creator_username=? AND metadata_complete=0",
            (user,),
        )
        rows = db.execute(
            "SELECT id,view_count FROM spotlights WHERE creator_username=? AND metadata_complete=1", (user,)
        ).fetchall()
        if not rows:
            continue
        mean = sum(r["view_count"] for r in rows) / len(rows)
        deviation = math.sqrt(sum((r["view_count"] - mean) ** 2 for r in rows) / len(rows)) or 1
        db.executemany(
            "UPDATE spotlights SET outlier_score=? WHERE id=?",
            (
                (
                    1.0
                    if len(rows) == 1
                    else round(min(10, max(0, 5 + 2 * (r["view_count"] - mean) / deviation)), 2),
                    r["id"],
                )
                for r in rows
            ),
        )


def collect(username, deadline):
    try:
        props = scrape_profile(username, deadline)
        return extract_and_store(username, props), None, 200
    except (
        requests.RequestException,
        TimeoutError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        IndexError,
        OverflowError,
        OSError,
    ):
        message, code = "Profile unavailable or invalid", 502
        app.logger.warning("Collection failed for %s", username, exc_info=True)
    except Exception:
        message, code = "Internal collection error", 500
        app.logger.exception("Collection failed for %s", username)
    try:
        with closing(get_db()) as db, db:
            db.execute(
                "INSERT INTO scrape_log(username,status,error_message) VALUES (?,'error',?)",
                (username, message),
            )
    except sqlite3.Error:
        app.logger.exception("Could not record collection error")
    return 0, message, code


def acquire_slot():
    lock = DB_PATH.with_suffix(".collection.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return None
    return lock


@app.get("/")
def dashboard():
    return render_template("dashboard.html", operator=g.role == "operator")


@app.post("/api/scrape")
def api_scrape():
    data = request.get_json()
    name = data.get("username") if isinstance(data, dict) else None
    if not isinstance(name, str) or not USERNAME_RE.fullmatch(name.strip().removeprefix("@")):
        return jsonify(error="Invalid username"), 400
    name = name.strip().removeprefix("@")
    lock = acquire_slot()
    if lock is None:
        return jsonify(error="Collection already active"), 409
    with lock:
        count, error, code = collect(name, time.monotonic() + 45)
    return (
        (jsonify(error=error), code)
        if error
        else jsonify(message=f"Scraped {count} spotlights from @{name}", count=count)
    )


def run_batch(job_id, names, lock):
    with lock:
        results = {}
        deadline = time.monotonic() + BATCH_SECONDS
        try:
            for i, name in enumerate(names):
                if time.monotonic() >= deadline:
                    results[name] = {"status": "deadline"}
                    continue
                count, error, _ = collect(name, min(deadline, time.monotonic() + 45))
                results[name] = {"status": "error"} if error else {"status": "ok", "count": count}
                if i + 1 < len(names):
                    time.sleep(
                        max(
                            0,
                            min(
                                random.uniform(SCRAPE_DELAY_MIN, SCRAPE_DELAY_MAX),
                                deadline - time.monotonic(),
                            ),
                        )
                    )
        finally:
            ok = sum(row["status"] == "ok" for row in results.values())
            state = "success" if ok == len(names) else "partial" if ok else "failed"
            result = {
                "results": results,
                "summary": {
                    "scraped": ok,
                    "errors": len(names) - ok,
                    "total_spotlights": sum(row.get("count", 0) for row in results.values()),
                },
            }
            with closing(get_db()) as db, db:
                db.execute(
                    "UPDATE jobs SET state=?,result=?,finished_at=datetime('now') WHERE id=?",
                    (state, json.dumps(result), job_id),
                )


@app.post("/api/scrape-watchlist")
@app.post("/api/scrape-all")
def start_batch():
    lock = acquire_slot()
    if lock is None:
        return jsonify(error="Collection already active"), 409
    try:
        with closing(get_db()) as db, db:
            if request.path.endswith("-all"):
                names = [
                    r[0]
                    for r in db.execute(
                        "SELECT username FROM creators ORDER BY username LIMIT ?", (MAX_BATCH + 1,)
                    )
                ]
            else:
                names = load_watchlist()
            if not names:
                return jsonify(error="No collection targets"), 404
            if len(names) > MAX_BATCH or not all(USERNAME_RE.fullmatch(n) for n in names):
                return jsonify(error="Invalid batch targets or size"), 400
            job_id = uuid.uuid4().hex
            db.execute(
                "UPDATE jobs SET state='interrupted',finished_at=datetime('now') WHERE state='running'"
            )
            db.execute("DELETE FROM jobs WHERE id NOT IN (SELECT id FROM jobs ORDER BY rowid DESC LIMIT 99)")
            db.execute(
                "INSERT INTO jobs(id,state,scope) VALUES (?,'running',?)",
                (job_id, request.path.rsplit("-", 1)[-1]),
            )
        threading.Thread(target=run_batch, args=(job_id, names, lock), daemon=True).start()
        lock = None
        return jsonify(id=job_id, state="running", status_url=url_for("job_status", job_id=job_id)), 202
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    finally:
        if lock is not None:
            lock.close()


@app.get("/api/jobs/<job_id>")
def job_status(job_id):
    with closing(get_db()) as db, db:
        lock = acquire_slot()
        if lock is not None:
            with lock:
                db.execute(
                    "UPDATE jobs SET state='interrupted',finished_at=datetime('now') WHERE state='running'"
                )
                db.commit()
        row = db.execute("SELECT state,result FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        abort(404)
    state = row["state"]
    return jsonify(id=job_id, state=state, status_url=request.path, **json.loads(row["result"] or "{}")), {
        "failed": 502,
        "interrupted": 503,
        "partial": 207,
    }.get(state, 200)


@app.get("/api/watchlist")
def api_watchlist():
    try:
        return jsonify(usernames=load_watchlist())
    except ValueError:
        return jsonify(error="Invalid watchlist"), 400


def pagination():
    raw = request.args.get("limit", "50")
    if not re.fullmatch("[0-9]{1,3}", raw) or not 1 <= int(raw) <= 100:
        abort(400)
    offset = request.args.get("offset", "0")
    if not re.fullmatch("[0-9]{1,9}", offset):
        abort(400)
    return int(raw), int(offset)


@app.get("/api/spotlights")
def api_spotlights():
    sql = """SELECT creator_username,thumbnail_url,
             CASE WHEN metadata_complete THEN view_count END AS view_count,
             CASE WHEN metadata_complete THEN share_count END AS share_count,
             CASE WHEN metadata_complete THEN duration_ms END AS duration_ms,
             CASE WHEN metadata_complete THEN uploaded_at END AS uploaded_at,
             CASE WHEN metadata_complete THEN outlier_score END AS outlier_score FROM spotlights"""
    params = []
    if creator := request.args.get("creator"):
        sql += " WHERE creator_username=?"
        params.append(creator)
    with closing(get_db()) as db:
        rows = db.execute(sql + " ORDER BY outlier_score DESC,id LIMIT ? OFFSET ?", (*params, *pagination()))
        return jsonify([dict(r) for r in rows])


@app.get("/api/creators")
def api_creators():
    with closing(get_db()) as db:
        rows = db.execute(
            """SELECT username,display_name,subscriber_count,last_scraped_at FROM creators
                          ORDER BY subscriber_count DESC,username LIMIT ? OFFSET ?""",
            pagination(),
        )
        return jsonify([dict(r) for r in rows])


@app.get("/api/stats")
def api_stats():
    with closing(get_db()) as db:
        stats = db.execute("""SELECT COUNT(*) AS total_spotlights,COALESCE(SUM(CASE WHEN metadata_complete THEN view_count END),0) AS total_views,
               AVG(CASE WHEN metadata_complete THEN outlier_score END) AS avg_outlier_score,
               (SELECT COUNT(*) FROM creators) AS total_creators,
               (SELECT MAX(scraped_at) FROM scrape_log WHERE status='success') AS last_scrape_at FROM spotlights""").fetchone()
        return jsonify(dict(stats))


@app.post("/api/manual")
def api_manual():
    data = request.get_json()
    try:
        args = tuple(string(data.get(f)) for f in ("url", "creator_username", "description", "notes"))
        counts = tuple(number(data.get(f, 0)) for f in ("estimated_views", "estimated_shares"))
    except (AttributeError, ValueError):
        return jsonify(error="Invalid manual entry"), 400
    with closing(get_db()) as db, db:
        db.execute(
            """INSERT INTO manual_entries(url,creator_username,description,notes,estimated_views,estimated_shares)
                   VALUES (?,?,?,?,?,?)""",
            args + counts,
        )
    return jsonify(message="Manual entry saved")


@app.get("/health")
def health():
    return jsonify(status="ok")


@app.get("/ready")
def ready():
    try:
        with closing(sqlite3.connect(DB_PATH.resolve().as_uri() + "?mode=rw", uri=True, timeout=1)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("SELECT peak_views,metadata_complete FROM spotlights LIMIT 0")
            db.execute("INSERT INTO scrape_log(status) VALUES ('readiness')")
            db.rollback()
        return jsonify(status="ready")
    except sqlite3.Error:
        return jsonify(status="unavailable"), 503


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--read-profile":
        sys.stdout.buffer.write(_profile_json(sys.argv[2], time.monotonic() + 45))
        sys.exit(0)
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    init_db()
    app.run(host=os.getenv("LISTEN_HOST", "127.0.0.1"), port=5000)
