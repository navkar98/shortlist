"""SQLite storage. Each job is stored once per (ats, slug, job_id), scored at most once, and notified at most once."""
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .categories import groups
from .fetchers import Job

if os.name == "nt":
    import msvcrt
else:
    import fcntl

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    ats         TEXT NOT NULL,
    slug        TEXT NOT NULL,
    job_id      TEXT NOT NULL,
    company     TEXT NOT NULL,
    title       TEXT NOT NULL,
    location    TEXT NOT NULL,
    url         TEXT NOT NULL,
    role_hash   TEXT NOT NULL,  -- equal for identical postings of one role in several locations
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    status      TEXT,           -- NULL until handled, then 'scored', 'failed', or 'duplicate'
    dup_of      TEXT,           -- for duplicates: key of the posting that was scored
    score       INTEGER,
    result      TEXT,           -- validated scoring result as JSON
    scored_at   TEXT,
    notified_at TEXT,
    PRIMARY KEY (ats, slug, job_id)
)"""
RUNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    started_at   TEXT NOT NULL,     -- UTC ISO timestamp
    jobs_fetched INTEGER NOT NULL,
    exit_code    INTEGER NOT NULL
)"""
SITES_SCHEMA = """
CREATE TABLE IF NOT EXISTS sites (
    url           TEXT PRIMARY KEY, -- a careers page from config.career_pages
    name          TEXT NOT NULL,
    status        TEXT NOT NULL,    -- 'board' (a supported job board), 'recipe' (CSS recipe), 'unsupported'
    board         TEXT,             -- "ats:slug" when status = 'board'
    recipe        TEXT,             -- HtmlBoard JSON when status = 'recipe'
    note          TEXT,             -- how it was found, or why it is unsupported
    agent_calls   INTEGER NOT NULL, -- LLM calls this discovery used
    discovered_at TEXT NOT NULL,
    retry_after   TEXT,             -- don't discover this site again before then
    empty_runs    INTEGER NOT NULL DEFAULT 0,  -- consecutive runs in which it returned no jobs
    last_ok       TEXT              -- last run in which it returned jobs
)"""
SCANS_SCHEMA = """
CREATE TABLE IF NOT EXISTS board_scans (
    board          TEXT PRIMARY KEY, -- "ats:slug" or "html:<url>"
    last_full_scan TEXT NOT NULL
)"""
TRACKING_SCHEMA = """
CREATE TABLE IF NOT EXISTS tracking (   -- what you did with a job (web app)
    ats        TEXT NOT NULL,
    slug       TEXT NOT NULL,
    job_id     TEXT NOT NULL,
    stage      TEXT NOT NULL DEFAULT 'new',  -- one of STAGES
    notes      TEXT NOT NULL DEFAULT '',
    feedback   INTEGER NOT NULL DEFAULT 0,   -- 1 thumbs up, -1 thumbs down
    applied_at TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (ats, slug, job_id)
)"""
STAGES = ["new", "saved", "applied", "interviewing", "offer", "rejected", "not_interested"]
# When each board was last read, one row per board. Telling if a posting has closed needs this on nearly every page, and
# working it out from `jobs` means reading the whole table.
BOARDS_SCHEMA = """
CREATE TABLE IF NOT EXISTS boards (
    ats        TEXT NOT NULL,
    slug       TEXT NOT NULL,
    board_seen TEXT NOT NULL,   -- the latest last_seen of its jobs
    PRIMARY KEY (ats, slug)
)"""
# What application forms asked that the stored answers didn't cover (apply.py): one row per job and question, with
# the agent's suggested answer until you confirm or edit it. Kept here, not in answers.yaml, which stays your own
# short list of facts.
QUESTIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS apply_questions (
    id          INTEGER PRIMARY KEY,
    job         TEXT NOT NULL,     -- "ats:slug:job_id" for a stored job, else the link applied from
    company     TEXT NOT NULL DEFAULT '',
    title       TEXT NOT NULL DEFAULT '',
    url         TEXT NOT NULL DEFAULT '',
    question    TEXT NOT NULL,
    suggested   TEXT NOT NULL DEFAULT '',
    answer      TEXT,              -- NULL until you confirm one
    reuse       INTEGER NOT NULL DEFAULT 0,  -- 1: the answer holds at other companies too
    asked_at    TEXT NOT NULL,
    answered_at TEXT
)"""
# The jobs you picked to be applied to, which apply.py works through in one browser window, and how each went.
QUEUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS apply_queue (
    ats      TEXT NOT NULL,
    slug     TEXT NOT NULL,
    job_id   TEXT NOT NULL,
    added_at TEXT NOT NULL,
    status   TEXT NOT NULL DEFAULT 'queued',  -- queued | running | ready (filled, yours to send) | submitted |
                                              -- questions | stopped | failed
    note     TEXT NOT NULL DEFAULT '',
    tried_at TEXT,
    PRIMARY KEY (ats, slug, job_id)
)"""
# Sites the account password was typed into, by host: the next application there signs in before creating an account.
ACCOUNTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS apply_accounts (
    host     TEXT PRIMARY KEY,
    first_at TEXT NOT NULL
)"""
# Every model call (scoring.ask), for the web app's Usage page. Token counts are NULL when the backend doesn't report
# them; cost_usd is what the claude CLI says the tokens cost at list prices, which a subscription is not billed.
CALLS_SCHEMA = """
CREATE TABLE IF NOT EXISTS model_calls (
    at            TEXT NOT NULL,     -- UTC ISO timestamp, when the call ended
    task          TEXT NOT NULL,     -- score | recheck | rescore | discover | apply | check
    ref           TEXT NOT NULL DEFAULT '',  -- discover: the careers page; apply: the job ("ats:slug:job_id" or its link)
    backend       TEXT NOT NULL,
    model         TEXT NOT NULL,
    items         INTEGER NOT NULL,  -- jobs in a scoring call, else 1
    ok            INTEGER NOT NULL,  -- 0: the call failed
    seconds       REAL NOT NULL,
    input_tokens  INTEGER,           -- read at full price, not from or into the cache
    output_tokens INTEGER,
    cache_read    INTEGER,
    cache_write   INTEGER,
    cost_usd      REAL
)"""
# Where a subscription's limits stood when a call last reported them: 'five_hour' (the session) and 'seven_day'.
LIMITS_SCHEMA = """
CREATE TABLE IF NOT EXISTS model_limits (
    backend   TEXT NOT NULL,
    name      TEXT NOT NULL,
    used      REAL NOT NULL,   -- 0.13: 13% of the limit
    resets_at TEXT,
    seen_at   TEXT NOT NULL,
    PRIMARY KEY (backend, name)
)"""
# Scored jobs are a tiny part of `jobs`; the web app mostly reads those. Both indexes change only when a job is first
# stored or scored, not with each run's last_seen.
INDEXES = ("CREATE INDEX IF NOT EXISTS jobs_scored ON jobs(score) WHERE status = 'scored'",
           "CREATE INDEX IF NOT EXISTS jobs_new ON jobs(first_seen) WHERE status IS NULL",
           "CREATE INDEX IF NOT EXISTS model_calls_at ON model_calls(at)")
# Columns added after the first release of a table; `connect` adds any that an older database lacks.
ADDED_COLUMNS = {
    "jobs": {"description": "TEXT",   # kept for scored jobs, for the job detail view and rescoring
             "scored_with": "TEXT"},  # fingerprint of the resume, preferences, and prompt a job was scored with
    "runs": {"finished_at": "TEXT", "dry_run": "INTEGER NOT NULL DEFAULT 0", "first_seen": "INTEGER",
             "scored": "INTEGER", "matches": "INTEGER", "sent": "INTEGER"},
}
WHERE_JOB = "WHERE ats = ? AND slug = ? AND job_id = ?"


@contextmanager
def single_run(lock_path: str, about: dict | None = None):
    """An exclusive lock for a run or a discovery, so a scheduled run and one started from the web app never overlap.
    Yields False when another process holds it. The operating system drops the lock if the process dies. With `about`
    (what the holder is, where it logs), the holder also writes that to `<lock>.json`, so a web app that didn't start
    it (the scheduled task's run, or one a closed web app started) can show its log; see `run_holder`."""
    handle = open(lock_path, "a+")
    locked = False
    try:
        handle.seek(0)
        try:
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError:
            pass
        if locked and about is not None:  # a separate file: Windows locks block reading the lock file's first byte
            info = {**about, "pid": os.getpid(), "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            try:
                Path(f"{lock_path}.json").write_text(json.dumps(info), encoding="utf-8", newline="\n")
            except OSError:
                pass  # only the web app's view of this run depends on it
        yield locked
    finally:
        if locked and os.name == "nt":
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        handle.close()


def run_in_progress(db_path: str) -> bool:
    """Whether a run, discovery, or re-score holds the run lock, in any process: the scheduled task, or a terminal."""
    with single_run(f"{db_path}.lock") as free:
        return not free


def run_holder(db_path: str) -> dict:
    """What holds the run lock, as it wrote when it took the lock ({command, log, pid, started_at}); {} when nothing
    holds it or it said nothing. The file of a run that has ended is left behind but never read: the lock is free."""
    if not run_in_progress(db_path):
        return {}
    try:
        info = json.loads(Path(f"{db_path}.lock.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return info if isinstance(info, dict) else {}


def connect(path: str, *, any_thread: bool = False) -> sqlite3.Connection:
    """`any_thread`: for one connection shared by worker threads, which then take turns with a lock."""
    conn = sqlite3.connect(path, timeout=30, check_same_thread=not any_thread)  # a run and the web app may both write
    conn.row_factory = sqlite3.Row
    # " ml research " for a title, so a query can pick a group: job_groups(title) LIKE '% ml %'
    conn.create_function("job_groups", 1, lambda title: f" {' '.join(groups(title))} ", deterministic=True)
    for schema in (SCHEMA, RUNS_SCHEMA, SITES_SCHEMA, SCANS_SCHEMA, TRACKING_SCHEMA, BOARDS_SCHEMA, QUESTIONS_SCHEMA,
                   QUEUE_SCHEMA, ACCOUNTS_SCHEMA, CALLS_SCHEMA, LIMITS_SCHEMA):
        conn.execute(schema)
    with conn:
        for table, columns in ADDED_COLUMNS.items():
            have = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            for column, declaration in columns.items():
                if column not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
        for index in INDEXES:
            conn.execute(index)
        if not conn.execute("SELECT 1 FROM boards LIMIT 1").fetchone():  # a database from before this table
            conn.execute("INSERT OR IGNORE INTO boards SELECT ats, slug, max(last_seen) FROM jobs GROUP BY ats, slug")
    return conn


def known_keys(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT ats || ':' || slug || ':' || job_id FROM jobs")}


def unscored_jobs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT ats, slug, job_id, company, title, location, url FROM jobs WHERE status IS NULL").fetchall()


def full_scans_due(conn: sqlite3.Connection, boards: list[str], before: str) -> set[str]:
    """Boards never fully scanned, or last fully scanned before `before`."""
    last = dict(conn.execute("SELECT board, last_full_scan FROM board_scans").fetchall())
    return {b for b in boards if last.get(b, "") < before}


def record_full_scans(conn: sqlite3.Connection, boards: set[str], now: str) -> None:
    with conn:
        conn.executemany("INSERT OR REPLACE INTO board_scans (board, last_full_scan) VALUES (?, ?)",
                         [(b, now) for b in boards])


def sites(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {row["url"]: row for row in conn.execute("SELECT * FROM sites ORDER BY name")}


def save_site(conn: sqlite3.Connection, url: str, name: str, status: str, *, board: str | None = None,
              recipe: str | None = None, note: str = "", agent_calls: int = 0, now: str,
              retry_after: str | None = None) -> None:
    with conn:
        conn.execute("INSERT OR REPLACE INTO sites (url, name, status, board, recipe, note, agent_calls, discovered_at,"
                     " retry_after, empty_runs) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                     (url, name, status, board, recipe, note, agent_calls, now, retry_after))


def record_site_results(conn: sqlite3.Connection, jobs_by_url: dict[str, int], now: str) -> None:
    """After a run: count consecutive empty runs per site, so a site whose board or recipe broke gets rediscovered."""
    with conn:
        for url, n in jobs_by_url.items():
            if n:
                conn.execute("UPDATE sites SET empty_runs = 0, last_ok = ? WHERE url = ?", (now, url))
            else:
                conn.execute("UPDATE sites SET empty_runs = empty_runs + 1 WHERE url = ?", (url,))


def forget_site(conn: sqlite3.Connection, name_or_url: str) -> int:
    with conn:
        return conn.execute("DELETE FROM sites WHERE url = ? OR lower(name) = lower(?)", (name_or_url, name_or_url)).rowcount


def record_run(conn: sqlite3.Connection, started_at: str, jobs_fetched: int, exit_code: int, *, dry_run: bool = False,
               finished_at: str | None = None, stats: dict | None = None) -> None:
    stats = stats or {}
    with conn:
        conn.execute("INSERT INTO runs (started_at, jobs_fetched, exit_code, dry_run, finished_at, first_seen, scored,"
                     " matches, sent) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (started_at, jobs_fetched, exit_code, int(dry_run), finished_at, stats.get("first_seen"),
                      stats.get("scored"), stats.get("matches"), stats.get("sent")))


def completed_runs(conn: sqlite3.Connection, since: str) -> list[str]:
    """Start times of real (not dry) runs since `since` that fetched jobs and finished cleanly, newest first."""
    return [row[0] for row in conn.execute(
        "SELECT started_at FROM runs WHERE exit_code = 0 AND jobs_fetched > 0 AND dry_run = 0 AND started_at >= ?"
        " ORDER BY started_at DESC", (since,))]


def recent_runs(conn: sqlite3.Connection, limit: int = 50) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()


def job_row(conn: sqlite3.Connection, rowid: int) -> sqlite3.Row | None:
    return conn.execute("SELECT j.rowid AS id, j.*, coalesce(t.stage, 'new') AS stage, coalesce(t.notes, '') AS notes,"
                        " coalesce(t.feedback, 0) AS feedback, t.applied_at FROM jobs j LEFT JOIN tracking t"
                        " USING (ats, slug, job_id) WHERE j.rowid = ?", (rowid,)).fetchone()


def set_tracking(conn: sqlite3.Connection, rowid: int, now: str, *, stage: str | None = None, notes: str | None = None,
                 feedback: int | None = None) -> None:
    """Update what the user did with a job; setting the stage to 'applied' the first time records the date."""
    row = job_row(conn, rowid)
    if row is None:
        raise KeyError(rowid)
    stage = stage if stage is not None else row["stage"]
    if stage not in STAGES:
        raise ValueError(f"unknown stage {stage!r}")
    applied_at = row["applied_at"] or (now if stage == "applied" else None)
    with conn:
        conn.execute("INSERT OR REPLACE INTO tracking (ats, slug, job_id, stage, notes, feedback, applied_at, updated_at)"
                     " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (row["ats"], row["slug"], row["job_id"], stage, notes if notes is not None else row["notes"],
                      feedback if feedback is not None else row["feedback"], applied_at, now))


def queue_waiting(row) -> bool:
    """Whether a `queue_rows` row is for the next start of the queue: queued, or left "running" by a process that was
    killed, or waiting for answers you have all given since; never a job you applied to meanwhile."""
    return row["stage"] != "applied" and (row["status"] in ("queued", "running")
                                          or (row["status"] == "questions" and not row["open"]))


def _plain(text: str) -> str:
    return re.sub(r"[\W_]+", " ", text).strip().lower()


def add_questions(conn: sqlite3.Connection, job: dict, questions: list[dict], now: str) -> int:
    """Store what a job's form asked (`job`: key, company, title, url), unanswered, with the suggested answers.
    A question this job already has keeps its row (and your answer). Returns how many were new."""
    have = {_plain(r["question"]) for r in conn.execute("SELECT question FROM apply_questions WHERE job = ?", (job["key"],))}
    new = [q for q in questions if _plain(q["question"]) not in have]
    with conn:
        conn.executemany(
            "INSERT INTO apply_questions (job, company, title, url, question, suggested, reuse, asked_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(job["key"], job.get("company") or "", job.get("title") or "", job.get("url") or "", q["question"],
              q.get("suggested") or "", int(bool(q.get("reusable"))), now) for q in new])
    return len(new)


def confirmed_answers(conn: sqlite3.Connection, job_key: str) -> list[sqlite3.Row]:
    """The answers you confirmed that apply to this job: its own, and the ones marked as holding everywhere."""
    return conn.execute("SELECT question, answer, job = ? AS own FROM apply_questions WHERE answer IS NOT NULL"
                        " AND (job = ? OR reuse = 1) ORDER BY id", (job_key, job_key)).fetchall()


def open_questions(conn: sqlite3.Connection, job_key: str | None = None) -> list[sqlite3.Row]:
    """Questions still waiting for your answer, oldest first; for one job, or all."""
    where, args = (" AND job = ?", (job_key,)) if job_key else ("", ())
    return conn.execute(f"SELECT * FROM apply_questions WHERE answer IS NULL{where} ORDER BY id", args).fetchall()


def answer_question(conn: sqlite3.Connection, question_id: int, answer: str, reuse: bool, now: str) -> None:
    with conn:
        conn.execute("UPDATE apply_questions SET answer = ?, reuse = ?, answered_at = ? WHERE id = ?",
                     (answer, int(reuse), now, question_id))


def queue_add(conn: sqlite3.Connection, rowids: list[int], now: str) -> int:
    """Put jobs (by their number) in the apply queue; one already there is queued again, for another try. Jobs
    already applied to are left out. Returns how many are now queued."""
    added = 0
    with conn:
        for rowid in rowids:
            row = job_row(conn, rowid)
            if row is None or row["stage"] == "applied":
                continue
            conn.execute("INSERT INTO apply_queue (ats, slug, job_id, added_at) VALUES (?, ?, ?, ?)"
                         " ON CONFLICT DO UPDATE SET status = 'queued', note = ''",
                         (row["ats"], row["slug"], row["job_id"], now))
            added += 1
    return added


def queue_remove(conn: sqlite3.Connection, rowid: int | None = None) -> None:
    """Take one job out of the apply queue; without a job, every one that was applied to."""
    with conn:
        if rowid is None:
            conn.execute("DELETE FROM apply_queue WHERE status = 'submitted' OR (ats, slug, job_id) IN"
                         " (SELECT ats, slug, job_id FROM tracking WHERE stage = 'applied')")
        else:
            conn.execute("DELETE FROM apply_queue WHERE (ats, slug, job_id) ="
                         " (SELECT ats, slug, job_id FROM jobs WHERE rowid = ?)", (rowid,))


def queue_set(conn: sqlite3.Connection, rowid: int, status: str, note: str, now: str) -> None:
    with conn:
        conn.execute("UPDATE apply_queue SET status = ?, note = ?, tried_at = ? WHERE (ats, slug, job_id) ="
                     " (SELECT ats, slug, job_id FROM jobs WHERE rowid = ?)", (status, note, now, rowid))


def queue_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """The apply queue in the order the jobs were added, each with its job, tracker stage, and how many of its
    form's questions still wait for your answer (`open`)."""
    return conn.execute(
        "SELECT j.rowid AS id, j.ats, j.slug, j.job_id, j.company, j.title, j.location, j.url, j.score,"
        " coalesce(t.stage, 'new') AS stage, q.status, q.note, q.added_at, q.tried_at,"
        " (SELECT count(*) FROM apply_questions a WHERE a.answer IS NULL"
        "  AND a.job = j.ats || ':' || j.slug || ':' || j.job_id) AS open"
        " FROM apply_queue q JOIN jobs j USING (ats, slug, job_id) LEFT JOIN tracking t USING (ats, slug, job_id)"
        " ORDER BY q.added_at, j.rowid").fetchall()


def queue_statuses(conn: sqlite3.Connection) -> dict[int, str]:
    """Job number -> its status in the apply queue, for the jobs that are in it."""
    return dict(conn.execute("SELECT j.rowid, q.status FROM apply_queue q JOIN jobs j USING (ats, slug, job_id)"))


def account_hosts(conn: sqlite3.Connection) -> dict[str, str]:
    """Host -> the day the account password was first typed there."""
    return dict(conn.execute("SELECT host, substr(first_at, 1, 10) FROM apply_accounts"))


def add_account_hosts(conn: sqlite3.Connection, hosts: list[str], now: str) -> None:
    with conn:
        conn.executemany("INSERT OR IGNORE INTO apply_accounts (host, first_at) VALUES (?, ?)", [(h, now) for h in hosts])


def record_call(conn: sqlite3.Connection, call: dict) -> None:
    """Keep one model call: the model_calls columns by name, those the backend didn't report left out, and under
    `limits` where each limit stood ({name: {used, resets_at}}), which replaces what was known about it."""
    columns = ("at", "task", "ref", "backend", "model", "items", "ok", "seconds", "input_tokens", "output_tokens",
               "cache_read", "cache_write", "cost_usd")
    with conn:
        conn.execute(f"INSERT INTO model_calls ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
                     [call.get(c) for c in columns])
        conn.executemany("INSERT OR REPLACE INTO model_limits (backend, name, used, resets_at, seen_at)"
                         " VALUES (?, ?, ?, ?, ?)",
                         [(call["backend"], name, limit["used"], limit["resets_at"], call["at"])
                          for name, limit in (call.get("limits") or {}).items()])


def upsert_jobs(conn: sqlite3.Connection, jobs: list[Job], now: str) -> int:
    """Insert unseen jobs and refresh last_seen on known ones. Returns how many were new."""
    with conn:
        before = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO jobs (ats, slug, job_id, company, title, location, url, role_hash, first_seen,"
            " last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(j.ats, j.slug, j.job_id, j.company, j.title, j.location, j.url, j.role_hash, now, now) for j in jobs])
        inserted = conn.total_changes - before
        conn.executemany(f"UPDATE jobs SET last_seen = ? {WHERE_JOB}", [(now, j.ats, j.slug, j.job_id) for j in jobs])
        conn.executemany("INSERT INTO boards (ats, slug, board_seen) VALUES (?, ?, ?) ON CONFLICT (ats, slug)"
                         " DO UPDATE SET board_seen = max(board_seen, excluded.board_seen)",
                         [(ats, slug, now) for ats, slug in {(j.ats, j.slug) for j in jobs}])
    return inserted


def unscored_first_seen(conn: sqlite3.Connection) -> dict[str, str]:
    """Key -> first_seen of every job not handled yet."""
    return dict(conn.execute("SELECT ats || ':' || slug || ':' || job_id, first_seen FROM jobs WHERE status IS NULL"))


def handled_roles(conn: sqlite3.Connection) -> dict[str, str]:
    """role_hash -> key of the posting that was scored (or failed) for that role."""
    return {row[0]: row[1] for row in conn.execute(
        "SELECT role_hash, ats || ':' || slug || ':' || job_id FROM jobs WHERE status IN ('scored', 'failed')")}


def save_result(conn: sqlite3.Connection, job: Job, result_json: str | None, score: int | None, now: str,
                scored_with: str = "") -> None:
    """Record a score (or a permanent failure when result_json is None). `job.location` may list several locations,
    and `job.role_hash` reflects the full description when it was fetched after the job was first stored."""
    with conn:
        conn.execute(f"UPDATE jobs SET status = ?, score = ?, result = ?, scored_at = ?, location = ?, role_hash = ?,"
                     f" description = ?, scored_with = ? {WHERE_JOB}",
                     ("scored" if result_json else "failed", score, result_json, now, job.location, job.role_hash,
                      job.description, scored_with or None, job.ats, job.slug, job.job_id))


def mark_duplicates(conn: sqlite3.Connection, jobs: list[Job], of_key: str) -> None:
    with conn:
        conn.executemany(f"UPDATE jobs SET status = 'duplicate', dup_of = ? {WHERE_JOB}",
                         [(of_key, j.ats, j.slug, j.job_id) for j in jobs])


def mark_notified(conn: sqlite3.Connection, rows: list[sqlite3.Row], now: str) -> None:
    with conn:
        conn.executemany(f"UPDATE jobs SET notified_at = ? {WHERE_JOB}",
                         [(now, r["ats"], r["slug"], r["job_id"]) for r in rows])


# A posting is closed when its board was read without it. Sources that list every open job do so on each read; Workday
# boards are read to the end at least weekly (FULL_SCAN_EVERY), so a job unseen for longer than that is gone. Amazon
# searches (newest 500) and HTML boards (limited pages) can drop an open job, so they never count as closed.
# Rippling and BambooHR answer with the whole board at once (no paging; BambooHR's totalCount equals the jobs returned).
COMPLETE_LISTS = ("greenhouse", "lever", "ashby", "workable", "simplify", "rippling", "bamboohr")
BOARD_SEEN = "boards"
UNSEEN_DAYS = 8  # a week between full reads of a paged board, and a day to spare
CLOSED = (f"(j.last_seen < b.board_seen AND (j.ats IN {COMPLETE_LISTS} OR j.ats = 'workday'"
          f" AND julianday(b.board_seen) - julianday(j.last_seen) > {UNSEEN_DAYS}))")


def feedback_examples(conn: sqlite3.Connection, min_score: int, limit: int) -> list[dict]:
    """Jobs the user judged, as examples for the scorer: thumbs up or down, or else what they did (applied is a good
    fit, "not interested" a poor one). Ratings that disagree with the score come first, they teach the most; then the
    most recent. At most half the examples are of one kind, when the other kind has enough."""
    rows = conn.execute(
        "SELECT j.title, j.company, j.location, j.score, t.feedback, t.stage, t.updated_at FROM tracking t"
        " JOIN jobs j USING (ats, slug, job_id) WHERE j.status = 'scored' AND (t.feedback != 0"
        " OR t.stage IN ('applied', 'interviewing', 'offer', 'not_interested')) ORDER BY t.updated_at DESC").fetchall()
    examples = []
    for r in rows:
        good = r["feedback"] > 0 if r["feedback"] else r["stage"] != "not_interested"
        examples.append({"title": r["title"], "company": r["company"], "location": r["location"], "score": r["score"],
                         "good": good, "disagrees": good != (r["score"] >= min_score)})
    examples.sort(key=lambda e: not e["disagrees"])  # stable: disagreements first, each group newest first
    good, poor = [e for e in examples if e["good"]], [e for e in examples if not e["good"]]
    n_good = min(len(good), max(limit // 2, limit - len(poor)))
    return sorted(good[:n_good] + poor[:limit - n_good], key=lambda e: not e["disagrees"])


def rescore_candidates(conn: sqlite3.Connection, from_score: int, outdated_from: str | None) -> list[sqlite3.Row]:
    """Open scored jobs at `from_score` or above, best first; with `outdated_from` (the current fingerprint), only
    those scored with another resume, preferences, or prompt."""
    return conn.execute(
        f"SELECT j.* FROM jobs j JOIN {BOARD_SEEN} b USING (ats, slug) WHERE j.status = 'scored' AND j.score >= ?"
        f" AND NOT {CLOSED}"
        + (" AND coalesce(j.scored_with, '') != ?" if outdated_from else "") + " ORDER BY j.score DESC",
        (from_score, outdated_from) if outdated_from else (from_score,)).fetchall()


def pending_matches(conn: sqlite3.Connection, min_score: int, seen_since: str) -> list[sqlite3.Row]:
    """Scored jobs at or above min_score, not yet notified, and seen on their board since `seen_since` (paged boards
    are not re-read to the end every run, so "seen recently" stands for "still listed"); best first."""
    return conn.execute(
        "SELECT ats, slug, job_id, company, title, location, url, score, result FROM jobs WHERE status = 'scored'"
        " AND score >= ? AND notified_at IS NULL AND last_seen >= ? ORDER BY score DESC, company, title",
        (min_score, seen_since)).fetchall()
