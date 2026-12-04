# Shortlist

Fetch open jobs from configured companies and careers pages, pre-filter them with cheap rules, score new ones
against the user's resume with an LLM, and send a digest (Telegram). A local web app browses
matches and tracks applications. Runs only notify: applying happens only for jobs the user picks (one, or the apply
queue), in review mode by default (the user presses the button that sends it); `apply.mode: auto` sends. See
README.md for users and CONTRIBUTING.md for contributors; this file holds the rules and verified facts for working
on the code.

## Layout (flat modules in `shortlist/`)
- `__main__.py` CLI and the run pipeline (discover -> fetch -> store -> pre-filter -> details -> score -> notify).
- `config.py` pydantic config, company packs (`packs/*.yaml`), and config.yaml editing that keeps comments.
- `fetchers.py` ATS APIs (`FETCHERS`: greenhouse, lever, ashby, workday, workable, amazon,
  rippling, bamboohr); `html_boards.py` CSS
  recipes; `listings.py` SimplifyJobs lists; `details.py` descriptions for list-only jobs; `render.py` Playwright.
- `discover.py` careers page -> board or recipe (links, name guesses, JobPosting data, then a capped agent loop).
- `scoring.py` `BACKENDS` (claude_cli, codex_cli, anthropic_api, openai_api): prompt + JSON schema in, dict out.
  Every model call goes through `scoring.ask`, which keeps what it used in the database (`model_calls`,
  `model_limits`) for the web app's Usage page.
- `notify.py` digest formatting and `SENDERS`; `db.py` SQLite; `polite.py` robots.txt + pacing; `prefilter.py`;
  `categories.py` groups jobs by career stage and field from their titles; `publish.py` writes the public list (a
  README, every open role by group, field, and company, jobs.json) into a git clone and pushes it.
- `apply.py` the apply agent (accessibility snapshot in, actions out, through the scoring backend), its Playwright
  `Browser`, and the runners for one job and the apply queue; answers in the user's `answers.yaml`, per-job questions
  and the queue in the database.
- `web.py` + `templates/` + `static/` the web app; `wizard.py` `init` and `check`; `install.py` (repo root) setup.

## Rules
1. Don't guess. Before writing a parser, call the endpoint for real (two companies), save the raw responses to
   `tests/fixtures/`, and parse only fields seen there. Check `--help` / docs of the installed version before using
   a flag or library feature. If something can't be verified, say so; don't assume.
2. Don't say something works unless you ran it. Run the tests (`python -m pytest -q`) and the code itself.
3. Fixtures: trimmed excerpts of real responses (< 120 KB each), scanned for secrets by `tests/test_fixtures_clean.py`.
4. Every request goes through `polite.Polite`: robots.txt (RFC 9309), ~1 request/second per host, the Shortlist
   User-Agent. Never work around 403/429/bot challenges. The browser renders only pages that return 200 with HTML
   but no readable content. `ignore_robots` is set only by the user, per board. The apply browser opens a job's
   page only if robots.txt allows it; a CAPTCHA, a bot check, or a code the site emails is handed to the user
   (`hand_over`: the tab stays open), never worked around.
5. One company, page, batch, or channel failing is logged on one line and skipped; it never crashes a run.
6. Secrets come from the environment or `.env`; never log them or URLs that contain them.
7. Small and flat: plain functions and dicts, no ABCs, no frameworks. Ask before adding a dependency. Don't use the
   anthropic SDK (the API backend is plain httpx). No LangChain, agent frameworks, Scrapy, or Selenium.
8. Write for every user: no personal paths, names, or preferences in committed files. Personal settings live in the
   gitignored config.yaml, resume.md, .env, and CLAUDE.local.md.

## Verified facts
- `claude -p` loads CLAUDE.md from its cwd AND every parent folder (canary test), so the claude_cli scorer runs in
  `~/.shortlist/scorer_workdir`, outside the repo, and config refuses a workdir below any CLAUDE.md. The scorer passes
  `-p --output-format stream-json --verbose --json-schema <schema> --permission-mode dontAsk --model <m>
  --no-session-persistence --tools ""` (never `--bare`), reads `structured_output` from the last line (`type:
  result`), checks `is_error` and the exit code, and removes ANTHROPIC_API_KEY from its environment. With `--tools ""`
  structured output still works (`stop_reason: tool_use`) and calls are ~5x cheaper.
