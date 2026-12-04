import json
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

with warnings.catch_warnings():  # starlette's TestClient warns about its httpx dependency; not ours to fix
    warnings.simplefilter("ignore")
    from fastapi.testclient import TestClient

from shortlist import db, scoring, web
from shortlist.fetchers import Job

CONFIG = """# my settings
companies:
  - greenhouse:acme          # Acme Robotics
  - lever:globex             # Globex

career_pages:
  - {name: "Initech", url: "https://initech.example/careers"}
  # - {name: "Hooli", url: "https://hooli.example/jobs"}  # 403 when checked

filters:
  title_include: [engineer, scientist]   # keep these
  title_exclude: [intern]
  locations: [new york, remote]
  allow_remote: true

preferences: |
  Research roles on ranking.

schedule:
  max_runs_per_day: 2
  min_hours_between_runs: 6

min_score: 70
db_path: shortlist.db
resume_path: resume.md
"""
TOKEN = {"X-Shortlist-Token": "test-token"}


def job(job_id, title, company="Acme Robotics", location="New York", description=""):
    return Job(ats="greenhouse", slug="acme", job_id=job_id, company=company, title=title, location=location,
               remote=False, url=f"https://acme.example/jobs/{job_id}", description=description)


@pytest.fixture
def app(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text(CONFIG, encoding="utf-8")
    (tmp_path / "resume.md").write_text("# Resume\nRanking research.", encoding="utf-8")
    conn = db.connect(str(tmp_path / "shortlist.db"))
    strong = job("1", "ML Engineer, Ranking", description="Build ranking models.")
    weak = job("2", "Data Scientist, Payments", company="Globex", location="Remote")
    db.upsert_jobs(conn, [strong, weak, job("3", "Account Executive")], "2026-10-20T10:00:00+00:00")
    db.save_result(conn, strong, json.dumps({"job_id": strong.key, "score": 88, "matched_skills": ["ranking"],
                                             "missing_skills": ["Go"], "dealbreakers": [],
                                             "one_line_reason": "Ranking research fit."}), 88, "2026-10-20T10:05:00+00:00")
    db.save_result(conn, weak, json.dumps({"job_id": weak.key, "score": 55, "matched_skills": [], "missing_skills": [],
                                           "dealbreakers": ["no sponsorship"], "one_line_reason": "Payments analytics."}),
                   55, "2026-10-20T10:05:00+00:00")
    db.record_run(conn, "2026-10-20T10:00:00+00:00", 3, 0, stats={"first_seen": 3, "scored": 2, "matches": 1, "sent": 1},
                  finished_at="2026-10-20T10:06:00+00:00")
    started = []
    monkeypatch.setattr(web.Activity, "start", lambda self, label, args: started.append((label, args)) or True)
    client = TestClient(web.create_app(tmp_path / "config.yaml", allowed_hosts={"testserver"}, token="test-token"))
    ids = {r["title"]: r["rowid"] for r in conn.execute("SELECT rowid, title FROM jobs")}
    return client, tmp_path, ids, started


def test_every_page_renders(app):
    client, *_ = app
    for path in ("/", "/matches", "/tracker", "/sources", "/runs", "/usage", "/settings", "/activity"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert "Shortlist" in response.text or path == "/activity"
    assert "2 jobs scored" in client.get("/matches").text
    overview = client.get("/").text
    assert "1 strong match waiting for you" in overview and "ML Engineer, Ranking" in overview  # the 88; 55 is below 70
    assert 'class="count"' in overview  # the sidebar badge for waiting matches


def test_matches_search_and_filters(app):
    client, *_ = app
    rows = client.get("/matches/rows").text
    assert rows.index("ML Engineer, Ranking") < rows.index("Data Scientist, Payments")
    assert "Account Executive" not in rows  # never scored
    assert "Data Scientist" not in client.get("/matches/rows", params={"min_score": 60}).text
    assert "ML Engineer" not in client.get("/matches/rows", params={"q": "payments"}).text
    assert "ML Engineer" not in client.get("/matches/rows", params={"remote": "1"}).text


def test_changes_need_the_token_and_a_local_host(app):
    client, _, ids, _ = app
    assert client.post(f"/jobs/{ids['ML Engineer, Ranking']}/track", data={"stage": "saved"}).status_code == 403
    assert client.get("/matches", headers={"Host": "evil.example"}).status_code == 403


def test_tracking_stage_notes_feedback_and_export(app):
    client, tmp_path, ids, _ = app
    job_id = ids["ML Engineer, Ranking"]
    response = client.post(f"/jobs/{job_id}/track", data={"stage": "applied"}, headers=TOKEN)
    assert response.status_code == 204
    assert json.loads(response.headers["HX-Trigger"]) == {"jobChanged": None, "toast": "Moved to Applied"}
    note = client.post(f"/jobs/{job_id}/track", data={"notes": "Referral from Sam"}, headers=TOKEN)
    assert json.loads(note.headers["HX-Trigger"]) == {"notesSaved": None}  # no list redraw while typing
    client.post(f"/jobs/{job_id}/track", data={"feedback": "1"}, headers=TOKEN)
    row = db.job_row(db.connect(str(tmp_path / "shortlist.db")), job_id)
    assert (row["stage"], row["notes"], row["feedback"]) == ("applied", "Referral from Sam", 1) and row["applied_at"]
    assert client.post(f"/jobs/{job_id}/track", data={"stage": "hired!"}, headers=TOKEN).status_code == 400
    tracker = client.get("/tracker").text
    assert "ML Engineer, Ranking" in tracker and "Referral from Sam" in tracker
    csv_text = client.get("/tracker.csv").text
    assert "ML Engineer, Ranking" in csv_text and "applied" in csv_text
    assert "ML Engineer" not in client.get("/matches/rows", params={"stage": "saved"}).text


def test_job_detail_panel(app):
    client, _, ids, _ = app
    detail = client.get(f"/jobs/{ids['ML Engineer, Ranking']}").text
    assert "Ranking research fit." in detail and "Build ranking models." in detail and "chip ok" in detail
    assert "no sponsorship" in client.get(f"/jobs/{ids['Data Scientist, Payments']}").text
    assert client.get("/jobs/9999").status_code == 404


def test_settings_rewrite_only_their_sections(app):
    client, tmp_path, *_ = app
    form = {"min_score": "75", "title_include": "engineer, researcher\nscientist", "title_exclude": "intern",
            "locations": "new york, london", "allow_remote": "", "preferences": "Applied research.\nNo managers.",
            "max_runs_per_day": "3", "min_hours_between_runs": "4"}
    response = client.post("/settings", data=form, headers=TOKEN)
    assert response.status_code == 204 and response.headers["HX-Redirect"] == "/settings?saved=settings"
    text = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    saved = yaml.safe_load(text)
    assert saved["min_score"] == 75 and saved["filters"]["title_include"] == ["engineer", "researcher", "scientist"]
    assert saved["filters"]["allow_remote"] is False and saved["schedule"]["max_runs_per_day"] == 3
    assert saved["preferences"] == "Applied research.\nNo managers.\n"
    assert "# Acme Robotics" in text and "# my settings" in text  # untouched sections keep their comments
    assert (tmp_path / "config.yaml.bak").read_text(encoding="utf-8") == CONFIG
    bad = client.post("/settings", data={**form, "min_score": "500"}, headers=TOKEN)
    assert bad.status_code == 400 and (tmp_path / "config.yaml").read_text(encoding="utf-8") == text


def test_resume_is_saved(app):
    client, tmp_path, *_ = app
    client.post("/settings/resume", data={"resume": "# New resume\r\nRecsys."}, headers=TOKEN)
    assert (tmp_path / "resume.md").read_text(encoding="utf-8") == "# New resume\nRecsys."


def test_adding_a_careers_page_writes_the_config_and_starts_discovery(app):
    client, tmp_path, _, started = app
    response = client.post("/sources/career-pages", data={"name": "Umbrella AI", "url": "https://umbrella.example/jobs"},
                           headers=TOKEN)
    assert response.status_code == 204 and response.headers["HX-Redirect"] == "/runs"
    pages = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))["career_pages"]
    assert pages[-1] == {"name": "Umbrella AI", "url": "https://umbrella.example/jobs"} and len(pages) == 2
    assert started == [("discover Umbrella AI", ["discover", "--site", "Umbrella AI"])]
    again = client.post("/sources/career-pages", data={"name": "Umbrella", "url": "https://umbrella.example/jobs"},
                        headers=TOKEN)
    assert again.status_code == 400
    assert "Initech" in client.get("/sources").text and "greenhouse:acme" in client.get("/sources").text


