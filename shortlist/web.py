"""Local web app: matches, application tracker, sources, runs, and settings (FastAPI + Jinja2 templates + htmx).

It is a single-user app for this computer, without logins. It listens on 127.0.0.1 by default, answers only requests
addressed to localhost (against DNS rebinding), and every request that changes something must carry the token that
is written into each page (so another website open in the browser cannot act on the app).
"""
import csv
import io
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import webbrowser
import zlib
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import yaml
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import db
from .categories import FIELDS, LABELS as GROUP_LABELS, STAGES, groups
from .config import Config, Filters, add_career_page, available_packs, load_config, replace_sections, write_config
from .fetchers import Job
from .notify import LIMITS, REQUIRED_ENV
from .prefilter import build_filter, first_match
from .scoring import (BACKENDS, CHECK_PROMPT, CHECK_SCHEMA, INSTRUCTIONS, KEY_ENV, _describe, ask, build_prompt,
                      fingerprint, needs_key)

log = logging.getLogger(__name__)

HERE = Path(__file__).resolve().parent
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
VISIBLE_STAGES = [s for s in db.STAGES if s != "new"]  # the tracker board's columns
STAGE_LABELS = {"new": "New", "saved": "Saved", "applied": "Applied", "interviewing": "Interviewing", "offer": "Offer",
                "rejected": "Rejected", "not_interested": "Not interested"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Activity:
    """At most one background task (a run, a dry run, or a discovery) as a `python -m shortlist ...` process. Runs
    also take the run lock, so they never overlap a scheduled run either."""

    def __init__(self, config_path: Path):
        self.config_path, self.proc, self.label, self.log_path = config_path, None, "", None

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, label: str, args: list[str]) -> bool:
        if self.running:
            return False
        logs = self.config_path.parent / "logs"
        logs.mkdir(exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.label, self.log_path = label, logs / f"{stamp}-{re.sub(r'[^a-z0-9]+', '-', label.lower()).strip('-')}.log"
        with open(self.log_path, "ab") as output:  # printed output (digest, site table) lands next to the log lines
            self.proc = subprocess.Popen(
                [sys.executable, "-m", "shortlist", *args, "--config", str(self.config_path), "--log-file",
                 str(self.log_path)], cwd=HERE.parent, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return True

    def tail(self, lines: int = 150) -> str:
        if self.log_path is None or not self.log_path.exists():
            return ""
        return "\n".join(self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])


def _terms(text: str) -> list[str]:
    return [t.strip() for t in re.split(r"[,\n]", text) if t.strip()]


def tail_file(path: Path, size: int = 64_000, lines: int = 150) -> str:
    """The end of a log file, which can grow large; "" when there is none."""
    if not path.exists():
        return ""
    with open(path, "rb") as f:
        f.seek(max(0, path.stat().st_size - size))
        return "\n".join(f.read().decode("utf-8", "replace").splitlines()[-lines:])


# --- template helpers ----------------------------------------------------------------------------------------------

def ago(iso: str | None) -> str:
    """'just now', '5m ago', '3h ago', '2d ago', or a date for anything older than two weeks."""
    if not iso:
        return ""
    then = datetime.fromisoformat(iso)
    seconds = (datetime.now(timezone.utc) - then).total_seconds()
    for limit, unit, size in ((3600, "m", 60), (86400, "h", 3600), (86400 * 14, "d", 86400)):
        if seconds < limit:
            return "just now" if seconds < 90 else f"{seconds // size:.0f}{unit} ago"
    return f"{then.astimezone():%b} {then.astimezone().day}"


def hue(name: str) -> int:
    """A stable color (0-359) per company, for its monogram."""
    return zlib.crc32((name or "").lower().encode()) % 360


def initials(name: str) -> str:
    words = re.findall(r"[^\W_]+", name or "")
    return "".join(w[0] for w in words[:2]).upper() or "?"


def band(score: int | None) -> str:
    """The score's color band; the same thresholds as the scoring prompt (85+ apply now, 70-84 strong fit)."""
    return "none" if score is None else "top" if score >= 85 else "good" if score >= 70 else "fair" if score >= 50 else "low"


def compact(n: float | None) -> str:
    """A token count at a glance: 950, 12.3k, 4.56M."""
    if n is None:
        return "–"
    for size, unit in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if n >= size:
            return f"{n / size:.{2 if n < size * 10 else 1 if n < size * 100 else 0}f}{unit}"
    return f"{n:.0f}"


def usd(amount: float) -> str:
    return "under $0.001" if 0 < amount < 0.001 else f"${amount:.3f}" if amount < 1 else f"${amount:,.2f}"


def took(seconds: float) -> str:
    """'4 s', '3.5 min', '1.2 h'."""
    return f"{seconds:.0f} s" if seconds < 90 else f"{seconds / 60:.1f} min" if seconds < 5400 else f"{seconds / 3600:.1f} h"


def until(iso: str | None) -> str:
    """'in 12m', 'in 4h 20m', 'in 3d 5h'; nothing for a time that has passed."""
    minutes = int((datetime.fromisoformat(iso) - datetime.now(timezone.utc)).total_seconds() // 60) if iso else -1
    if minutes < 0:
        return ""
    days, hours = minutes // 1440, minutes % 1440 // 60
    return f"in {days}d {hours}h" if days else f"in {hours}h {minutes % 60}m" if hours else f"in {max(minutes, 1)}m"


# --- queries -------------------------------------------------------------------------------------------------------

PAGE_SIZE = 50
JOINED = f" FROM jobs j JOIN {db.BOARD_SEEN} b USING (ats, slug) LEFT JOIN tracking t USING (ats, slug, job_id) WHERE "


def _match_filters(q: str = "", min_score: int = 0, stage: str = "active", company: str = "", source: str = "",
                   remote: bool = False, days: int = 0, closed: bool = False) -> tuple[list[str], list]:
    where, args = ["j.status = 'scored'"] + ([] if closed else [f"NOT {db.CLOSED}"]), []
    if q:
        where.append("(j.title LIKE ? OR j.company LIKE ? OR j.location LIKE ? OR j.result LIKE ?)")
        args += [f"%{q}%"] * 4
    if min_score:
        where.append("j.score >= ?")
        args.append(min_score)
    if stage == "active":
        where.append("coalesce(t.stage, 'new') NOT IN ('rejected', 'not_interested')")
    elif stage in db.STAGES:
        where.append("coalesce(t.stage, 'new') = ?")
        args.append(stage)
    if company:
        where.append("j.company LIKE ?")
        args.append(f"%{company}%")
    if source:
        where.append("j.ats = ?")
        args.append(source)
    if remote:
        where.append("lower(j.location) LIKE '%remote%'")
    if days:
        where.append("j.first_seen >= ?")
        args.append((datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds"))
    return where, args


def search_jobs(conn, *, level: str = "", field: str = "", sort: str = "score", limit: int = PAGE_SIZE, offset: int = 0,
                **filters) -> tuple[list[dict], int]:
    """One page of scored jobs matching the filters (see `_match_filters`; `level` and `field` are groups from
    categories.py), and how many match in all. Closed postings only on request."""
    where, args = _match_filters(**filters)
    for group in (level, field):
        if group in STAGES or group in FIELDS:
            where.append("job_groups(j.title) LIKE ?")
            args.append(f"% {group} %")
    sql = JOINED + " AND ".join(where)
    # The rowid settles ties, so "Show more" can't repeat or skip a job.
    order = "j.first_seen DESC, j.score DESC, j.rowid" if sort == "newest" else "j.score DESC, j.first_seen DESC, j.rowid"
    total = conn.execute("SELECT count(*)" + sql, args).fetchone()[0]
    rows = conn.execute("SELECT j.rowid AS id, j.company, j.title, j.location, j.url, j.ats, j.score, j.result,"
                        " j.first_seen, j.last_seen, coalesce(t.stage, 'new') AS stage, coalesce(t.feedback, 0) AS feedback,"
                        f" {db.CLOSED} AS closed{sql} ORDER BY {order} LIMIT ? OFFSET ?", [*args, limit, offset])
    return [_with_groups(_with_result(dict(r))) for r in rows], total


def group_counts(conn, *, level: str = "", field: str = "", **filters) -> dict[str, int]:
    """How many jobs each group would show with the other filters as they are: stages counted within the chosen
    field, fields within the chosen stage."""
    where, args = _match_filters(**filters)
    tagged = [set(groups(r[0])) for r in conn.execute("SELECT j.title" + JOINED + " AND ".join(where), args)]
    counts = {g: sum(1 for t in tagged if g in t and (not field or field in t)) for g in STAGES}
    counts.update({g: sum(1 for t in tagged if g in t and (not level or level in t)) for g in FIELDS})
    return counts


def _with_groups(row: dict) -> dict:
    """The stages a title names, shown on each match (its field is plain from the title itself)."""
    row["groups"] = [g for g in groups(row["title"]) if g in STAGES and g != "senior"]
    return row


def _with_result(row: dict) -> dict:
    row["result"] = json.loads(row["result"]) if row.get("result") else {}
    return row


def board_health(conn) -> list[dict]:
    last_run = conn.execute("SELECT max(started_at) FROM runs").fetchone()[0] or ""
    return [dict(r) for r in conn.execute(
        "SELECT ats, slug, max(company) AS company, count(*) AS stored, sum(last_seen >= ?) AS seen_last_run,"
        " max(last_seen) AS last_seen, sum(status = 'scored') AS scored FROM jobs GROUP BY ats, slug"
        " ORDER BY seen_last_run = 0 DESC, company", (last_run,))]


def last_run_start(conn) -> str:
    return conn.execute("SELECT max(started_at) FROM runs").fetchone()[0] or ""


def nav_counts(conn, min_score: int) -> dict:
    """Badges in the sidebar: strong matches nobody has acted on yet, and applications in play."""
    waiting = conn.execute("SELECT count(*)" + JOINED + "j.status = 'scored' AND j.score >= ?"
                           f" AND coalesce(t.stage, 'new') = 'new' AND NOT {db.CLOSED}", (min_score,)).fetchone()[0]
    active = conn.execute("SELECT count(*) FROM tracking WHERE stage IN ('saved', 'applied', 'interviewing', 'offer')"
                          ).fetchone()[0]
    questions = conn.execute("SELECT count(*) FROM apply_questions WHERE answer IS NULL").fetchone()[0]
    queued = conn.execute("SELECT count(*) FROM apply_queue WHERE status IN ('queued', 'running')").fetchone()[0]
    return {"matches": waiting, "tracker": active, "questions": questions, "queue": queued}


def question_groups(conn) -> list[dict]:
    """What application forms asked, by job, newest first: the questions waiting for your answer and the ones you
    confirmed, with the job's number (to apply from here) and stage when it is a stored job."""
    jobs: dict[str, dict] = {}
    for r in conn.execute("SELECT * FROM apply_questions ORDER BY id"):
        group = jobs.setdefault(r["job"], {"key": r["job"], "company": r["company"], "title": r["title"],
                                           "url": r["url"], "open": [], "confirmed": [], "id": None, "stage": "new"})
        group["open" if r["answer"] is None else "confirmed"].append(dict(r))
    for group in jobs.values():
        parts = group["key"].split(":", 2)
        row = len(parts) == 3 and not group["key"].startswith("http") and conn.execute(
            "SELECT j.rowid AS id, coalesce(t.stage, 'new') AS stage FROM jobs j LEFT JOIN tracking t"
            " USING (ats, slug, job_id) WHERE j.ats = ? AND j.slug = ? AND j.job_id = ?", parts).fetchone()
        if row:
            group.update(id=row["id"], stage=row["stage"])
    return sorted(jobs.values(), key=lambda g: (not g["open"], -max(q["id"] for q in g["open"] + g["confirmed"])))


def overview(conn, min_score: int) -> dict:
    now = datetime.now(timezone.utc)
    week = (now - timedelta(days=7)).isoformat(timespec="seconds")
    kpi = dict(conn.execute(
        f"SELECT count(*) AS scored, sum(j.score >= :m AND coalesce(t.stage, 'new') = 'new' AND NOT {db.CLOSED}) AS waiting,"
        " sum(j.score >= :m AND j.first_seen >= :week) AS strong_week, sum(j.first_seen >= :week) AS scored_week,"
        " sum(coalesce(t.stage, 'new') IN ('applied', 'interviewing', 'offer')) AS applied,"
        " sum(coalesce(t.stage, 'new') IN ('interviewing', 'offer')) AS interviewing"
        + JOINED + "j.status = 'scored'", {"m": min_score, "week": week}).fetchone())
    top, _ = search_jobs(conn, min_score=min_score, stage="new", days=7, limit=6)
    if not top:  # a quiet week: the best ones still waiting
        top, _ = search_jobs(conn, min_score=min_score, stage="new", limit=6)
    buckets = [0] * 10
    for bucket, n in conn.execute("SELECT min(score / 10, 9), count(*) FROM jobs WHERE status = 'scored' GROUP BY 1"):
        buckets[bucket] = n
    first_day = (now - timedelta(days=13)).date()
    per_day = dict(conn.execute("SELECT substr(first_seen, 1, 10), count(*) FROM jobs WHERE status = 'scored'"
                                " AND score >= ? AND first_seen >= ? GROUP BY 1", (min_score, first_day.isoformat())))
    days = [(first_day + timedelta(days=i)) for i in range(14)]
    funnel = dict(conn.execute("SELECT stage, count(*) FROM tracking GROUP BY stage"))
    runs = [dict(r) for r in db.recent_runs(conn, limit=1)]
    return {"kpi": kpi, "top": top, "buckets": buckets, "daily": [(d, per_day.get(d.isoformat(), 0)) for d in days],
            "funnel": funnel, "last_run": runs[0] if runs else None}


# --- model usage ---------------------------------------------------------------------------------------------------

TASK_LABELS = {"score": "Scoring new jobs", "recheck": "Re-checking close scores, one job a call",
               "rescore": "Re-scoring", "discover": "Discovering careers pages", "apply": "Applying",
               "check": "Connection and limit checks"}
LIMIT_LABELS = {"five_hour": "Session limit · 5 hours", "seven_day": "Weekly limit · 7 days"}
# A call's tokens, all kinds together. Calls whose backend reported none count as 0 (see `counted`).
TOKENS = "(coalesce(input_tokens, 0) + coalesce(output_tokens, 0) + coalesce(cache_read, 0) + coalesce(cache_write, 0))"
USAGE_PERIODS = [(1, "24 hours"), (7, "7 days"), (30, "30 days"), (0, "All time")]
EXPECT_FROM_DAYS = 30  # expected tokens are averages over this many days: older calls saw another prompt and resume


def usage(conn, days: int) -> dict:
    """What model calls used over the last `days` days (0: ever), where the limits stood when last reported, the last
    14 days day by day, and the latest calls. "fresh" is what the model read at full price (input + cache writes)."""
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=days)).isoformat(timespec="seconds") if days else ""
    by_task = [dict(r) for r in conn.execute(
        f"SELECT task, count(*) AS calls, sum(NOT ok) AS failed, sum(items) AS items,"
        f" sum(input_tokens IS NOT NULL) AS counted, sum(coalesce(input_tokens, 0) + coalesce(cache_write, 0)) AS fresh,"
        f" sum(coalesce(cache_read, 0)) AS cached, sum(coalesce(output_tokens, 0)) AS output, sum({TOKENS}) AS tokens,"
        f" total(cost_usd) AS cost, sum(seconds) AS seconds FROM model_calls WHERE at >= ? GROUP BY task"
        f" ORDER BY tokens DESC, calls DESC", (since,))]
    total = {key: sum(r[key] for r in by_task) for key in ("calls", "failed", "counted", "fresh", "cached", "output",
                                                           "tokens", "cost", "seconds")}
    limits = {r["name"]: {**r, "past": bool(r["resets_at"]) and datetime.fromisoformat(r["resets_at"]) <= now}
              for r in map(dict, conn.execute("SELECT * FROM model_limits ORDER BY seen_at"))}
    first_day = (now - timedelta(days=13)).date()
    per_day = {day: (tokens, uncached) for day, tokens, uncached in conn.execute(
        f"SELECT substr(at, 1, 10), sum({TOKENS}), sum({TOKENS} - coalesce(cache_read, 0)) FROM model_calls"
        f" WHERE at >= ? GROUP BY 1", (first_day.isoformat(),))}
    days_shown = [first_day + timedelta(days=i) for i in range(14)]
    recent = [dict(r) for r in conn.execute(f"SELECT *, {TOKENS} AS tokens FROM model_calls ORDER BY rowid DESC LIMIT 25")]
    return {"by_task": by_task, "total": total, "recent": recent,
            "limits": [(name, limits.get(name)) for name in dict.fromkeys([*LIMIT_LABELS, *limits])],
            "daily": [(d, *per_day.get(d.isoformat(), (0, 0))) for d in days_shown]}


def expected_usage(conn) -> dict:
    """What one unit of each task is expected to use, {tokens, cost, seconds, basis} by task, from what the calls of
    the last 30 days used on average; a task with no call that reported tokens is left out.

    - "job": one new job in a run: its share of a batch, and of the re-checks alone that follow for close scores.
    - "rescore": one job scored alone (the re-checks are the same kind of call, when nothing was re-scored yet).
    - "discover", "apply": one careers page, one job applied to, with every agent call made for it."""
    since = (datetime.now(timezone.utc) - timedelta(days=EXPECT_FROM_DAYS)).isoformat(timespec="seconds")
    got = {r["task"]: dict(r) for r in conn.execute(
        f"SELECT task, count(*) AS calls, sum(items) AS items, count(DISTINCT ref) AS refs, sum({TOKENS}) AS tokens,"
        f" sum(cost_usd) AS cost, sum(seconds) AS seconds FROM model_calls WHERE ok AND input_tokens IS NOT NULL"
        f" AND at >= ? GROUP BY task", (since,))}

    def per(tasks: list[str], units: int, basis: str) -> dict:
        rows = [got[t] for t in tasks if t in got]
        costs = [r["cost"] for r in rows if r["cost"] is not None]
        return {"tokens": sum(r["tokens"] for r in rows) / units, "cost": sum(costs) / units if costs else None,
                "seconds": sum(r["seconds"] for r in rows) / units, "basis": basis}

    def s(n: int) -> str:
        return "" if n == 1 else "s"

    expected = {}
    if score := got.get("score"):
        rechecks = got.get("recheck", {}).get("calls", 0)
        expected["job"] = per(["score", "recheck"], score["items"],
                              f"{score['items']:,} job{s(score['items'])} scored in {score['calls']:,} call"
                              f"{s(score['calls'])}, and {rechecks:,} re-check{s(rechecks)} alone")
    if alone := got.get("rescore") or got.get("recheck"):
        expected["rescore"] = per([alone["task"]], alone["calls"], f"{alone['calls']:,} job{s(alone['calls'])} scored alone")
    for task, unit in [("discover", "careers page"), ("apply", "job")]:
        if task in got:
            n, calls = got[task]["refs"], got[task]["calls"]
            expected[task] = per([task], n, f"{n:,} {unit}{s(n)}, {calls:,} agent call{s(calls)}")
    if check := got.get("check"):
        expected["check"] = per(["check"], check["calls"], f"{check['calls']:,} check{s(check['calls'])}")
    return expected


# Words that say nothing about a role on their own; never suggested as title words.
STOPWORDS = {"a", "an", "and", "at", "for", "in", "of", "on", "or", "the", "to", "with", "i", "ii", "iii", "iv", "v",
             "sr", "jr", "new", "team", "remote", "hybrid", "onsite", "contract", "full", "time", "part", "us", "usa"}


def filtered_jobs(conn, filters: Filters, scope: str) -> list[dict]:
    """Unscored jobs from the latest run that the filters drop, with the reason and, for an excluded title, the word.
    scope "run": jobs first seen in that run; "open": every job that run listed."""
    column = "last_seen" if scope == "open" else "first_seen"
    reject, dropped = build_filter(filters), []
    for r in conn.execute(f"SELECT rowid AS id, ats, slug, job_id, company, title, location, url, first_seen FROM jobs"
                          f" WHERE status IS NULL AND {column} = ?", (last_run_start(conn),)):
        # What the filters read, and nothing more: this loop can see hundreds of thousands of jobs.
        job = SimpleNamespace(title=r["title"], location=r["location"], remote="remote" in r["location"].lower())
        if reason := reject(job):
            word = first_match(filters.title_exclude, r["title"]).lower() if reason == "excluded title" else ""
            dropped.append({**dict(r), "job": job, "reason": reason, "word": word})
    return dropped


def filtered_summary(conn, filters: Filters, scope: str, rows: int = 400) -> dict:
    """What the Filtered out page shows: the counts and suggestions, and the first dropped jobs."""
    dropped = filtered_jobs(conn, filters, scope)
    return {"total": len(dropped), "dropped": [{k: v for k, v in d.items() if k != "job"} for d in dropped[:rows]],
            "reasons": Counter(d["reason"] for d in dropped), "words": Counter(d["word"] for d in dropped if d["word"]),
            "titles": title_suggestions(dropped, filters), "places": place_suggestions(dropped)}


def _grams(text: str, sizes=(1, 2)) -> set[str]:
    words = re.findall(r"[a-z0-9+#]+(?:[./-][a-z0-9+#]+)*", text.lower())
    return {" ".join(words[i:i + n]) for n in sizes for i in range(len(words) - n + 1)
            if words[i] not in STOPWORDS and words[i + n - 1] not in STOPWORDS and not words[i].isdigit()}


def title_suggestions(dropped: list[dict], filters: Filters, limit: int = 14) -> list[dict]:
    """Words and two-word phrases common in titles the include list missed, with how many jobs each would let through
    (still subject to the excluded words and places)."""
    titles = [d for d in dropped if d["reason"] == "title"]
    lowered = [d["title"].lower() for d in titles]
    counts = Counter(g for title in lowered for g in _grams(title))
    known = {t.lower() for t in filters.title_include + filters.title_exclude}
    out = []
    for phrase, n in counts.most_common(200):
        if phrase in known or first_match(filters.title_exclude, phrase):
            continue
        reject = build_filter(filters.model_copy(update={"title_include": filters.title_include + [phrase]}))
        passing = sum(1 for d, title in zip(titles, lowered)  # the plain check rules out nearly every title, cheaply
                      if phrase in title and first_match([phrase], d["title"]) and reject(d["job"]) is None)
        if passing:
            out.append({"phrase": phrase, "titles": n, "passing": passing})
        if len(out) == limit:
            break
    return out


def place_suggestions(dropped: list[dict], limit: int = 10) -> list[dict]:
    """Places named in the locations of jobs dropped for their location (not two-letter codes, which are ambiguous)."""
    counts = Counter(p for d in dropped if d["reason"] == "location"
                     for p in {s.strip().lower() for s in re.split(r"[;,|/()]", d["location"]) if len(s.strip()) > 2})
    return [{"place": p, "jobs": n} for p, n in counts.most_common(limit) if not p.isdigit()]


def greeting() -> str:
    hour = datetime.now().hour
    return "Good morning" if 5 <= hour < 12 else "Good afternoon" if 12 <= hour < 18 else "Good evening"


# --- app -----------------------------------------------------------------------------------------------------------

def create_app(config_path: str | Path, *, allowed_hosts: set[str] | None = LOCAL_HOSTS, token: str | None = None) -> FastAPI:
    """`allowed_hosts=None` accepts any Host header (only when the user chose to listen beyond this computer)."""
    config_path = Path(config_path).resolve()
    app = FastAPI(title="Shortlist", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters.update(fromiso=lambda s: (s or "")[:16].replace("T", " "), ago=ago, hue=hue,
                                 initials=initials, band=band, compact=compact, until=until, usd=usd, took=took)
    token = token or secrets.token_urlsafe(24)
    activity = Activity(config_path)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if allowed_hosts is not None and (request.url.hostname or "") not in allowed_hosts:
            return PlainTextResponse("This app only answers requests addressed to localhost.", status_code=403)
        if request.method not in ("GET", "HEAD") and request.headers.get("x-shortlist-token") != token:
            return PlainTextResponse("Missing or wrong token; reload the page.", status_code=403)
        return await call_next(request)

    loaded: dict = {}

    def cfg() -> Config:
        # A page asks for the config several times, and parsing big packs takes a noticeable moment.
        info = config_path.stat()
        if loaded.get("stamp") != (info.st_mtime_ns, info.st_size):
            loaded.update(stamp=(info.st_mtime_ns, info.st_size), config=load_config(config_path))
        return loaded["config"]

    remembered: dict = {}

    def once(key: tuple, compute):
        """For results that need a walk over every job and only change when a run finishes or the filters change."""
        if key not in remembered:
            if len(remembered) >= 8:
                remembered.clear()
            remembered[key] = compute()
        return remembered[key]

    def run_elsewhere() -> bool:
        """A run this app didn't start is in progress: the scheduled task's, or one from a terminal."""
        return not activity.running and db.run_in_progress(cfg().db_path)

    def elsewhere() -> dict:
        """The run this app didn't start, as it described itself when it took the run lock: what it is and the end of
        its log. A run started by an earlier session of this app logs to its own file in logs/; the scheduled task's
        logs to shortlist.log; one from a terminal without --log-file prints there, so it has no log to show."""
        about = db.run_holder(cfg().db_path)
        path = Path(about["log"]) if about.get("log") else None
        if not about:  # an older version holds the lock, or it couldn't say: the scheduled task's log is the best guess
            path = config_path.parent / "shortlist.log"
        return {"label": about.get("command") or "run", "started_at": about.get("started_at"), "pid": about.get("pid"),
                "log": tail_file(path) if path else "", "has_log": bool(path and path.exists()),
                "terminal": bool(about) and not about.get("log")}

    def start_task(label: str, args: list[str]) -> None:
        if run_elsewhere():
            raise HTTPException(409, "A run is already in progress, probably the scheduled one. Follow it on the Runs "
                                     "page and try again when it finishes.")
        if not activity.start(label, args):
            raise HTTPException(409, "Something is already running; wait for it to finish")

    def conn():
        return db.connect(cfg().db_path)

    def page(request: Request, name: str, **context) -> HTMLResponse:
        if "nav" in context:  # full pages carry the sidebar's badges
            context["counts"] = nav_counts(conn(), cfg().min_score)
        return templates.TemplateResponse(request, name, {"token": token, "activity": activity, "stages": db.STAGES,
                                                          "group_labels": GROUP_LABELS, "fields": FIELDS,
                                                          "stage_groups": STAGES,
                                                          "stage_labels": STAGE_LABELS, "run_elsewhere": run_elsewhere(),
                                                          "elsewhere": elsewhere, **context})

    @app.get("/")
    def home(request: Request):
        config = cfg()
        c = conn()
        return page(request, "overview.html", nav="overview", min_score=config.min_score, greeting=greeting(),
                    schedule=config.schedule, **overview(c, config.min_score))

    @app.get("/matches")
    def matches(request: Request):
        c = conn()
        sources = [r[0] for r in c.execute("SELECT DISTINCT ats FROM jobs INDEXED BY jobs_scored"
                                           " WHERE status = 'scored' ORDER BY ats")]
        stats = dict(c.execute(
            f"SELECT count(*) AS scored, sum(j.score >= ? AND NOT {db.CLOSED}) AS strong, sum(j.first_seen >= ?) AS since_run,"
            f" sum({db.CLOSED}) AS closed" + JOINED + "j.status = 'scored'", (cfg().min_score, last_run_start(c))).fetchone())
        dropped = c.execute("SELECT count(*) FROM jobs WHERE status IS NULL AND first_seen = ?",
                            (last_run_start(c),)).fetchone()[0]
        return page(request, "matches.html", nav="matches", sources=sources, stats=stats, min_score=cfg().min_score,
                    dropped=dropped, group_tally=group_counts(c, min_score=cfg().min_score), level="", field="")

    @app.get("/matches/rows")
    def matches_rows(request: Request, q: str = "", min_score: int = 0, stage: str = "active", company: str = "",
                     source: str = "", remote: str = "", days: int = 0, sort: str = "score", closed: str = "",
                     level: str = "", field: str = "", offset: int = 0):
        c = conn()
        filters = dict(q=q, min_score=min_score, stage=stage, company=company, source=source, remote=bool(remote),
                       days=days, closed=bool(closed))
        rows, total = search_jobs(c, level=level, field=field, sort=sort, offset=max(0, offset), **filters)
        queue = db.queue_statuses(c)
        for row in rows:
            row["queue"] = queue.get(row["id"], "")
        counts = group_counts(c, level=level, field=field, **filters) if offset == 0 else None
        return page(request, "_match_rows.html", rows=rows, total=total, offset=offset, page_size=PAGE_SIZE,
                    since=last_run_start(c), group_tally=counts, level=level, field=field)

    @app.get("/jobs/{job_id}")
    def job_detail(request: Request, job_id: int):
        c = conn()
        row = db.job_row(c, job_id)
        if row is None:
            raise HTTPException(404)
        closed = c.execute(f"SELECT {db.CLOSED} FROM jobs j JOIN {db.BOARD_SEEN} b USING (ats, slug) WHERE j.rowid = ?",
                           (job_id,)).fetchone()[0]
        return page(request, "_job.html", job={**_with_result(dict(row)), "closed": closed})

    @app.post("/jobs/{job_id}/track")
    def track(job_id: int, stage: str | None = Form(None), notes: str | None = Form(None),
              feedback: int | None = Form(None)):
        try:
            db.set_tracking(conn(), job_id, _now(), stage=stage, notes=notes, feedback=feedback)
        except KeyError:
            raise HTTPException(404) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        if stage is None and feedback is None:  # a note: saved quietly, without redrawing the list being typed next to
            events = {"notesSaved": None}
        else:
            message = f"Moved to {STAGE_LABELS[stage]}" if stage else \
                {1: "Marked as a good fit", -1: "Marked as a poor fit"}.get(feedback, "Fit rating cleared")
            events = {"jobChanged": None, "toast": message}
        return Response(status_code=204, headers={"HX-Trigger": json.dumps(events)})

    @app.get("/questions")
    def questions(request: Request):
        config = cfg()
        return page(request, "questions.html", nav="questions", jobs=question_groups(conn()), mode=config.apply.mode)

    @app.post("/questions/{question_id}")
    def answer_question(question_id: int, answer: str = Form(""), reuse: str = Form("")):
        if not answer.strip():
            raise HTTPException(400, "Write an answer first")
        db.answer_question(conn(), question_id, answer.strip(), bool(reuse), _now())
        return Response(status_code=204, headers={"HX-Trigger": json.dumps({"questionsChanged": None,
                                                                             "toast": "Answer confirmed"})})

    @app.post("/apply")
    def start_apply(job: str = Form(...)):
        """Apply to a stored job (its number) or a link, as the `apply` command does: in review mode a browser window
        opens with the form filled, for you to send."""
        if not (job.isdigit() or job.startswith(("https://", "http://"))):
            raise HTTPException(400, "unknown job")
        start_task("apply", ["apply", job])
        return Response(status_code=204, headers={"HX-Trigger": json.dumps(
            {"toast": "Applying: a browser window opens with the form" if cfg().apply.mode == "review"
             else "Applying in the background; see Runs"})})

    @app.get("/queue")
    def queue(request: Request):
        rows = [dict(r) for r in db.queue_rows(conn())]
        waiting = sum(db.queue_waiting(r) for r in rows)  # what "Start" would work through
        return page(request, "queue.html", nav="queue", rows=rows, waiting=waiting, mode=cfg().apply.mode,
                    expected=expected_usage(conn()).get("apply"),
                    applying=activity.running and activity.label.startswith("apply"))

    @app.post("/queue/add")
    def queue_add(ids: list[int] = Form(...)):
        added = db.queue_add(conn(), ids, _now())
        message = (f"{added} job{'s' if added != 1 else ''} in the apply queue" if added
                   else "Nothing added: already applied to")
        return Response(status_code=204, headers={"HX-Trigger": json.dumps(
            {"jobChanged": None, "queueChanged": None, "toast": message})})

    @app.post("/queue/remove")
    def queue_remove(job: int | None = Form(None)):
        """Take one job out of the queue; without a job, every one that was applied to."""
        db.queue_remove(conn(), job)
        return Response(status_code=204, headers={"HX-Trigger": json.dumps({"jobChanged": None, "queueChanged": None})})

    @app.post("/queue/start")
    def queue_start(mode: str = Form(...)):
        """Work through the queue as `apply --queued` does, in a browser window on this computer."""
        if mode not in ("review", "auto"):
            raise HTTPException(400, "unknown mode")
        start_task("apply queue", ["apply", "--queued", "--mode", mode])
        return Response(status_code=204, headers={"HX-Refresh": "true"})  # the page then follows it, with its log

    @app.get("/tracker")
    def tracker(request: Request):
        rows = [_with_result(dict(r)) for r in conn().execute(
            "SELECT j.rowid AS id, j.company, j.title, j.location, j.url, j.score, j.result, j.last_seen, t.stage,"
            f" t.applied_at, t.notes, t.updated_at, {db.CLOSED} AS closed FROM tracking t JOIN jobs j USING (ats, slug, job_id)"
            f" JOIN {db.BOARD_SEEN} b USING (ats, slug) WHERE t.stage != 'new' ORDER BY t.updated_at DESC")]
        columns = {s: [r for r in rows if r["stage"] == s] for s in VISIBLE_STAGES}
        return page(request, "tracker.html", nav="tracker", columns=columns)

    @app.get("/tracker.csv")
    def tracker_csv():
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["company", "title", "location", "score", "stage", "applied_at", "notes", "url"])
        for r in conn().execute("SELECT j.company, j.title, j.location, j.score, t.stage, t.applied_at, t.notes, j.url"
                                " FROM tracking t JOIN jobs j USING (ats, slug, job_id) WHERE t.stage != 'new'"
                                " ORDER BY t.stage, j.company"):
            writer.writerow(list(r))
        return Response(out.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="shortlist-applications.csv"'})

    @app.get("/sources")
    def sources(request: Request):
        c, config = conn(), cfg()
        stored = db.sites(c)
        sites = [{"name": p.name, "url": p.url, "row": stored.get(p.url)} for p in config.career_pages]
        boards = once(("boards", last_run_start(c)), lambda: board_health(c))
        site_status = {s: sum(1 for x in sites if (x["row"]["status"] if x["row"] else "pending") == s)
                       for s in ("board", "recipe", "unsupported", "pending")}
        return page(request, "sources.html", nav="sources", sites=sites, boards=boards, site_status=site_status,
                    empty_boards=sum(1 for b in boards if not b["seen_last_run"]),
                    listings=config.github_listings, html_boards=config.html_boards)

    @app.post("/sources/career-pages")
    def add_page(name: str = Form(...), url: str = Form(...)):
        name, url = name.strip(), url.strip()
        if not name or not re.match(r"https?://", url):
            raise HTTPException(400, "Give a company name and a careers page URL starting with http(s)://")
        if any(p.url == url for p in cfg().career_pages):
            raise HTTPException(400, "That careers page is already in the config")
        write_config(config_path, add_career_page(config_path.read_text(encoding="utf-8"), name, url))
        activity.start(f"discover {name}", ["discover", "--site", name])
        return Response(status_code=204, headers={"HX-Redirect": "/runs"})

    @app.post("/sources/rediscover")
    def rediscover(name: str = Form(...)):
        start_task(f"discover {name}", ["discover", "--site", name])
        return Response(status_code=204, headers={"HX-Redirect": "/runs"})

    @app.post("/sources/forget")
    def forget(name: str = Form(...)):
        db.forget_site(conn(), name)
        return Response(status_code=204, headers={"HX-Refresh": "true"})

    @app.get("/runs")
    def runs(request: Request):
        history = [dict(r) for r in db.recent_runs(conn())]
        for r in history:
            took = r.get("finished_at") and datetime.fromisoformat(r["finished_at"]) - datetime.fromisoformat(r["started_at"])
            r["minutes"] = round(took.total_seconds() / 60, 1) if took else None
        return page(request, "runs.html", nav="runs", runs=history, chart=history[:20][::-1])

    @app.post("/runs")
    def start_run(kind: str = Form(...)):
        args = {"dry": ["run", "--dry-run"], "real": ["run"], "discover": ["discover"]}.get(kind)
        if args is None:
            raise HTTPException(400, "unknown kind")
        start_task({"dry": "dry run", "real": "run", "discover": "discovery"}[kind], args)
        return Response(status_code=204, headers={"HX-Refresh": "true"})

    @app.get("/activity")
    def activity_panel(request: Request):
        return page(request, "_activity.html")

    @app.get("/usage")
    def usage_page(request: Request, days: int = 7):
        config, c = cfg(), conn()
        days = days if days in dict(USAGE_PERIODS) else 7
        waiting = sum(db.queue_waiting(r) for r in db.queue_rows(c))
        return page(request, "usage.html", nav="usage", days=days, periods=USAGE_PERIODS, task_labels=TASK_LABELS,
                    limit_labels=LIMIT_LABELS, scoring=config.scoring, expected=expected_usage(c),
                    cap=config.scoring.max_jobs_per_run, queue_waiting=waiting, expect_days=EXPECT_FROM_DAYS,
                    **usage(c, days))

    @app.post("/usage/check")
    def usage_check():
        """One small model call: the claude CLI says where the limits stand with every answer, and only then."""
        config = cfg()
        try:
            ask(CHECK_PROMPT, CHECK_SCHEMA, config.scoring, "check", db_path=config.db_path)
        except Exception as e:
            raise HTTPException(502, f"The model call failed: {_describe(e)}")
        return Response(status_code=204, headers={"HX-Refresh": "true"})

    def resume_text(config: Config) -> str:
        path = Path(config.resume_path)
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def rescore_count(config: Config, from_score: int, scope: str) -> int:
        current = fingerprint(resume_text(config), config.preferences, config.scoring.instructions or INSTRUCTIONS)
        return len(db.rescore_candidates(conn(), from_score, current if scope == "outdated" else None))

    @app.get("/settings")
    def settings(request: Request, saved: str = ""):
        config, c = cfg(), conn()
        resume = resume_text(config)
        secrets_needed = [name for channel in config.notify for name in REQUIRED_ENV[channel]]
        if needs_key(config.scoring):
            secrets_needed.insert(0, KEY_ENV[config.scoring.backend])
        rated = db.feedback_examples(c, config.min_score, limit=10_000)
        instructions = config.scoring.instructions or INSTRUCTIONS
        # The whole prompt for one job, with the job itself left as a placeholder.
        example = Job(ats="board", slug="company", job_id="123", company="Company", title="Job title", location="City",
                      remote=False, url="", description="The job's description, up to 8,000 characters.")
        feedback = db.feedback_examples(c, config.min_score, config.scoring.feedback_examples) \
            if config.scoring.feedback_examples else []
        from_score = max(0, config.min_score - 15)
        return page(request, "settings.html", nav="settings", config=config, saved=saved, resume=resume,
                    packs=available_packs(), channels=list(LIMITS), backends=list(BACKENDS),
                    secrets={name: bool(os.environ.get(name)) for name in secrets_needed},
                    rated=len(rated), agree=sum(not e["disagrees"] for e in rated),
                    instructions=instructions, custom_prompt=bool(config.scoring.instructions),
                    full_prompt=build_prompt([example], resume, config.preferences, feedback, instructions),
                    from_score=from_score, scope="outdated", count=rescore_count(config, from_score, "outdated"),
                    expected=expected_usage(c).get("rescore"))

    @app.post("/settings/prompt")
    def save_prompt(instructions: str = Form(""), restore: str = Form("")):
        config, text = cfg(), config_path.read_text(encoding="utf-8")
        scoring = dict((yaml.safe_load(text) or {}).get("scoring") or {})
        instructions = "\n".join(line.rstrip() for line in instructions.replace("\r\n", "\n").strip().splitlines())
        if restore or instructions == INSTRUCTIONS:
            instructions = ""  # the built-in prompt, so later versions of it apply too
        if instructions != config.scoring.instructions.strip():
            scoring.pop("instructions", None)
            scoring.update({"instructions": instructions + "\n"} if instructions else {})
            write_config(config_path, replace_sections(text, {"scoring": scoring}))
        return Response(status_code=204, headers={"HX-Redirect": "/settings?saved=" + quote("scoring prompt") + "#prompt"})

    @app.get("/rescore/count")
    def rescore_estimate(request: Request, from_score: int = 0, scope: str = "outdated"):
        return page(request, "_rescore_count.html", count=rescore_count(cfg(), from_score, scope),
                    from_score=from_score, scope=scope, expected=expected_usage(conn()).get("rescore"))

    @app.post("/rescore")
    def start_rescore(from_score: int = Form(...), scope: str = Form("outdated")):
        if not rescore_count(cfg(), from_score, scope):
            raise HTTPException(400, "No open job to re-score with these choices")
        args = ["rescore", "--from", str(from_score)] + (["--all"] if scope == "all" else [])
        start_task("re-score", args)
        return Response(status_code=204, headers={"HX-Redirect": "/runs"})

    @app.get("/filtered")
    def filtered(request: Request, scope: str = "run", added: str = "", removed: str = "", passing: int = 0):
        config, c = cfg(), conn()
        last_run = last_run_start(c)
        summary = once(("filtered", scope, last_run, config.filters.model_dump_json()),
                       lambda: filtered_summary(c, config.filters, scope))
        return page(request, "filtered.html", nav="filtered", scope=scope, added=added, removed=removed, passing=passing,
                    last_run=last_run, cap=config.scoring.max_jobs_per_run, **summary)

    def change_filter(field: str, term: str, add: bool, scope: str) -> Response:
        if field not in ("title_include", "title_exclude", "locations"):
            raise HTTPException(400, "unknown filter")
        config, text = cfg(), config_path.read_text(encoding="utf-8")
        terms = list(getattr(config.filters, field))
        before = filtered_jobs(conn(), config.filters, "open")
        terms = [*terms, term] if add and term.lower() not in map(str.lower, terms) else \
            [t for t in terms if t.lower() != term.lower()]
        filters = config.filters.model_copy(update={field: terms})
        write_config(config_path, replace_sections(text, {"filters": filters.model_dump()}))
        reject = build_filter(filters)
        passing = sum(1 for d in before if reject(d["job"]) is None)
        return Response(status_code=204, headers={"HX-Redirect": f"/filtered?scope={scope}&{'added' if add else 'removed'}="
                                                                 f"{quote(term)}&passing={passing}"})

    @app.post("/filters/add")
    def filters_add(field: str = Form(...), term: str = Form(...), scope: str = Form("run")):
        return change_filter(field, term.strip(), True, scope)

    @app.post("/filters/remove")
    def filters_remove(field: str = Form(...), term: str = Form(...), scope: str = Form("run")):
        return change_filter(field, term.strip(), False, scope)

    @app.post("/settings")
    def save_settings(min_score: int = Form(...), title_include: str = Form(""), title_exclude: str = Form(""),
                      locations: str = Form(""), allow_remote: str = Form(""), preferences: str = Form(""),
                      max_runs_per_day: int = Form(...), min_hours_between_runs: float = Form(...),
                      backend: str = Form(""), model: str = Form(""),
                      notify: list[str] = Form([]), packs: list[str] = Form([])):
        config, text = cfg(), config_path.read_text(encoding="utf-8")
        raw = yaml.safe_load(text) or {}
        values = {
            "min_score": min_score,
            "filters": {"title_include": _terms(title_include), "title_exclude": _terms(title_exclude),
                        "locations": _terms(locations), "allow_remote": bool(allow_remote)},
            "preferences": preferences.strip().replace("\r\n", "\n") + "\n",
            "schedule": {**config.schedule.model_dump(), "max_runs_per_day": max_runs_per_day,
                         "min_hours_between_runs": min_hours_between_runs},
        }
        scoring, model = dict(raw.get("scoring") or {}), model.strip()
        if backend and backend != config.scoring.backend:
            scoring["backend"] = backend
            scoring.pop("model", None)  # another backend's model name means nothing to the new one...
            model = "" if model == config.scoring.model else model  # ...unless one was typed for it
        if model and model != config.scoring.model:
            scoring["model"] = model
        values.update(scoring=scoring, notify=notify, packs=packs)
        # Only changed sections are rewritten; the rest stay as written, comments included.
        defaults = {"scoring": {}, "notify": [], "packs": []}
        values = {key: value for key, value in values.items() if value != raw.get(key, defaults.get(key))}
        try:
            write_config(config_path, replace_sections(text, values))
        except Exception as e:  # invalid values: say what, change nothing
            raise HTTPException(400, f"Not saved: {e}") from None
        return Response(status_code=204, headers={"HX-Redirect": "/settings?saved=settings"})

    @app.post("/settings/resume")
    def save_resume(resume: str = Form(...)):
        Path(cfg().resume_path).write_text(resume.replace("\r\n", "\n"), encoding="utf-8", newline="\n")
        return Response(status_code=204, headers={"HX-Redirect": "/settings?saved=resume"})

    return app


def serve(config_path: str, *, host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> int:
    import uvicorn

    local = host in LOCAL_HOSTS
    if not local:
        log.warning("listening on %s: other devices on your network can open this app, and it has no login", host)
    app = create_app(config_path, allowed_hosts=LOCAL_HOSTS if local else None)
    url = f"http://{'127.0.0.1' if not local else host}:{port}/"
    print(f"Shortlist is running at {url}  (Ctrl+C to stop)")
    if open_browser:
        threading.Timer(1.0, webbrowser.open, [url]).start()
    uvicorn.run(app, host=host, port=port, log_level="warning")
    return 0
