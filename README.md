# Shortlist

Shortlist watches the job boards of the companies you care about, scores every new opening against your resume
with an LLM, and sends you the good ones. It runs on your own computer, needs no account or server, and comes
with a small web app for browsing matches and tracking your applications. If you want, it also fills in the
application forms of the jobs you pick, with your own stored answers, in a browser window on your computer.

Each run it:

1. turns any new careers pages you listed into job boards it can read (once per site, then remembered),
2. fetches the new openings from those boards, the boards you listed, and job lists kept on GitHub,
3. drops obvious mismatches with cheap title and location rules, before any model call,
4. scores each **new** job against `resume.md` and your preferences (every job is scored at most once, ever),
5. sends a digest of the matches at or above your `min_score` by Telegram, or keeps them in the web app.

Runs only notify. Applying happens only for jobs you pick, and by default Shortlist fills the form in and leaves
the button that sends it to you; sending on its own is a setting you turn on. See [Applying](#applying).

![The overview: strong matches waiting, the best new ones, the score distribution, and strong matches per day](docs/screenshots/overview.png)

- [Features](#features)
- [Quick start](#quick-start)
- [Commands](#commands)
- [Configuration](#configuration): [sources](#sources), [company packs](#company-packs), [filters](#filters),
  [preferences](#resume-and-preferences), [scoring backends](#scoring-backends),
  [scoring prompt](#scoring-prompt-and-re-scoring), [notifications](#notifications), [discovery](#discovery),
  [publishing a public list](#publishing-a-public-list),
  [schedule](#running-on-a-schedule)
- [Applying](#applying)
- [The web app](#the-web-app)
- [How it works](#how-it-works)
- [Responsible scraping](#responsible-scraping) and [privacy](#privacy-and-your-data)
- [Troubleshooting](#troubleshooting), [contributing](#contributing), [credits](#credits), [license](#license)

## Features

### Finding jobs

- **Job board APIs.** Reads the public JSON APIs of Greenhouse, Lever, Ashby, Workday, Workable, Rippling, BambooHR,
  and Amazon Jobs,
  so a company on one of them costs one request per run, not a page crawl.
- **Careers-page discovery.** Give it any company's careers URL and it works out how to read it, cheapest first:
  a job board linked from the page; a board guessed from the company name (kept only if that board really belongs
  to the company); the page's schema.org `JobPosting` data; and only then a short, capped loop of model calls that
  proposes a board or a CSS recipe, each answer checked against the live site. The result is stored, so a site
  costs model calls once, and it is rediscovered automatically if it stops returning jobs.
- **HTML boards and JavaScript pages.** Pages without a known board are read with CSS-selector recipes (from
  discovery or written by you). A headless browser is used only for pages that load fine but are empty without
  JavaScript.
- **GitHub job lists.** Reads job lists kept on GitHub in the SimplifyJobs `listings.json` format, with filters for
  category, degree, sponsorship status, and age. Descriptions are fetched only for new listings that pass your
  filters.
- **Company packs.** Ready-made source lists to start from: about 3,700 companies in five packs by field (AI/ML and
  data, software, hardware, product, quant), about 100 AI labs, about 100 consumer-tech companies with ranking,
  search, and ads teams, and the SimplifyJobs new-grad list.
- **Only new roles.** Newest-first boards are read until the first page with nothing new, with a full read once a
  week; Greenhouse lists are fetched without descriptions, which are then fetched for new candidates only.

### Filtering and scoring

- **Cheap pre-filters.** Title keywords to include and exclude, allowed locations, and remote jobs, matched as whole
  words ("ml" matches "AI/ML" but not "HTML"). Most jobs never reach a model.
- **Resume-aware scoring.** Each job gets a 0-100 score with matched skills, missing skills, dealbreakers, and a
  one-line reason, judged against your resume and a free-text description of what you want.
- **Consistent scores.** Jobs that score near or above your threshold are scored again on their own, so a score
  doesn't depend on which other jobs shared the prompt.
- **Learns from your ratings.** Jobs you rate (thumbs up or down), apply to, or mark not interested are shown to the
  scorer as examples of what you want; Settings shows how often the scores agree with you.
- **Filtered out, explained.** A page lists the jobs your rules dropped and why, the common words in those titles,
  and how many jobs each word would let through, with one click to add it.
- **Closed postings marked.** A job its board stopped listing is marked closed and hidden from Matches unless you
  ask for it.
- **Your choice of model.** The Claude Code CLI or the OpenAI Codex CLI (your subscription or login, no API key),
  the Anthropic API, or the OpenAI API.
- **Duplicates folded.** Postings of exactly the same role in several cities are scored once and listed together.
- **Cost controls.** Batches of jobs per call, a cap on jobs scored per run, and caps on discovery calls per site and
  per run. Failed batches are retried next run; nothing is scored twice.

### Notifications

- **Telegram:** a message from your own bot. Long digests are split to fit Telegram's message size. A match is
  sent once; if sending fails, it goes out with the next run.
- **Or none:** leave notifications off and use the web app.

### Web app

- **Overview and Matches:** the strong matches waiting for you, the best new ones, and every scored job with search,
  filters, groups by career stage and field, keyboard shortcuts, and a detail panel per job.
- **Filtered out:** what your title and place rules dropped, and which words would let more jobs through.
- **Applications:** a board of stages from saved to offer, with notes, applied dates, and CSV export.
- **Sources and Runs:** what each careers page was discovered as, every board's health, and runs with a live log.
- **Settings:** filters, preferences, the scoring model and prompt, re-scoring, notifications, packs, schedule, and
  your resume.

### Applying (optional)

- **From the job's link, on any site.** An agent reads the application page and fills it in with your stored
  answers, your resume (education and work history), and your preferences (where you will work). It works the
  same on Greenhouse, Lever, Ashby, Workday, or a company's own form.
- **Review or on its own.** By default it stops at the button that sends the application and leaves the form open
  for you; `apply.mode: auto` presses it too.
- **New questions come to you.** A required question your answers don't cover stops that application: you get a
  message with the question and a suggested answer, confirm or edit it in the web app, and the job can be applied
  to. An answer you mark as holding everywhere is used for other companies too, so `answers.yaml` stays short.
- **An apply queue.** Tick jobs on Matches, add them to the queue, and Shortlist works through them in one browser
  window, a tab each.
- **Accounts.** A site that wants an account gets one with your email and a password you keep in `.env`; the model
  never sees the password.
- **No working around checks.** A CAPTCHA, a bot check, or a code the site emails you hands the tab over to you,
  with a message, and the queue moves on.

### Running it

- **Guided setup:** `python install.py` creates the environment and asks a few questions; `python -m shortlist
  check` tells you what is missing, with one small test call to your model.
- **Scheduling:** runs at logon and then at most N times a day, N hours apart (Windows Task Scheduler script
  included; cron on macOS and Linux). Scheduled and manual runs never overlap.
- **Polite by default:** respects robots.txt, sends about one request per second per site, identifies itself, and
  never works around bot protection. See [Responsible scraping](#responsible-scraping).

## Quick start

You need Python 3.11 or newer and Git. For scoring you need one of: [Claude Code](https://code.claude.com/docs)
logged in with a Claude subscription, the OpenAI Codex CLI signed in, an Anthropic API key, or an OpenAI API
key.

```bash
git clone https://github.com/navkar98/shortlist.git
cd shortlist
python install.py          # Windows: py -3.11 install.py if `python` is older
```

`install.py` creates a virtual environment in `.venv`, installs the dependencies, offers to install the headless
browser for JavaScript-only careers pages (about 150 MB, optional), and then runs the setup wizard. The wizard asks
what roles and places you want, which company packs to follow, which model to score with, and where to send
matches, and writes `config.yaml`, `resume.md`, and `.env` (for keys and tokens). It never overwrites files you
already have, so it is safe to run again.

Then, with the environment activated (`.venv\Scripts\activate` on Windows, `source .venv/bin/activate` elsewhere):

```bash
python -m shortlist check                      # what's missing? (makes one small test call to your model)
python -m shortlist run --dry-run --limit 20   # first run: fetch, score 20 jobs, print the digest
python -m shortlist web                        # browse matches at http://127.0.0.1:8765
```

Put your resume in `resume.md` as plain text or Markdown before the first real run (the web app's Settings page
has an editor). The first run fetches every open job once and can find hundreds of candidates; `--limit` spreads
the scoring over several runs.

## Commands

| Command | What it does |
|---|---|
| `python -m shortlist init` | Setup wizard: writes `config.yaml`, `resume.md`, and `.env` (`--yes` accepts every default) |
| `python -m shortlist check` | Checks the config, resume, database, scoring backend, notifications, and browser |
| `python -m shortlist check --send-test` | ...and sends a test message on each notification channel |
| `python -m shortlist run` | Discover, fetch, filter, score new jobs, send the digest |
| `python -m shortlist run --dry-run` | Same, but print the digest instead of sending it (jobs are still scored and stored) |
| `python -m shortlist run --limit N` | Score at most N new roles this run |
| `python -m shortlist run --if-due` | Run only if the `schedule` limits allow it now (what the scheduled task calls) |
| `python -m shortlist rescore` | Score open jobs again, each on its own, after a change to your resume, preferences, or prompt: those scoring `min_score` - 15 or more that were scored with an earlier version |
| `python -m shortlist rescore --from N [--all] [--limit N]` | From score N up; `--all` also takes jobs already scored with the current version; at most `--limit` jobs |
| `python -m shortlist discover` | Turn new or broken careers pages into boards now, without fetching jobs |
| `python -m shortlist discover --site NAME` | Rediscover one careers page from scratch |
| `python -m shortlist sites [--forget NAME]` | Show what each careers page was discovered as; forget one so it is rediscovered |
| `python -m shortlist web` | Open the web app (`--port`, `--no-browser`) |
| `python -m shortlist apply JOB` | Apply to one job, by its link or its number in the web app (`--mode review\|auto`; `--company` and `--title` with a link) |
| `python -m shortlist apply --queued` | Work through the apply queue (the jobs picked in the web app) |

Every command takes `--config PATH` (default `./config.yaml`) and `--log-file PATH` (append the log to a file).

## Configuration

Everything lives in `config.yaml` (your copy of [config.example.yaml](config.example.yaml), whose comments explain
each setting), `resume.md`, and `.env` (secrets; see [.env.example](.env.example)). Most of it can also be edited on
the web app's Settings page.

### Sources

```yaml
packs: [ai-labs]               # ready-made lists, see below
companies:                     # company job boards, one "ats:slug" each
  - greenhouse:airbnb
  - workday:nvidia.wd5/NVIDIAExternalCareerSite
career_pages:                  # careers pages whose board you don't know: discovery figures them out
  - {name: "Acme AI", url: "https://acme.ai/careers"}
```

| Entry | Where the slug comes from |
|---|---|
| `greenhouse:<slug>` | `boards.greenhouse.io/<slug>` or `job-boards.greenhouse.io/<slug>` |
| `lever:<slug>` | `jobs.lever.co/<slug>` |
| `ashby:<slug>` | `jobs.ashbyhq.com/<slug>` |
| `workday:<tenant>.wd<N>/<site>` | `https://<tenant>.wd<N>.myworkdayjobs.com/<site>`, or `https://wd<N>.myworkdaysite.com/recruiting/<tenant>/<site>` |
| `workable:<account>` | `apply.workable.com/<account>` |
| `rippling:<slug>` | `ats.rippling.com/<slug>` |
| `bamboohr:<company>` | `https://<company>.bamboohr.com/careers` |
| `amazon:<search words>` | a search on amazon.jobs; the newest 500 matches |

When you don't know a company's board, add its careers page to `career_pages` (or on the web app's Sources page)
and let [discovery](#discovery) find it.

`html_boards` holds careers pages read with CSS selectors, for the rare page discovery can't handle:

```yaml
html_boards:
  - {name: Waymo, url: "https://careers.withwaymo.com/jobs/search?page=1", jobs: ".job-search-results-card",
     link: ".job-search-results-card-title a", location: ".job-component-location", next_page: 'a[rel="next"]'}
```

`jobs` selects one element per job; `title`, `link`, and `location` are looked up inside it; `next_page` is
followed up to `max_pages`. Without `jobs`, the page's schema.org JobPosting data is read. `render: true` loads the
page in the headless browser first.

`github_listings` reads job lists kept on GitHub in the SimplifyJobs format:

```yaml
github_listings:
  - name: SimplifyJobs new-grad
    url: https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/.github/scripts/listings.json
    keep_categories: [AI/ML/Data]        # keep a listing if its category is here...
    keep_degrees: [PhD]                  # ...or it names one of these degrees (both empty: keep all)
    drop_sponsorship: [U.S. Citizenship is Required, Does Not Offer Sponsorship]
    max_age_days: 120
```

### Company packs

Packs are source lists in the [packs/](packs) folder that your config adds with `packs: [name, ...]`. Your own
entries come first; a board or URL that is already in your config is not added twice.

| Pack | What's in it |
|---|---|
| `ai-labs` | About 100 AI labs and AI-first companies (careers pages for discovery), plus machine-learning searches on NVIDIA, Hugging Face, Mila, Amazon, Meta, and Snap |
| `consumer-tech` | About 100 consumer-tech, marketplace, media, and ad-tech companies with recommendation, ranking, search, and ads teams (Greenhouse, Lever, Ashby, Workday) |
| `new-grad` | The SimplifyJobs New-Grad-Positions list on GitHub |
| `ai-ml-data` | 2,210 companies that posted AI, machine learning, or data roles for new grads or interns |
| `software` | 2,065 companies that posted software engineering roles |
| `hardware` | 746 companies that posted hardware engineering roles |
| `product` | 644 companies that posted product management roles |
| `quant` | 326 companies that posted quantitative finance roles |

The five field packs hold every company board linked from the SimplifyJobs new-grad and internship lists that
Shortlist can read (Greenhouse, Lever, Ashby, Workday, Workable, Rippling, BambooHR), grouped by the roles each company
posted, and each board listed open jobs when the pack was built (2026-11-01; Rippling and BambooHR boards, and
Workday boards linked through myworkdaysite.com, 2026-11-11). Workday boards with more than 2,000 open jobs (mostly
store and retail jobs) are left out; add one to `companies` yourself if you want it. A pack's file says how long a
run takes with it.

**Big packs make runs longer.** Every Greenhouse board is read from one Greenhouse host, every Lever board from one
Lever host, and so on, at about one request a second, so a run takes about as long as the busiest host: with
`ai-ml-data`, about 16 minutes. The first run reads each Workday board to the end (about 2 hours for `ai-ml-data`,
about 3 with every pack), and each board is read to the end again once a week; runs in between read only the newest
page. Boards and scores are saved as they come, so a run that gets interrupted carries on where it stopped.

**Big packs also find many jobs to score.** Each run scores at most `scoring.max_jobs_per_run` jobs (default 300),
newest first, and the rest wait for later runs. A first read of many packs can leave tens of thousands of candidates,
which takes weeks at two runs a day, so pick the packs of your field rather than all of them and keep
`filters.title_include` tight. Raise the cap if your plan allows it.

A pack can also be a file of your own: `packs: [my-companies.yaml]` (relative to `config.yaml`, same format as the
bundled ones). New packs are welcome as pull requests; see [CONTRIBUTING.md](CONTRIBUTING.md).

### Filters

```yaml
filters:
  title_include: [machine learning, data scientist, research engineer]   # a title must contain one of these
  title_exclude: [intern, staff, principal, manager]                     # and none of these
  locations: [united states, us, canada, remote]                         # the location must mention one
  allow_remote: true        # also keep remote jobs whose location names no place ("Remote", "Anywhere")
```

Matching ignores case and works on whole words and phrases. These rules run before any model call, so they decide
most of your cost. An empty `title_include` sends every title to the scorer.

Many job boards write only a state or province: "Boise, ID", "Bar Harbor, Maine", "Toronto, ON". Those count as
naming the country too (US states, Canadian provinces, Australian and Indian states, and England, Scotland, Wales, and
Northern Ireland), so `united states` keeps "Boise, ID". A code that is also a country code ("Bangalore, IN" for India,
"Berlin, DE" for Germany) counts as both, since the scorer reads the location anyway.

### Resume and preferences

`resume.md` is your resume as plain text or Markdown. `preferences` in `config.yaml` is free text the scorer reads
next to it: the roles you want, seniority, domains, locations, and dealbreakers. Be specific: "needs visa
sponsorship; a posting that rules it out is a dealbreaker" or "no roles requiring a security clearance" are exactly
the kind of thing the scorer applies. A job that hits a dealbreaker scores 20 or lower.

`min_score` (default 70) is the threshold for the digest. Rough scale: 85+ apply now, 70-84 strong fit, 40-69
partial fit.

### Scoring backends

| `scoring.backend` | What you need | `model` |
|---|---|---|
| `claude_cli` (default) | [Claude Code](https://code.claude.com/docs) logged in with a Claude subscription | `sonnet` (default), `opus`, `haiku`, or a full model name |
| `codex_cli` | The OpenAI Codex CLI (npm package `@openai/codex`) signed in with `codex login` | empty: Codex's own default; or a model name |
| `anthropic_api` | `ANTHROPIC_API_KEY` in `.env` | `claude-opus-5-5` (default), `claude-sonnet-5-5`, `claude-haiku-5-5` |
| `openai_api` | `OPENAI_API_KEY` in `.env` | required, e.g. `gpt-5.4-mini` |

```yaml
scoring:
  backend: openai_api
  model: gpt-5.4-mini
  max_jobs_per_run: 100                   # cap on jobs scored per run (0: no cap)
  batch_size: 12                          # jobs per model call
```

- **Claude Code CLI.** Shortlist runs `claude -p` with a JSON schema, no tools, and no session history, in an empty
  folder (`scoring.workdir`, default `~/.shortlist/scorer_workdir`) outside the repo, because Claude Code reads
  `CLAUDE.md` files from its working folder and every folder above it. `ANTHROPIC_API_KEY` is removed from its
  environment so it always uses your subscription. Set `claude_path` to the absolute path of `claude` if a scheduled
  task can't find it. For unattended runs, `claude setup-token` prints a long-lived token: put it in `.env` as
  `CLAUDE_CODE_OAUTH_TOKEN`.
- **Codex CLI.** Shortlist runs `codex exec` with an output schema, a read-only sandbox, and no saved session, in
  the same empty `workdir` (Codex reads `AGENTS.md` from its working folder). `OPENAI_API_KEY` and `CODEX_API_KEY`
  are removed from its environment so it uses your login; for API billing, use `openai_api`. `effort` sets
  its reasoning effort. `codex_path: codex` also finds the `codex.cmd` that npm installs on Windows.
- **Anthropic API.** Uses the Messages API with structured outputs, so answers always match the schema. `effort:
  low` lowers cost on the models that support it. On the newest models, a declined request is retried on a fallback
  model automatically (server-side refusal fallback).
- **OpenAI API.** Uses `/chat/completions` with a strict JSON-schema response format, so answers match the
  schema.
- **Cost.** A batch of 12 jobs is up to about 30k input tokens (descriptions are capped at 8,000 characters each)
  and 1-2k output tokens. Jobs scoring near or above `min_score` are scored once more on their own (about one job
  in six; `recheck_alone: false` turns it off). The first run on a large source list can score hundreds of jobs,
  later runs only new ones. `max_jobs_per_run` (default 300) caps each run; with a pay-per-use API, set it to what you
  want to spend, and keep your filters tight.

Discovery's model calls go through the same backend (`discovery.model` can name a different model).

### Scoring prompt and re-scoring

The instructions the model reads before your resume, preferences, rated jobs, and the jobs are built in, and you can
replace them: on the web app's Settings page, which also shows the whole prompt for one job, or as
`scoring.instructions` in `config.yaml`. Empty means the built-in prompt, which keeps up with improvements to
Shortlist. Whatever the instructions say, the answer's shape (score, skills, dealbreakers, reason) is fixed by a
JSON schema.

Each score records the resume, preferences, and prompt it was made with (spacing and line breaks don't count).
After you change one, Settings shows how many open jobs were scored with an earlier version and re-scores them in
the background; `python -m shortlist rescore` does the same. Each job is scored on its own, with the jobs you rated as
examples (about 5 seconds a job with `claude_cli`), and jobs stored without a description get it read again. By
default it takes open jobs scoring `min_score` - 15 or more, the ones that can cross the line. A job that rises to
`min_score` and was never sent goes out with the next digest.

### Notifications

```yaml
notify: [telegram]          # [] = web app only
```

The bot's secrets go in `.env` (the wizard writes them for you). `python -m shortlist check --send-test` sends a
test message.

| Channel | `.env` | How to get it |
|---|---|---|
| Telegram | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Message [@BotFather](https://t.me/BotFather), send `/newbot`, and copy the token. Send your new bot any message, then open `https://api.telegram.org/bot<TOKEN>/getUpdates`: your chat id is `result[0].message.chat.id`. |

Each digest lists score, title, company, location, the one-line reason, and the link. Digests longer than
Telegram's message limit (4096 characters) are split into numbered parts; a part that fails to send is sent with the
next run.

### Discovery

Every run turns new careers pages in `career_pages` into something readable, and stores the result in the database
(`python -m shortlist sites` lists them). A site costs model calls only when it is new, or when its board returned no
jobs for `rediscover_after_empty_runs` runs in a row (at most weekly). Sites that can't be read are retried monthly.

```yaml
discovery:
  model: ""                       # empty: same as scoring.model
  max_agent_calls_per_site: 5     # 0 = no model calls: linked boards, guessed boards, and JobPosting data only
  max_agent_calls_per_run: 40     # sites left over are discovered in later runs
  rediscover_after_empty_runs: 2
```

Why 5: measured on the 100 careers pages of the `ai-labs` pack (2026-10-21) with up to 10 calls per site, 63 sites
needed no model call (43 boards linked from the page, 20 found from the company name), the agent solved 29 of the 35
it was asked about, and 8 stayed unsupported (blocked by robots.txt, unreadable, or job cards without links).

| calls allowed per site | 1 | 2 | 3 | 4 | 5 | 10 |
|---|---|---|---|---|---|---|
| sites the agent solved | 11 | 22 | 24 | 27 | 29 | 29 |
| total calls spent | 35 | 59 | 69 | 76 | 80 | 87 |

Every solved site needed 5 calls or fewer; calls beyond 5 only went to sites that were never solved. The whole first
discovery of those 100 sites cost about 80 calls, once.

### Running on a schedule

Scheduled runs call `python -m shortlist run --if-due`, which runs only when the limits in `config.yaml` allow it
and otherwise logs `not due` and exits:

```yaml
schedule:
  max_runs_per_day: 2          # at most this many runs per calendar day
  min_hours_between_runs: 6    # and at least this long after the previous run
  auto_update: false           # true: each check first pulls new commits for this checkout
```

A run that fetched nothing (say, no network yet right after logon) or failed to send doesn't count, so the next check
tries again. Manual runs are never limited.

With `auto_update: true`, each scheduled check first runs `git pull --ff-only` in the Shortlist folder, so new
companies in the packs and other changes arrive without you. A check that pulled new code stops there, and the next
check runs it. A failed pull (no network, local edits in the way) is logged and the check goes on with the code it
has. A new dependency still needs `python install.py`, and the log says so.

**Windows.** The wizard can register the task for you, or:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\schedule_windows.ps1                        # install or update
powershell -ExecutionPolicy Bypass -File scripts\schedule_windows.ps1 -CheckEveryMinutes 30  # check more often
powershell -ExecutionPolicy Bypass -File scripts\schedule_windows.ps1 -Remove                # remove
```

The task starts at logon and checks every hour while you are logged on, so with the defaults you get a run soon
after you start the computer and another one 6+ hours later. A run may take up to 12 hours (if you registered the
task with an earlier version, run the script again to get this limit). It runs without a window, at normal priority, on
battery too, and only with a network. Output goes to `shortlist.log`. Try it with
`Start-ScheduledTask -TaskName Shortlist`.

**macOS and Linux.** Add to `crontab -e` (absolute paths; cron has a minimal `PATH`):

```cron
@reboot   cd /home/you/shortlist && .venv/bin/python -m shortlist run --if-due --log-file shortlist.log
0 * * * * cd /home/you/shortlist && .venv/bin/python -m shortlist run --if-due --log-file shortlist.log
```

With `claude_cli`, also set `scoring.claude_path` to the output of `which claude`.

### Publishing a public list

Shortlist can also keep a public GitHub repo of open roles up to date, grouped as on the Matches page: internships,
new grad, PhD and postdoc, and research roles, each split by field (ML & AI, software, data, quant...). After every
run it writes every open role: a README counting the roles in each group and field, a page per field of each group
listing its roles by company, A to Z (each company's newest roles first), and `jobs.json` with every role, one per
line. A role drops off once its company stops listing it. Then it commits and pushes, if any role changed.

Pages stay under 300 KB so that GitHub shows them whole; a longer list goes on over several pages, split at first
letters ("A–R", "S–Z") so that a new role doesn't move every page after it. Only pages whose roles changed are
rewritten, so an update with a few hundred new and closed roles adds about 16 KB to the repo's history. Every link
goes to the company's own posting. Roles known only from SimplifyJobs' lists are left out, since those lists are
theirs.

The config's `filters` apply to the lists as well. "Research" in a title also matches clinical studies, market
research, and paid study participants, so a publishing machine leaves those out with `title_exclude`; without
`title_include` or `locations`, every title and place is kept. A machine that only publishes needs no resume. Its
model is used only by the discovery agent, which works out how to read careers pages that aren't on a known job board
(each page once, and again only if it stops returning jobs); `discovery.max_agent_calls_per_site: 0` needs no model
at all, but then those pages are matched by their links and names only.

```yaml
packs: [ai-labs, ai-ml-data, consumer-tech, hardware, product, quant, software]
filters:
  title_exclude: [ai training, participant, participants, contributor, subject matter expert, remote advisory,
    decision makers, research study, survey, clinical, physician, nurse, nursing, patient, pharmacy, oncology, cancer,
    toxicology, epidemiology, laboratory, animal, technician, coordinator, market research, marketing research,
    legal research]
scoring:
  enabled: false                 # fetch and store only
  backend: codex_cli             # the discovery agent's model: here a ChatGPT login (claude_cli works too)
schedule:
  max_runs_per_day: 4
  min_hours_between_runs: 6
  auto_update: true              # pull new commits (new companies, fixes) before each check
publish:
  folder: ../my-jobs-list        # a clone of the public repo
  push: true
  groups: [intern, new-grad, phd, research]
  title: Early-career and research roles
```

To set it up: create the repo on GitHub; on the machine, make an SSH key and add it to that repo as a deploy key with
write access (the repo's Settings, Deploy keys), so the machine can push to that one repo and nothing else; clone the
repo with its SSH URL; and set `git config user.name` and `user.email` in the clone. Sign in to the model's CLI (`codex
login`, or run `claude` once for `claude_cli`), check the setup with `python -m shortlist check`, and register the scheduled task
as above; it runs while you're signed in to the machine, so sign in again after a restart. `python -m shortlist
publish` writes the lists from the jobs already stored, without fetching (`--push` also pushes), which is handy for a
first look. The machine owns the repo's files: after an edit made on GitHub, every push it makes fails, so change
the lists through Shortlist instead.

## Applying

Shortlist can fill in a job's application form for you: an agent opens the job's link in a browser window, reads
the page, and fills in, picks, ticks, and uploads with your answers, one page at a time, until the form is ready.
Nothing is applied to unless you pick the job.

**Set it up once.**

1. Install the browser if `install.py` didn't: `python -m playwright install chromium`.
2. Copy [answers.example.yaml](answers.example.yaml) to `answers.yaml` (gitignored) and fill it in: the facts that
   hold for every application (name, contact, links, work authorization, sponsorship, self-identification), and
   under `files` the resume to attach, as a PDF next to it. One answer can differ by kind of job or by country ("for
   research roles ..., for software engineering roles ..."). An empty self-identification answer gets the form's
   "decline to answer" option.
3. Optional: put a password for job-site accounts in `.env` as `SHORTLIST_APPLY_PASSWORD`, for sites that want an
   account before you apply. Use one you don't use anywhere else.

```yaml
apply:
  mode: review                    # review: you press the button that sends it; auto: Shortlist presses it
  answers_path: answers.yaml
  model: ""                       # the agent's model; empty: scoring.model
  max_calls_per_job: 60           # agent calls per form before it gives up (a Workday form takes 40 or more)
  profile_dir: ~/.shortlist/browser   # the browser's own profile, so site sign-ins are kept
```

**Apply.** In the web app, open a job and press Apply, or tick jobs on Matches (<kbd>P</kbd>), press "Add to apply
queue", and start the queue on the Apply queue page with "Fill in, I send" or "Apply on its own". From the command
line: `python -m shortlist apply <link or number>` or `python -m shortlist apply --queued`.

The browser window is Shortlist's own (with its own profile, not your everyday browser), so you can keep working
while it fills forms. The queue opens one tab per job. A form filled in for you to send keeps its tab; check it,
press its button, then "I sent it" on the Apply queue page. Closing the window stops the queue, and what wasn't
finished stays queued. While the window is open, the web app starts no run or other task, so close it when you are
done.

**What the agent uses.** Your stored answers, and the answers you confirmed on the Questions page; your resume for
education and work history (every degree, and every job with its description as your resume words it, and whether
you worked at a company); and your preferences and the places in your filters for "will you work at this office"
questions. Optional fields are filled too whenever one of these covers them (a role description, skills, links); only
those nothing covers stay empty. Work authorization, sponsorship, pay, and anything you certify come only from a
stored answer, never from a guess.

**When it stops.**

| What happened | Result |
|---|---|
| A required question that nothing answers | The job waits on the Questions page with a suggested answer, and you get a message. Once you confirm every answer, the next start of the queue takes it again. |
| A CAPTCHA, a "verify you are human" check, or a code or link the site sends you | Its tab stays open for you to finish, and you get a message right away. It is never worked around. |
| The posting is closed, robots.txt disallows the page, the site rejects the password, or the form asks again what you already answered (the answer may not fit its options) | Stopped, with the reason. |
| Stuck (three turns in a row that only repeat what already failed), or `max_calls_per_job` reached | Failed, with the last thing that went wrong. "Try again" queues it again. |

An application sent in `auto` mode moves the job to "applied" in your tracker. Sent means the agent pressed the
button and the page read as done; a site's confirmation email is the surest sign. When the button was pressed but
the page never said so, the job is left open for you instead, with "check the tab and your email before trying
again", so it is never sent twice by accident.

In `review` mode nothing presses the button that sends the application: the agent marks that button as its last
step, and a plain click is never made on a button that reads "Submit" or "Send" at the moment it would be pressed.
That check is on the button as it reads right then, because pages change their buttons: on one Workday form, two
clicks on what had shown as "Save and Continue" sent the application before this check existed.

**Speed and cost.** Each turn is one model call with the page, your answers, and your resume. Measured on real
forms (2026-11-14, `claude_cli` with Sonnet): 5 to 23 calls and 45 seconds to about 2 minutes per form, most of it
spent waiting for the model. Workday forms are the longest: one took 30 calls (about 3 minutes) to get through
sign-in, personal details, experience, and questions to its voluntary disclosures page.

**Accounts.** The agent creates an account with your email and `{password}`, a placeholder: Shortlist types the
real password itself, only into password fields, and removes it from everything the model and the log see (a page
can show a password field's contents to the agent otherwise). It is typed only on the job link's own site, the site
the link led to, and the big job boards (Greenhouse, Lever, Ashby, Workday, Workable, Rippling, BambooHR, Amazon,
iCIMS, JazzHR, Jobvite); anywhere else the tab is handed over to you, so no page can talk the agent into typing it
on another site. Sites where it was typed are remembered, so the next application there signs in instead.

**Your responsibility.** Many job sites' terms of use don't allow automated applications; check them, and review
what is sent in your name. Start with `review` mode and switch to `auto` once you trust what it fills in.

## The web app

```bash
python -m shortlist web       # opens http://127.0.0.1:8765
```

![A match's detail panel: why it scored that way, the skills you have and miss, its stage, and your notes](docs/screenshots/matches.png)

<p><img src="docs/screenshots/filtered.png" width="49%" alt="Filtered out: what your rules dropped and which words would let more jobs through">
<img src="docs/screenshots/matches-dark.png" width="49%" alt="Matches in dark mode"></p>

- **Overview:** how many strong matches are waiting, this week's numbers, the best new matches, the score
  distribution, strong matches per day, your application pipeline, and when the last run happened.
- **Matches:** every scored job, best first, as a list with a score ring, company, place, age, and the one-line
  reason. Search and filter by stage, minimum score, time, source, and remote; 50 at a time with "Show more". Group
  them by career stage (new grad, PhD & postdoc, intern, senior) and field (research, ML & AI, data, software, quant,
  hardware, product), read from each title, with how many jobs each group holds. Hover
  a job (or select it with the keyboard) for quick actions: save, applied, good or poor fit, not interested. Its
  title opens the detail panel: why it scored that way, the skills you have and miss, dealbreakers, the stage, your
  notes (saved as you type), and the full description. Closed postings stay hidden unless you ask for them.
- **Filtered out:** the jobs your title and place rules dropped (new in the last run, or among every open job) and
  why. The common words in the dropped titles show how many jobs each would let through, next to the excluded words
  that matched and the places you don't list; one click changes the filter, and a word that would send more than
  100 jobs to the scorer asks first.
- **Applications:** a board with a column per stage. Drag a card to move it (or use its menu); moving a job to
  applied records the date. Rejected and not interested sit in a closed row below. CSV export.
- **Apply queue:** the jobs you ticked on Matches (or queued from a job's panel), with each one's result: sent,
  filled in for you to send, left open for you, waiting for your answers, stopped, or failed, and why. Two buttons
  start it: "Fill in, I send" and "Apply on its own". See [Applying](#applying).
- **Questions:** what application forms asked that your answers didn't cover, each with a suggested answer to
  confirm or edit, and whether the same answer holds for other companies.
- **Sources:** what each careers page was discovered as, its model calls, and whether it still returns jobs; add a
  careers page (discovered right away) or rediscover one. Every job board's health, with a filter box.
- **Runs:** buttons for discovery, a dry run, or a real run, with a live log; a chart of new and scored jobs per run;
  and the history.
- **Usage:** the tokens every model call used (scoring, discovery, applying), by task and per day, the latest
  calls, and what a task is expected to use (a new job in a run, a re-score, an application), worked out from the
  last 30 days. With the `claude_cli` backend it also shows how much of your subscription's 5-hour session limit
  and weekly limit is used and when each starts over, as of the last call; "Check limits now" makes one small call
  to ask again. The other backends are counted by calls and time: their token counts aren't read yet.
- **Settings:** minimum score, preferences, filters (edited as tags), scoring backend and model, how often the
  scores agree with your ratings, the scoring prompt (with the whole prompt for one job), re-scoring, notification
  channels (and whether their secrets are set; values are never shown), packs, schedule, and your resume. Saving
  rewrites only the sections you changed and keeps the previous file as `config.yaml.bak`.

Keyboard on Matches: <kbd>J</kbd>/<kbd>K</kbd> move, <kbd>O</kbd> opens, <kbd>S</kbd> saves, <kbd>A</kbd> marks
applied, <kbd>G</kbd>/<kbd>B</kbd> rate the fit, <kbd>X</kbd> hides, <kbd>P</kbd> ticks for the apply queue,
<kbd>/</kbd> searches, <kbd>?</kbd> lists them all. Light and dark follow your system; the moon or sun button in the sidebar switches.

The app is for you on your computer: it listens on 127.0.0.1 and has no login. It answers only requests addressed to
localhost (which blocks DNS rebinding), and every change needs a token from the page, so other websites open in your
browser cannot use it. `--host 0.0.0.0` makes it reachable from your network; do that only on a network you trust.

## How it works

```
careers pages ──discovery──▶ boards ─┐
company boards ──────────────────────┼──▶ new jobs ──▶ pre-filter ──▶ descriptions ──▶ score ──▶ digest
GitHub job lists ────────────────────┘     (SQLite)     (no model)    (new ones only)   (batches)  (channels)
```

- **Storage.** `shortlist.db` (SQLite, next to `config.yaml`) keeps every job once per `(source, board, job id)`
  with its score, when it was first and last seen, and when it was sent. Delete it to start over.
- **Only new roles.** Paged boards (Workday, Amazon, HTML boards) list newest first, so a run stops at the first page
  whose jobs all need no more work (already scored, or rejected by your filters); each board is read to the end once
  a week. A match is sent only if its board listed it in the last 48 hours.
- **Descriptions.** Board APIs include them, except Greenhouse lists (fetched without them, about 12x smaller) and
  Workday; those, and GitHub listings, get their description fetched for new candidates only: from the board's API
  for Greenhouse and Lever links, otherwise from the page's schema.org JobPosting data or readable text. When none
  can be read, the job is scored on its title and listing, and the reason says so.
- **Scoring.** Batches of `batch_size` jobs go to the model with your resume, your preferences, and the jobs you
  rated, and every answer is validated against a JSON schema. A job missing from an answer is retried alone once; a
  batch that fails is logged and retried next run. One failing company, page, or batch never stops a run.
- **Re-checking alone.** In a batch, a job's score moves with the other jobs in it and their order (measured on 12
  jobs scored in two orders: 12 points apart on average, up to 23), while the same job scored on its own gets the
  same score each time. So every job scoring within 15 points of `min_score`, or above it, is scored again alone and
  that score is kept (`scoring.recheck_alone`). In practice that is about one job in six.
- **Your ratings.** Up to `scoring.feedback_examples` jobs you judged go into the prompt: a thumbs up or applying
  counts as a good fit, a thumbs down or "not interested" as a poor one. Ratings that disagree with the score come
  first, since they show where scoring went wrong.
- **Closed postings.** Greenhouse, Lever, Ashby, Workable, Rippling, BambooHR, and GitHub lists show every open job
  each run, so a job
  missing from a read of its board is closed; Workday boards are read to the end weekly, so a job unseen for 8 days
  is. Amazon searches (newest 500) and HTML pages (limited pages) can drop open jobs, so they are never marked.
- **Locking.** A run, a discovery, and the scheduled task take the same lock, so they never overlap.

## Responsible scraping

Shortlist reads public job listings for one person, and it is built to be a good citizen of the sites it visits:

- **robots.txt** is respected for every request ([RFC 9309](https://www.rfc-editor.org/rfc/rfc9309)): a disallowed
  page is skipped and logged. `ignore_robots: true` exists per HTML board, for you to set after checking a site's
  terms; Shortlist never sets it itself.
- **About one request per second per site**, with timeouts and a few requests at a time overall.
- **It identifies itself** with the User-Agent `shortlist/0.1 (+https://github.com/navkar98/shortlist; ...)`, so site
  owners can see what it is and block it in robots.txt if they want (`User-agent: shortlist`).
- **No working around blocks.** A site that answers 403, 429, or a bot challenge is skipped. The headless browser is
  used only for pages that load fine but need JavaScript to show their content.
- **Public APIs first.** Job board APIs are designed to be read by programs and are far lighter than page crawls.
- **Excluded on purpose:** LinkedIn, Indeed, Glassdoor, and search engines, whose terms forbid automated access.
- **Applying** happens in a browser window, one job at a time and only for jobs you pick. The job's page is opened
  only if robots.txt allows it, the browser identifies itself with the same User-Agent, and a CAPTCHA, bot check,
  or emailed code is handed to you, never worked around.

Check the terms of any site you add yourself. You are responsible for how you use this tool.

## Privacy and your data

- Everything is stored locally: `config.yaml`, `resume.md`, `.env`, and `shortlist.db` stay on your computer, and
  all four are in `.gitignore`.
- **Your resume and preferences go to the model you choose**, with each batch of jobs: to Anthropic through Claude
  Code or the API, or to OpenAI through Codex or the API. Their data policies apply.
- **When you apply, the agent's model sees each page of the form, your answers (self-identification and citizenship
  included), and your resume**, and the site gets what the form asks for. Your account password is never sent to the
  model. `answers.yaml`, a resume PDF next to `config.yaml`, and the browser profile (`~/.shortlist/browser`, which
  keeps your site sign-ins) stay on your computer; the first two are in `.gitignore`.
- **Digests go to Telegram** when you turn it on, and so do application questions and results.
- Job sites see ordinary requests for their public listings. Shortlist sends no telemetry and has no server.
- Secrets are read from the environment or `.env` and never logged; error messages leave out the bot token.

## Troubleshooting

- **Start with `python -m shortlist check`.** It names what's missing.
- **`... must be set (in the environment or .env) to notify by ...`**: add the Telegram secrets to `.env`, remove
  `telegram` from `notify`, or use `--dry-run`.
- **`claude ... not found` or `FileNotFoundError` in a batch line**: set `scoring.claude_path` to the absolute path
  (`where claude` on Windows, `which claude` elsewhere).
- **Claude Code bills your API account instead of your subscription**: `ANTHROPIC_AUTH_TOKEN` outranks a
  subscription login; don't set it. (Shortlist already removes `ANTHROPIC_API_KEY` for the CLI.)
- **A careers page shows `unsupported`**: `python -m shortlist sites` gives the reason (robots.txt, 403, or nothing
  readable). If you know its board, add it to `companies` instead.
- **JavaScript-only pages are skipped**: install the browser with `python -m playwright install chromium` (on Linux,
  also `python -m playwright install-deps chromium`, which uses sudo).
- **`WinError 206` or "filename too long" while installing on Windows**: the folder path is too long for one of
  Playwright's files. Clone into a shorter folder (such as `C:\shortlist`), or enable Windows long paths.
- **The first run takes long**: every Workday board is read to the end once, and each run scores up to
  `scoring.max_jobs_per_run` jobs. An interrupted run carries on where it stopped.
- **"Run now" says a run is already in progress**: the scheduled run is working. The Runs page shows its log.
- **An application stops with `no answers in answers.yaml yet`**: copy `answers.example.yaml` to `answers.yaml`
  next to `config.yaml` and fill it in; a file listed under `files` must exist.
- **An application failed**: its reason is on the Apply queue page, and every action is in the log (on that page
  while it runs, then in the `logs` folder next to `config.yaml`). "Try again" queues it again; a form whose fields
  keep failing is worth applying to by hand.

## Contributing

Bug reports, company packs, new job board adapters, and backends are welcome: fork the repository, make your
change on a branch, and open a pull request. [CONTRIBUTING.md](CONTRIBUTING.md) walks through it and explains the
setup, the tests, and the few rules that keep Shortlist reliable and polite. Report security problems privately, as
[SECURITY.md](SECURITY.md) describes.

## Credits

Shortlist was vibe-coded with [Claude Code](https://claude.com/claude-code), Anthropic's coding agent. Claude wrote
the code, tests, and docs in conversation; I decided what to build, tried each change on my own job search, and
said what to fix. [CLAUDE.md](CLAUDE.md) is the brief it worked from: the project's rules and the facts it verified
along the way (API responses, CLI flags, measurements). If you work on Shortlist with Claude Code, it reads that file
too.

Shortlist also ships [htmx](https://htmx.org) (Zero-Clause BSD) and icons adapted from
[Feather](https://feathericons.com) (MIT).

## License

[MIT](LICENSE)