def test_run_buttons_and_history(app):
    client, _, _, started = app
    assert "6.0" in client.get("/runs").text  # minutes of the recorded run
    assert client.post("/runs", data={"kind": "dry"}, headers=TOKEN).status_code == 204
    assert client.post("/runs", data={"kind": "explode"}, headers=TOKEN).status_code == 400
    assert started == [("dry run", ["run", "--dry-run"])]


def test_config_text_helpers_keep_comments():
    text = web.replace_sections(CONFIG, {"min_score": 80})
    assert "min_score: 80" in text and "# Acme Robotics" in text and "# keep these" in text
    added = web.add_career_page(CONFIG, "Umbrella", "https://u.example")
    lines = added.splitlines()
    assert lines.index('  - {name: "Umbrella", url: "https://u.example"}') == lines.index(
        '  - {name: "Initech", url: "https://initech.example/careers"}') + 1  # before the commented-out entry
    assert yaml.safe_load(added)["career_pages"][-1]["name"] == "Umbrella"


def test_settings_switch_backend_channels_and_packs_and_leave_the_rest_alone(app, monkeypatch):
    client, tmp_path, *_ = app
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    page = client.get("/settings").text
    assert "consumer-tech" in page and 'value="telegram"' in page and 'value="claude_cli" selected' in page
    unchanged = {"min_score": "70", "title_include": "engineer, scientist", "title_exclude": "intern",
                 "locations": "new york, remote", "allow_remote": "1", "preferences": "Research roles on ranking.",
                 "max_runs_per_day": "2", "min_hours_between_runs": "6"}
    response = client.post("/settings", headers=TOKEN, data={
        **unchanged, "backend": "anthropic_api", "model": "sonnet",  # "sonnet" was claude_cli's
        "notify": ["telegram"], "packs": ["new-grad"]})
    assert response.status_code == 204
    text = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    saved = yaml.safe_load(text)
    assert saved["scoring"] == {"backend": "anthropic_api"}  # the new backend's default model, not claude_cli's
    assert saved["notify"] == ["telegram"] and saved["packs"] == ["new-grad"]
    assert "# keep these" in text  # unchanged filters keep their comments
    page = client.get("/settings").text
    assert "claude-opus-5-5" in page and "ANTHROPIC_API_KEY: missing" in page and "TELEGRAM_CHAT_ID: missing" in page