- Claude CLI usage (2.1.305, 2026-11-15): `-p` takes `stream-json` only with `--verbose`; its last line is the same
  result object `--output-format json` prints, also on a failed call (exit 1, `is_error: true`, the reason in
  `result`). `modelUsage` counts each model the call touched (`inputTokens`, `outputTokens`, `cacheReadInputTokens`,
  `cacheCreationInputTokens`, `costUSD` at list prices), and the result's own `usage` leaves the side model out: a
  connection test on sonnet (2 input, 52 output, 5,362 cache-read, 1,398 cache-write) also spent 1,181 input tokens
  on haiku. One real 12-job batch: 33,203 input, 39,016 cache-write, 1,966 output tokens over both models, 14 s. A
  subscription call prints a `rate_limit_event` line: `rate_limit_info.unifiedWindows.{five_hour, seven_day}` with
  `utilization` (0.13) and `resetsAt` (Unix seconds); it is the account's limit, moved by everything the subscription
  does. Not seen: that line with an API key. Read from `result` (2026-11-16): a call past the 5-hour limit exited 1
  after 4 s with "You've hit your session limit · resets <time> (<time zone>)", one with an expired sign-in after 2 s
  with "Failed to authenticate: OAuth session expired and could not be refreshed". Token counts of the other three
  backends are not read: no response of theirs with usage was seen live.
- `codex exec` (codex-cli 0.165.0): `--output-schema FILE` constrains the final message, `-o FILE` writes it, `--sandbox
  read-only --ephemeral --skip-git-repo-check`, prompt on stdin with `-`. It loads AGENTS.md from its cwd (canary;
  not from parents outside a git repo). On Windows npm installs `codex.cmd`, so the path is resolved with
  `shutil.which`. 0.121 rejected a newer config model with "requires a newer version of Codex".
- Scoring in batches is order- and neighbor-sensitive: 12 jobs scored twice in reversed order moved 11.7 points on
  average (max 23) with the old prompt, 8.8 after asking to judge each job alone; the same job scored alone repeated
  its score (72/72, 80/80, 66/66, 38/30). Hence the solo re-check of jobs within 15 points of min_score or above.
  The scorer used to list "not a fit" items (seniority, years) as dealbreakers (431 of 700); the prompt now limits
  dealbreakers to what the preferences call dealbreakers. Re-scoring alone (2026-10-30): 6 jobs that fell from 80-84
  (batch) to 60-68 (alone, current prompt) scored 50-66 alone with the pre-revision prompt, so the old highs were
  batch inflation, not wording. A solo claude_cli (sonnet) call takes ~5-6 s.
- `claude -p` once exited 1 within 2 s using zero tokens for 31 calls in a row (the reason was cut off in the log);
  scoring stops after 3 failed calls in a row. A subprocess timeout reported a negative `timeout` after the computer
  slept mid-call.
- Closed postings: complete-list sources (Greenhouse, Lever, Ashby, Workable, Rippling, BambooHR, SimplifyJobs) list
  every open job per read; 5 of 5 sampled "closed" Greenhouse jobs answered 404 on the single-job API, 5 of 5 "open" ones 200.
- Anthropic Messages API: POST `https://api.anthropic.com/v1/messages`, headers `x-api-key`, `anthropic-version:
  2023-06-01`; structured outputs via `output_config.format` (`json_schema`; objects need `additionalProperties:
  false`; no numeric/length bounds); 401 body `{"type":"error","error":{"type":...,"message":...}}` (seen live).
- OpenAI API: POST `https://api.openai.com/v1/chat/completions`, `response_format: {type: json_schema, json_schema:
  {name, schema, strict}}`, answer in `choices[0].message.content`, `refusal`, `finish_reason` (`length` = cut off).
  401 body `{"error":{"message":...}}`; gpt-5.4-mini scored 6 of 6 jobs (both seen live). Email, Slack, Discord, and
  OpenAI-compatible servers (Ollama, OpenRouter) were removed before release because they were never tried live.
- Telegram sendMessage: `chat_id`, `text` (1-4096 chars), `link_preview_options: {is_disabled: true}`; responses carry
  `ok` / `description`.
- Greenhouse list `boards-api.greenhouse.io/v1/boards/<slug>/jobs` (without `content`, ~12x smaller); single job
  `.../jobs/<id>` (also serves job-boards.eu boards). Lever `api.lever.co/v0/postings/<slug>?mode=json`, single
  `/<slug>/<id>`. Ashby `api.ashbyhq.com/posting-api/job-board/<slug>` (robots.txt answers 401 = allowed).