def test_matches_page_in_pages_of_fifty(app):
    client, tmp_path, *_ = app
    conn = db.connect(str(tmp_path / "shortlist.db"))
    extra = [job(f"x{n}", f"Research Engineer {n}") for n in range(60)]
    db.upsert_jobs(conn, extra, "2026-10-20T10:00:00+00:00")  # the same read of the board as the others
    for j in extra:
        db.save_result(conn, j, json.dumps({"job_id": j.key, "score": 75, "matched_skills": [], "missing_skills": [],
                                            "dealbreakers": [], "one_line_reason": "Fine."}), 75, "2026-10-21T10:05:00+00:00")
    first = client.get("/matches/rows").text
    assert "62</b> jobs" in first and first.count('class="match"') == 50 and "Show 12 more" in first
    rest = client.get("/matches/rows", params={"offset": 50}).text
    assert rest.count('class="match"') == 12 and "Show" not in rest and "jobs</span>" not in rest


def test_template_helpers():
    now = datetime.now(timezone.utc)
    assert web.ago((now - timedelta(seconds=30)).isoformat()) == "just now"
    assert web.ago((now - timedelta(hours=3, minutes=5)).isoformat()) == "3h ago"
    assert web.ago((now - timedelta(days=2)).isoformat()) == "2d ago"
    assert web.ago("2025-03-04T10:00:00+00:00") == "Mar 4" and web.ago(None) == ""
    assert (web.initials("Hugging Face"), web.initials("x.ai"), web.initials("")) == ("HF", "XA", "?")
    assert web.hue("Meta") == web.hue("meta") and 0 <= web.hue("Meta") < 360
    assert [web.band(s) for s in (None, 30, 55, 72, 90)] == ["none", "low", "fair", "good", "top"]


def test_filtered_out_page_explains_drops_and_lets_words_through(app):
    client, tmp_path, *_ = app
    conn = db.connect(str(tmp_path / "shortlist.db"))
    db.upsert_jobs(conn, [job("4", "ML Engineer Intern"), job("5", "Data Engineer", location="Tokyo")],
                   "2026-10-20T10:00:00+00:00")  # first seen in the recorded run, like "Account Executive"
    page = client.get("/filtered").text
    assert "Account Executive" in page and "no title word" in page and "excluded: intern" in page
    assert "Add to titles" in page and "account executive" in page and "tokyo" in page
    response = client.post("/filters/add", data={"field": "title_include", "term": "account executive", "scope": "run"},
                           headers=TOKEN)
    assert response.status_code == 204 and "passing=1" in response.headers["HX-Redirect"]
    filters = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))["filters"]
    assert filters["title_include"] == ["engineer", "scientist", "account executive"]
    client.post("/filters/remove", data={"field": "title_exclude", "term": "intern"}, headers=TOKEN)
    assert yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))["filters"]["title_exclude"] == []
    assert client.post("/filters/add", data={"field": "db_path", "term": "x"}, headers=TOKEN).status_code == 400


def test_closed_postings_are_marked_and_hidden_unless_asked_for(app):
    client, tmp_path, ids, _ = app
    conn = db.connect(str(tmp_path / "shortlist.db"))
    # A later read of the board lists the ranking job but no longer the payments one: that posting closed.
    db.upsert_jobs(conn, [job("1", "ML Engineer, Ranking", description="Build ranking models.")], "2026-10-22T10:00:00+00:00")
    rows = client.get("/matches/rows").text
    assert "ML Engineer, Ranking" in rows and "Data Scientist, Payments" not in rows
    shown = client.get("/matches/rows", params={"closed": "1"}).text
    assert "Data Scientist, Payments" in shown and shown.count('class="pill closed"') == 1
    assert "No longer listed" in client.get(f"/jobs/{ids['Data Scientist, Payments']}").text
    assert "No longer listed" not in client.get(f"/jobs/{ids['ML Engineer, Ranking']}").text
    client.post(f"/jobs/{ids['Data Scientist, Payments']}/track", data={"stage": "applied"}, headers=TOKEN)
    assert "pill closed" in client.get("/tracker").text  # still tracked, with the badge


def test_settings_shows_how_often_scores_agree_with_your_ratings(app):
    client, _, ids, _ = app
    assert "Rate matches with" in client.get("/settings").text
    client.post(f"/jobs/{ids['ML Engineer, Ranking']}/track", data={"feedback": "1"}, headers=TOKEN)  # 88: agrees
    client.post(f"/jobs/{ids['Data Scientist, Payments']}/track", data={"feedback": "1"}, headers=TOKEN)  # 55: disagrees
    assert "<b>1 of 2</b> jobs you rated" in client.get("/settings").text