- Workday: POST `https://<tenant>.wdN.myworkdayjobs.com/wday/cxs/<tenant>/<site>/jobs` with `{appliedFacets, limit:
  20, offset, searchText}`; `total` only on the first page; pages past `total` wrap to page 1; newest first; no
  descriptions (each job page has schema.org JobPosting). Locations can read "2 Locations". Rate limits apply per
  data center: checking 1,540 boards with 24 requests in flight, 84 of 86 HTTP 429s were on wd1 (710 boards); the
  same 86 paced at one request a second per data center (`polite.pace_key`) got no 429 (81 with open jobs).
- Field packs (2026-11-01): the SimplifyJobs new-grad and Summer2026 internship lists link to 3,828 boards Shortlist
  can read; 3,508 listed open jobs. Grouped by each listing's `category`; Workday boards over 2,000 jobs left out.
  2026-11-11: the same lists link to 233 more Rippling, BambooHR, and myworkdaysite.com boards not in a pack; 211
  listed open jobs, 210 were added (Sysco left out: exactly 2,000, likely Workday's cap).
- All eight packs together (3,599 boards, 2026-11-02): wd1 alone takes ~3 hours on a first read, past the scheduled
  task's old 2-hour limit, and nothing was stored until every board was read, so runs were killed and restarted from
  zero. 2,978 boards had listed 364,080 jobs by then; 6.4% of stored jobs passed a real config's filters. Hence boards
  and scores saved as they come, a 12-hour limit, and a default cap of 300 jobs scored per run, newest first.
- With 586,000 jobs stored (2026-11-03), working out each board's latest `last_seen` from `jobs` took 0.4 s warm and
  8 s cold, several times per page. Hence the `boards` table, written once per board per run (closed flags identical
  on 2,741 scored jobs), and two partial indexes that a run's `last_seen` updates don't touch. An index on `(ats, slug,
  last_seen)` also worked but added 36 MB and had to change with every job on every run. Workday list entries can lack
  `title` (12 on 4 of 1,551 boards), which used to lose the whole board.
- Locations (2026-11-05): of 1,927 jobs a real config's titles passed but its places dropped, 312 named a US state
  only ("Indianapolis, IN", "Bar Harbor, Maine"); the rest were campus names ("Penn State University Park") or unlisted
  countries. ", CA" after a city is California in practice, ", IN" Indiana but also "Bangalore, IN" (129) and
  "Pune, IN" (82), ", DE" both Delaware and Germany: codes that are also country codes count as both.
- GitHub cuts a README off after 500 KiB (its docs); for other Markdown pages it documents no limit, but users report
  the same, so each published page stays under 300 KB. Public list (2026-11-09): of 10,653 open early-career and
  research roles, 5,564 were in no field (marketing, customer service, and the like), so only roles in a field are
  listed: 5,089 from 1,217 companies. "Research" also matched gigs and clinical work (505 "... Graduates - AI
  Training", 205 "Research Participants", 106 clinical). A simulated update (2% of roles new, 2% closed) changed 26
  files and grew the packed repo by 16 KiB. Workday and Ashby give an ID for the company ("ag" for Airbus): the packs'
  comments carry the names. With scoring off, every stored job counts as done, or paged boards would be read to the end
  on every run. "Seen in the last 48 hours" hid older Workday roles between weekly full reads (1,454 open postings
  one day; the list doubled after the next full reads), so a role counts as open while its board was read within 48
  hours and it isn't closed (Workday: unseen up to 8 days). Then (2026-11-10): 11,421 roles, 8,993 after the README's
  title_exclude (38 of the dropped had a tech field, e.g. "AI for Clinical Development"); 36 pages, 2.3 MB, largest
  275 KB, written in 8 s. Research-only titles (4,444) were mostly university and hospital research (Penn State 379).
  The discovery agent works with scoring off, on claude_cli and codex_cli (Moveworks: a recipe in 1 call on each;
  check's test call took 4 s and 21 s).
- Title groups (2026-11-05): of 462 matches scoring 60+, 461 got a field; only 102 a stage, since most titles don't
  name one. TikTok writes new-grad roles as "... Graduate", so "graduate" counts as new grad.
- Workable: GET `apply.workable.com/api/v1/widget/accounts/<account>?details=true` (descriptions included). Amazon:
  GET `amazon.jobs/en/search.json?base_query&result_limit=100&offset&sort=recent` (newest 500 per query).
- Rippling (2026-11-11): GET `api.rippling.com/platform/api/ats/v1/board/<slug>/jobs`, the whole board in one list,
  one row per (uuid, location); no descriptions. Single job `.../jobs/<uuid>`: `description.role` and `.company` (HTML),
  `workLocations`. Missing board: 404 JSON. api.rippling.com robots.txt answers 404 (allowed).
- BambooHR (2026-11-11): GET `<company>.bamboohr.com/careers/list`, `{meta: {totalCount}, result: [...]}`, totalCount
  equal to the rows (57/57, 12/12); no descriptions; places in `atsLocation` or `location`, often empty. Single job
  `/careers/<id>/detail` -> `result.jobOpening.description`. `locationType` "2" is not "remote" (one such job names an
  office), so it is not read. A missing company redirects (302) to bamboohr.com.
- Workday's other host `wd<N>.myworkdaysite.com/recruiting/<tenant>/<site>`: the same tenants answer on
  `<tenant>.wd<N>.myworkdayjobs.com` (Microchip, Wells Fargo, Magna), so discovery maps it to a workday entry.
- iCIMS tenant hosts (careers-<x>.icims.com) disallow `/` in robots.txt: no iCIMS adapter. JazzHR (applytojob.com) and
  Jobvite serve HTML only (no JSON API seen): read them with a CSS recipe or discovery.
- SimplifyJobs listings.json fields: id, company_name, title, locations, url, active, is_visible, category, degrees,
  sponsorship, date_posted. No descriptions.
- api.smartrecruiters.com robots.txt disallows `*`, so there is no SmartRecruiters adapter. Meta's robots.txt
  disallows `/*cursor=`: Meta boards read one rendered page per search, waiting for the job selector.
- Waymo began answering 202 with an empty body after ~15 quick requests: a bot challenge, logged and skipped.
- Saved pages can contain the site's own API keys (one reached GitHub once): redact before committing.
- Discovery: measured on 100 careers pages, every site the agent solved took <= 5 calls (default cap 5); 63/100
  needed no agent; 92/100 resolved. Company check for guessed boards: Greenhouse/Workable/Workday names must share
  half their distinctive words with the careers page's name; Lever/Ashby need the full name in descriptions.
- Incremental fetching: paged boards stop at the first page whose jobs are all "done" (handled, or rejected by the
  current filters; see `done_keys`), with a full scan per board every 7 days, recorded only for boards that returned
  jobs. A pending match counts as still listed if seen within 48 hours.
- Windows: Python's `write_text` writes CRLF unless `newline="\n"`; config.yaml, resume.md, and .env are written
  with LF.
- Apply browser (Playwright 1.64.1): `aria_snapshot(mode="ai")` shows what a password field holds, so the password
  is replaced by `{password}` in the snapshot, errors, history, and log. A locator chained from `aria-ref=` counted a
  Greenhouse drop-down's options but read their texts as []; options are looked up from the frame. The `popup` event
  fires for `rel=noopener` links too, so `Browser.page` follows the application's own tabs and never one the user
  opened (2026-11-14).
- Workday's search box (`data-uxi-widget-type="selectinput"`, one live form, 2026-11-14): typing shows nothing until
  Enter; a search with one result picks it by itself (searching "in" picked "Indeed"); picks are `selectedItem`s in
  the container whose id is the input's `data-uxi-multiselect-id`, and Delete on one clears it; the open list is
  `activeListContainer` > `menuItem` (virtualized), and an item may open a sub-list ("Social Media" > LinkedIn). A
  pick covers the input, so it is focused, not clicked; a new pick replaces the old. The input is outside any
  `<form>`.
- Real apply queue (2026-11-14, 8 jobs, auto): a Greenhouse form and a company's own form emailed an 8-character
  code after Submit; one form showed a reCAPTCHA, one a Cloudflare check; one Workday job page is disallowed by
  robots.txt; an Ashby form locked itself after Submit with no confirmation text, yet the confirmation email came.
  A form took 5-23 agent calls, 45 s to ~2 min, mostly waiting for the model.
- Workday sign-in (2026-11-15): the real "Sign In" button is `type=submit`, `aria-hidden=true`
  (`signInSubmitButton`), covered edge to edge by a `role=button` layer `aria-label="Submit"`
  (`data-automation-id="click_filter"`). A Playwright click on the button times out (the layer intercepts); a click
  at its center (`force=True`) reaches the layer and the form responds. The create-account form has the same
  pattern, with its layer labelled "Create Account".
- A review-mode run SENT a Workday application (2026-11-15): the log showed only clicks on what the snapshots
  named "Save and Continue", 3 s apart, then "Application Submitted". Not verified how; most likely the footer
  button read "Submit" by the time it was pressed. Hence `_check_click`: a click is checked against what the element
  reads when pressed, and never presses a button reading "Submit" or "Send". Never test on a live application
  that matters: a test run can send it.
- A Workday form took 30 agent calls (~3 min) from the job page to Voluntary Disclosures (sign-in, My Information,
  two degrees and four jobs in My Experience, Application Questions), hence `max_calls_per_job: 60`.