def test_scoring_prompt_can_be_changed_restored_and_jobs_rescored(app):
    client, tmp_path, _, started = app
    from shortlist.scoring import INSTRUCTIONS
    page = client.get("/settings").text
    assert "This is the built-in version" in page and "Score each job from 0 to 100" in page
    assert "The whole prompt for one job" in page and "Ranking research." in page  # the resume, in the full prompt
    assert "2 open jobs scoring\n  55+ were scored with an earlier resume" in page  # scored before fingerprints

    assert client.post("/settings/prompt", data={"instructions": "Judge strictly.\r\nUse only the text below.  "},
                       headers=TOKEN).status_code == 204
    config = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert yaml.safe_load(config)["scoring"]["instructions"] == "Judge strictly.\nUse only the text below.\n"
    assert config.startswith("# my settings") and "# Acme Robotics" in config  # the rest is left as it was
    assert "Your own version" in client.get("/settings").text
    client.post("/settings/prompt", data={"restore": "1"}, headers=TOKEN)
    assert "instructions" not in (yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8")).get("scoring") or {})
    client.post("/settings/prompt", data={"instructions": INSTRUCTIONS}, headers=TOKEN)  # the built-in text: nothing stored
    assert "instructions" not in (yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8")).get("scoring") or {})

    assert "<b>1</b> open job scoring 80+" in client.get("/rescore/count?from_score=80&scope=all").text
    assert "No open job scoring 95+" in client.get("/rescore/count?from_score=95&scope=all").text
    response = client.post("/rescore", data={"from_score": "55", "scope": "outdated"}, headers=TOKEN)
    assert response.status_code == 204 and response.headers["HX-Redirect"] == "/runs"
    client.post("/rescore", data={"from_score": "80", "scope": "all"}, headers=TOKEN)
    assert started == [("re-score", ["rescore", "--from", "55"]), ("re-score", ["rescore", "--from", "80", "--all"])]
    assert client.post("/rescore", data={"from_score": "95", "scope": "all"}, headers=TOKEN).status_code == 400


def test_a_run_started_elsewhere_shows_and_blocks_starting_another(app):
    client, tmp_path, _, started = app
    (tmp_path / "shortlist.log").write_text("2026-11-02 16:27:38 INFO    greenhouse:acme: 12 jobs\n", encoding="utf-8")
    db_path = str(tmp_path / "shortlist.db")
    assert "Run in progress" not in client.get("/").text and not db.run_in_progress(db_path)
    with db.single_run(f"{db_path}.lock") as locked:  # what a scheduled run holds
        assert locked and db.run_in_progress(db_path)
        home = client.get("/").text
        assert "Run in progress" in home and 'disabled hx-post="/runs"' in home
        panel = client.get("/activity").text
        assert "greenhouse:acme: 12 jobs" in panel and 'hx-trigger="every 2s"' in panel
        response = client.post("/runs", data={"kind": "real"}, headers=TOKEN)
        assert response.status_code == 409 and "already in progress" in response.text
        assert client.post("/rescore", data={"from_score": "55", "scope": "all"}, headers=TOKEN).status_code == 409
    assert not started and not db.run_in_progress(db_path)
    assert client.post("/runs", data={"kind": "real"}, headers=TOKEN).status_code == 204 and len(started) == 1


def test_jobs_with_equal_scores_keep_one_order_across_pages(tmp_path):
    conn = db.connect(str(tmp_path / "t.db"))
    jobs = [job(str(n), f"ML Engineer {n}") for n in range(6)]
    db.upsert_jobs(conn, jobs, "2026-10-20T10:00:00+00:00")
    for j in reversed(jobs):
        db.save_result(conn, j, json.dumps({"job_id": j.key, "score": 80, "matched_skills": [], "missing_skills": [],
                                            "dealbreakers": [], "one_line_reason": "fit"}), 80, "2026-10-20T10:05:00+00:00")
    first, total = web.search_jobs(conn, limit=3)
    second, _ = web.search_jobs(conn, limit=3, offset=3)
    assert total == 6 and [r["title"] for r in first + second] == [j.title for j in jobs]


def test_remembered_pages_change_with_the_filters_and_with_each_run(app):
    client, tmp_path, *_ = app
    conn = db.connect(str(tmp_path / "shortlist.db"))
    page = client.get("/filtered").text
    assert "Account Executive" in page and "Sales Lead" not in page
    assert client.get("/sources").text.count("Globex") >= 1
    # A new job appears only with the run that found it...
    db.upsert_jobs(conn, [job("9", "Sales Lead")], "2026-10-21T10:00:00+00:00")
    assert "Sales Lead" not in client.get("/filtered").text
    db.record_run(conn, "2026-10-21T10:00:00+00:00", 1, 0, stats={"first_seen": 1}, finished_at="2026-10-21T10:01:00+00:00")
    assert "Sales Lead" in client.get("/filtered").text
    # ...and letting a word through shows at once.
    response = client.post("/filters/add", data={"field": "title_include", "term": "sales lead", "scope": "run"}, headers=TOKEN)
    assert response.status_code == 204 and "passing=1" in response.headers["HX-Redirect"]
    assert "Sales Lead</a>" not in client.get("/filtered").text


def test_filtered_out_says_how_the_scoring_cap_applies(app):
    client, tmp_path, *_ = app
    assert "get scored, at most 300 per run, newest first." in client.get("/filtered").text
    config = tmp_path / "config.yaml"
    config.write_text(config.read_text(encoding="utf-8") + "\nscoring:\n  max_jobs_per_run: 0\n", encoding="utf-8")
    assert "get scored, in the next run." in client.get("/filtered").text



def test_matches_by_stage_and_field(app):
    client, tmp_path, *_ = app
    conn = db.connect(str(tmp_path / "shortlist.db"))
    for n, title in (("10", "Machine Learning Engineer New Grad"), ("11", "Research Scientist, PhD New Grad")):
        j = job(n, title)
        db.upsert_jobs(conn, [j], "2026-10-20T10:00:00+00:00")
        db.save_result(conn, j, json.dumps({"job_id": j.key, "score": 75, "matched_skills": [], "missing_skills": [],
                                            "dealbreakers": [], "one_line_reason": "fit"}), 75, "2026-10-20T10:05:00+00:00")
    page = client.get("/matches").text
    assert 'name="level" value="new-grad"' in page and 'name="field" value="research"' in page
    assert 'name="level" value="intern"' not in page  # no intern roles: no button
    rows = client.get("/matches/rows", params={"level": "new-grad", "min_score": 0}).text
    assert "Machine Learning Engineer New Grad" in rows and "Research Scientist, PhD New Grad" in rows
    assert "ML Engineer, Ranking" not in rows and 'pill group">New grad' in rows and 'hx-swap-oob="true"' in rows
    rows = client.get("/matches/rows", params={"level": "new-grad", "field": "research", "min_score": 0}).text
    assert "Research Scientist, PhD New Grad" in rows and "Machine Learning Engineer New Grad" not in rows
    # Counts follow the other filters: within new grads, one research role.
    assert 'value="research" checked><span>Research\n      <span class="count">1</span>' in rows


def test_postdocs_have_their_own_filter(app):
    client, tmp_path, *_ = app
    conn = db.connect(str(tmp_path / "shortlist.db"))
    for n, title in (("12", "Postdoctoral Research Associate, Machine Learning"), ("13", "PhD Research Scientist")):
        j = job(n, title)
        db.upsert_jobs(conn, [j], "2026-10-20T10:00:00+00:00")
        db.save_result(conn, j, json.dumps({"job_id": j.key, "score": 75, "matched_skills": [], "missing_skills": [],
                                            "dealbreakers": [], "one_line_reason": "fit"}), 75, "2026-10-20T10:05:00+00:00")
    assert 'name="level" value="postdoc"' in client.get("/matches").text
    rows = client.get("/matches/rows", params={"level": "postdoc", "min_score": 0}).text
    assert "Postdoctoral Research Associate, Machine Learning" in rows and "PhD Research Scientist" not in rows
    rows = client.get("/matches/rows", params={"level": "phd", "min_score": 0}).text  # both are PhD-level roles
    assert "Postdoctoral Research Associate, Machine Learning" in rows and "PhD Research Scientist" in rows


def test_a_run_from_a_closed_web_app_is_followed_in_its_own_log(app):
    """The web app started a run, was closed, and opened again: the run is still going and logs to logs/<run>.log."""
    client, tmp_path, *_ = app
    log_file = tmp_path / "logs" / "20261111-090000-dry-run.log"
    log_file.parent.mkdir()
    log_file.write_text("2026-11-11 09:00:01 INFO    lever:rover: 40 jobs\n", encoding="utf-8")
    db_path = str(tmp_path / "shortlist.db")
    with db.single_run(f"{db_path}.lock", {"command": "dry run", "log": str(log_file)}) as locked:
        assert locked and db.run_holder(db_path)["command"] == "dry run"
        panel = client.get("/activity").text
        assert "Dry run started outside this page" in panel and "lever:rover: 40 jobs" in panel
        assert 'hx-trigger="every 2s"' in panel
        with open(log_file, "a", encoding="utf-8") as f:
            f.write("2026-11-11 09:00:05 INFO    scoring 3 jobs\n")
        assert "scoring 3 jobs" in client.get("/activity").text  # followed as it grows
    assert db.run_holder(db_path) == {}  # its file stays behind, but the lock is free: nothing is running
    assert "started outside this page" not in client.get("/activity").text


def test_a_run_from_a_terminal_says_where_its_output_goes(app):
    client, tmp_path, *_ = app
    db_path = str(tmp_path / "shortlist.db")
    with db.single_run(f"{db_path}.lock", {"command": "discovery", "log": None}):
        panel = client.get("/activity").text
        assert "Discovery started outside this page" in panel and "terminal that started it" in panel


def test_questions_are_confirmed_then_the_job_can_be_applied_to(app):
    client, tmp_path, ids, started = app
    assert "No questions yet" in client.get("/questions").text
    conn = db.connect(str(tmp_path / "shortlist.db"))
    acme = {"key": "greenhouse:acme:1", "company": "Acme Robotics", "title": "ML Engineer, Ranking", "url": "https://acme.example/jobs/1"}
    db.add_questions(conn, acme, [{"question": "Why Acme?", "suggested": "Robots.", "reusable": False},
                                  {"question": "Notice period?", "suggested": "One month", "reusable": True}],
                     "2026-11-12T10:00:00+00:00")
    page = client.get("/questions").text
    assert "Why Acme?" in page and "Robots." in page and "2 to answer" in page and 'hx-post="/apply"' not in page
    assert '<span class="count" title="Application questions waiting for your answer">2</span>' in page
    first, second = [r["id"] for r in db.open_questions(conn)]
    assert client.post(f"/questions/{first}", data={"answer": "I like robots."}).status_code == 403  # no token
    assert client.post(f"/questions/{first}", data={"answer": "  "}, headers=TOKEN).status_code == 400
    assert client.post(f"/questions/{first}", data={"answer": "I like robots."}, headers=TOKEN).status_code == 204
    assert client.post(f"/questions/{second}", data={"answer": "One month", "reuse": "1"}, headers=TOKEN).status_code == 204
    assert [(r["question"], r["answer"], r["own"]) for r in db.confirmed_answers(conn, "greenhouse:acme:1")] == [
        ("Why Acme?", "I like robots.", 1), ("Notice period?", "One month", 1)]
    assert [r["question"] for r in db.confirmed_answers(conn, "lever:globex:9")] == ["Notice period?"]  # the reusable one
    page = client.get("/questions").text
    assert "2 confirmed answers" in page and "I like robots." in page
    assert f'hx-vals=\'{{"job": "{ids["ML Engineer, Ranking"]}"}}\'' in page  # nothing left to answer: Apply
    assert client.post("/apply", data={"job": str(ids["ML Engineer, Ranking"])}, headers=TOKEN).status_code == 204
    assert started == [("apply", ["apply", str(ids["ML Engineer, Ranking"])])]
    assert client.post("/apply", data={"job": "--config=x"}, headers=TOKEN).status_code == 400
    assert 'hx-post="/apply"' in client.get(f"/jobs/{ids['ML Engineer, Ranking']}").text  # and from the job panel

def test_jobs_are_picked_into_the_apply_queue_and_it_is_started_from_its_page(app):
    client, tmp_path, ids, started = app
    strong, weak = ids["ML Engineer, Ranking"], ids["Data Scientist, Payments"]
    assert "Nothing in the queue" in client.get("/queue").text
    rows = client.get("/matches/rows").text
    assert f'class="pick" value="{strong}"' in rows and "Queued to apply" not in rows
    assert client.post("/queue/add", data={"ids": [strong, weak]}).status_code == 403  # no token
    assert client.post("/queue/add", data={"ids": [strong, weak]}, headers=TOKEN).status_code == 204
    assert client.get("/matches/rows").text.count("Queued to apply") == 2
    page = client.get("/queue").text
    assert "ML Engineer, Ranking" in page and "Data Scientist, Payments" in page and page.count("Queued</span>") == 2
    assert '<span class="count" title="Jobs waiting in the apply queue">2</span>' in page
    assert "Send 2 applications without asking you again?" in page

    assert client.post("/queue/start", data={"mode": "everything"}, headers=TOKEN).status_code == 400
    response = client.post("/queue/start", data={"mode": "auto"}, headers=TOKEN)
    assert response.status_code == 204 and response.headers["HX-Refresh"] == "true"
    assert started == [("apply queue", ["apply", "--queued", "--mode", "auto"])]

    conn = db.connect(str(tmp_path / "shortlist.db"))
    db.queue_set(conn, strong, "submitted", "Thank you.", "2026-11-12T10:00:00+00:00")
    db.queue_set(conn, weak, "stopped", "The site asks for a code sent by email.", "2026-11-12T10:00:00+00:00")
    page = client.get("/queue").text
    assert "Applied</span>" in page and "The site asks for a code sent by email." in page and "Try again" in page
    assert "disabled" in page  # nothing left that Start would work through
    assert client.post("/queue/add", data={"ids": [weak]}, headers=TOKEN).status_code == 204  # try again
    assert db.queue_statuses(conn) == {strong: "submitted", weak: "queued"}
    assert client.post("/queue/remove", headers=TOKEN).status_code == 204  # clear the ones applied to
    assert db.queue_statuses(conn) == {weak: "queued"}
    assert client.post("/queue/remove", data={"job": weak}, headers=TOKEN).status_code == 204
    assert db.queue_statuses(conn) == {} and "Nothing in the queue" in client.get("/queue").text


def call(conn, task, ago_minutes=5, *, tokens=(100, 20, 0, 0), cost=0.01, **more):
    """One kept model call; tokens: (input, output, cache read, cache write), or None when the backend reported none."""
    names = ("input_tokens", "output_tokens", "cache_read", "cache_write")
    at = (datetime.now(timezone.utc) - timedelta(minutes=ago_minutes)).isoformat(timespec="seconds")
    db.record_call(conn, {"at": at, "task": task, "ref": "", "backend": "claude_cli", "model": "sonnet", "items": 1,
                          "ok": 1, "seconds": 5.0, **(dict(zip(names, tokens), cost_usd=cost) if tokens else {}), **more})


def test_usage_page_shows_tokens_limits_and_what_tasks_are_expected_to_use(app):
    client, tmp_path, ids, _ = app
    empty = client.get("/usage").text
    assert "No model call recorded yet" in empty and "reported with the next model call" in empty
    assert empty.count("Not measured yet") == 6 and "Check limits now" in empty

    conn = db.connect(str(tmp_path / "shortlist.db"))
    soon = (datetime.now(timezone.utc) + timedelta(hours=2, minutes=30, seconds=30)).isoformat(timespec="seconds")
    # a batch of 12 with two re-checks alone: (36,000 + 2 * 6,000) / 12 = 4,000 tokens a job
    call(conn, "score", tokens=(20_000, 1_000, 5_000, 10_000), cost=0.12, items=12, seconds=14.0,
         limits={"five_hour": {"used": 0.42, "resets_at": soon}, "seven_day": {"used": 0.93, "resets_at": None}})
    call(conn, "recheck", tokens=(5_000, 200, 800, 0), cost=0.012)
    call(conn, "recheck", tokens=(5_000, 200, 800, 0), cost=0.012)
    call(conn, "apply", tokens=(8_000, 500, 1_500, 0), ref="greenhouse:acme:1")
    call(conn, "apply", tokens=(8_000, 500, 1_500, 0), ref="greenhouse:acme:1")
    call(conn, "apply", tokens=(8_000, 500, 1_500, 0), ref="greenhouse:acme:2", ok=0)  # failed: counted, not averaged
    call(conn, "discover", tokens=None, ref="https://initech.example/careers")       # a backend that reports nothing
    call(conn, "score", 60 * 24 * 3, tokens=(1_000_000, 0, 0, 0), items=12)           # three days ago
    expected = web.expected_usage(conn)
    assert expected["job"]["tokens"] == pytest.approx((36_000 + 2 * 6_000 + 1_000_000) / 24)
    assert expected["rescore"]["tokens"] == 6_000 and expected["rescore"]["basis"] == "2 jobs scored alone"
    assert expected["apply"]["tokens"] == 20_000 and expected["apply"]["basis"] == "1 job, 2 agent calls"
    assert "discover" not in expected and "check" not in expected

    day = client.get("/usage?days=1").text
    assert "42%" in day and "resets in 2h 30m" in day and "93%" in day and 'class="meter bad"' in day
    assert "78.0k" in day                       # 36,000 + 12,000 + 30,000 tokens in the last 24 hours
    assert "1 failed" in day and "1 call did not report tokens" in day
    assert "A run at its cap: 300 new jobs" in day and "greenhouse:acme:2" in day and "initech.example" in day
    assert "1.08M" in client.get("/usage?days=7").text and "1.08M" in client.get("/usage?days=99").text  # 99: 7 days
    assert "1.08M" not in day

    db.queue_add(conn, [ids["ML Engineer, Ranking"], ids["Data Scientist, Payments"]], "2026-11-12T10:00:00+00:00")
    assert "The apply queue now: 2 jobs" in client.get("/usage").text
    queue = " ".join(client.get("/queue").text.split())
    assert "Expect about <b>40.0k</b> tokens for the 2 waiting" in queue
    count = " ".join(client.get("/rescore/count?from_score=80&scope=all").text.split())
    assert "about <b>6.00k</b> tokens and 5 s in all" in count


def test_limits_that_started_over_say_so(app):
    client, tmp_path, *_ = app
    conn = db.connect(str(tmp_path / "shortlist.db"))
    past = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat(timespec="seconds")
    call(conn, "check", 60 * 4, limits={"five_hour": {"used": 0.8, "resets_at": past}})
    page = client.get("/usage").text
    assert "started over 3h ago (it stood at 80%)" in page and "80%<small>" not in page


def test_check_limits_now_makes_one_small_call(app, monkeypatch):
    client, tmp_path, *_ = app
    prompts = []
    monkeypatch.setitem(scoring.BACKENDS, "claude_cli", lambda prompt, schema, cfg: prompts.append(prompt) or {"ok": True})
    assert client.post("/usage/check").status_code == 403  # no token
    response = client.post("/usage/check", headers=TOKEN)
    assert response.status_code == 204 and response.headers["HX-Refresh"] == "true"
    assert prompts == [scoring.CHECK_PROMPT]
    conn = db.connect(str(tmp_path / "shortlist.db"))
    assert [tuple(r) for r in conn.execute("SELECT task, ok FROM model_calls")] == [("check", 1)]

    def down(prompt, schema, cfg):
        raise RuntimeError("claude exited 1: Usage limit reached")

    monkeypatch.setitem(scoring.BACKENDS, "claude_cli", down)
    response = client.post("/usage/check", headers=TOKEN)
    assert response.status_code == 502 and "Usage limit reached" in response.text
    assert [tuple(r) for r in conn.execute("SELECT task, ok FROM model_calls")] == [("check", 1), ("check", 0)]


def test_usage_numbers_read_at_a_glance():
    assert [web.compact(n) for n in (None, 0, 950, 1_000, 12_340, 456_700, 4_560_000)] == \
        ["–", "0", "950", "1.00k", "12.3k", "457k", "4.56M"]
    assert [web.took(s) for s in (4.2, 210, 7_200)] == ["4 s", "3.5 min", "2.0 h"]
    assert [web.usd(a) for a in (0.0004, 0.0305, 4.41, 1234.5)] == ["under $0.001", "$0.030", "$4.41", "$1,234.50"]
    now = datetime.now(timezone.utc)
    assert web.until((now + timedelta(days=5, hours=8, minutes=1)).isoformat()) == "in 5d 8h"
    assert web.until((now + timedelta(seconds=20)).isoformat()) == "in 1m"
    assert web.until((now - timedelta(minutes=1)).isoformat()) == "" and web.until(None) == ""
