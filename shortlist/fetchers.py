"""Fetch open jobs from public job board APIs (FETCHERS, below) and normalize them into Job.

Fields parsed here are only those seen in the saved responses under tests/fixtures/.
"""
import hashlib
import html
import logging
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import httpx
from pydantic import BaseModel

from .polite import USER_AGENT, Blocked, Polite

log = logging.getLogger(__name__)

MAX_DESCRIPTION_CHARS = 8000
_BLOCK_TAG = re.compile(r"<\s*(?:br|li|/p|/div|/li|/h[1-6]|/tr)\b[^>]*>", re.I)
_TAG = re.compile(r"<[^>]+>")


class Job(BaseModel):
    ats: str
    slug: str
    job_id: str
    company: str
    title: str
    location: str
    remote: bool
    url: str
    description: str
    detail_url: str = ""  # set when the description is only a listing note and the full text can be fetched here

    @property
    def key(self) -> str:
        return f"{self.ats}:{self.slug}:{self.job_id}"

    @property
    def role_hash(self) -> str:
        """Same company, title and description text: the same role posted in several locations."""
        return hashlib.sha1("\n".join([self.ats, self.slug, self.title, self.description]).encode()).hexdigest()


def clean_text(s: str) -> str:
    s = re.sub(r"[^\S\n]+", " ", s)  # collapse spaces, tabs and nbsp, keep newlines
    return re.sub(r"\s*\n\s*", "\n", s).strip()


def html_to_text(s: str) -> str:
    return clean_text(html.unescape(_TAG.sub("", _BLOCK_TAG.sub("\n", s))))


def _job(ats, slug, job_id, company, title, locations, workplace_type, url, description, detail_url="") -> Job:
    location = "; ".join(loc.strip() for loc in locations if loc and loc.strip())
    remote = workplace_type.lower() == "remote" or "remote" in location.lower()
    return Job(ats=ats, slug=slug, job_id=str(job_id), company=company.strip() or slug, title=title.strip(),
               location=location, remote=remote, url=url, description=description[:MAX_DESCRIPTION_CHARS],
               detail_url=detail_url)


def parse_greenhouse(data: dict, slug: str) -> list[Job]:
    """With `content` (entity-escaped HTML, so unescaped once) the description is filled in; without it, the
    description is fetched later from the single-job API, only for new jobs that pass the filters."""
    return [_job("greenhouse", slug, j["id"], j.get("company_name") or slug, j["title"],
                 [(j.get("location") or {}).get("name", "")], "", j["absolute_url"],
                 html_to_text(html.unescape(j.get("content") or "")),
                 detail_url="" if j.get("content") else f"https://job-boards.greenhouse.io/{slug}/jobs/{j['id']}")
            for j in data["jobs"]]


def parse_lever(data: list, slug: str) -> list[Job]:
    jobs = []
    for j in data:
        cats = j.get("categories") or {}
        lists = "\n".join(f"{item.get('text', '')}\n{html_to_text(item.get('content', ''))}" for item in j.get("lists") or [])
        description = clean_text("\n".join([j.get("descriptionPlain") or "", lists, j.get("additionalPlain") or ""]))
        jobs.append(_job("lever", slug, j["id"], slug, j["text"], cats.get("allLocations") or [cats.get("location") or ""],
                         j.get("workplaceType") or "", j["hostedUrl"], description))
    return jobs


def parse_ashby(data: dict, slug: str) -> list[Job]:
    # `isRemote` is true for Hybrid jobs too, so remote comes from workplaceType / location text instead.
    return [_job("ashby", slug, j["id"], slug, j["title"],
                 [j.get("location") or ""] + [s.get("location") or "" for s in j.get("secondaryLocations") or []],
                 j.get("workplaceType") or "", j["jobUrl"], clean_text(j.get("descriptionPlain") or ""))
            for j in data["jobs"] if j.get("isListed", True)]


def parse_workday(data: dict, slug: str) -> list[Job]:
    """One page of a Workday job list; `slug` is "<tenant>.<wdN>/<site>". The full description is on each job's page."""
    host, site = slug.split("/", 1)
    jobs = []
    for j in data["jobPostings"]:
        # Rare entries without a job page (seen deep in NVIDIA's list) or a title (12 on 4 of 1,551 boards).
        if not j.get("externalPath") or not j.get("title"):
            continue
        path = j["externalPath"]  # /job/<location>/<title>_<requisition id>
        url = f"https://{host}.myworkdayjobs.com/{site}{path}"
        jobs.append(_job("workday", slug, path.rsplit("_", 1)[-1], host.split(".")[0], j["title"],
                         [j.get("locationsText") or ""], "", url, "", detail_url=url))
    return jobs


def parse_workable(data: dict, slug: str) -> list[Job]:
    jobs = []
    for j in data["jobs"]:
        places = [", ".join(p for p in (loc.get("city"), loc.get("region"), loc.get("country")) if p)
                  for loc in j.get("locations") or [] if not loc.get("hidden")]
        places = places or [", ".join(p for p in (j.get("city"), j.get("state"), j.get("country")) if p)]
        jobs.append(_job("workable", slug, j["shortcode"], data.get("name") or slug, j["title"], places,
                         "remote" if j.get("telecommuting") else "", j["url"], html_to_text(j.get("description") or "")))
    return jobs


def parse_amazon(data: dict, slug: str) -> list[Job]:
    """Amazon search results. Every query maps to the slug "amazon", so a job found by two queries is stored once
    (SHARED_SLUG)."""
    jobs = []
    for j in data["jobs"]:
        text = "\n\n".join([j.get("description") or "", "Basic qualifications:<br/>" + (j.get("basic_qualifications") or ""),
                            "Preferred qualifications:<br/>" + (j.get("preferred_qualifications") or "")])
        jobs.append(_job("amazon", "amazon", j["id_icims"], "Amazon", j["title"],
                         [j.get("normalized_location") or j.get("location") or ""], "",
                         "https://www.amazon.jobs" + j["job_path"], html_to_text(text)))
    return jobs


def parse_rippling(data: list, slug: str) -> list[Job]:
    """A Rippling board lists a job once per location, with the same uuid; those rows become one job. The list has no
    descriptions: each job's description comes from the single-job API, only for new jobs that pass the filters."""
    places, first = defaultdict(list), {}
    for j in data:
        first.setdefault(j["uuid"], j)
        places[j["uuid"]].append((j.get("workLocation") or {}).get("label") or "")
    return [_job("rippling", slug, uuid, slug, j["name"], places[uuid], "", j["url"], "", detail_url=j["url"])
            for uuid, j in first.items()]


def parse_bamboohr(data: dict, slug: str) -> list[Job]:
    """A BambooHR board (<slug>.bamboohr.com/careers). Places are in `atsLocation` or else `location`; both are often
    empty, and the single-job API then gives the place along with the description."""
    jobs = []
    for j in data["result"]:
        loc = j.get("atsLocation") or {}
        loc = loc if any(loc.get(k) for k in ("city", "state", "province", "country")) else j.get("location") or {}
        place = ", ".join(p for p in (loc.get("city"), loc.get("state") or loc.get("province"), loc.get("country")) if p)
        url = f"https://{slug}.bamboohr.com/careers/{j['id']}"
        jobs.append(_job("bamboohr", slug, j["id"], slug, j["jobOpeningName"], [place], "", url, "", detail_url=url))
    return jobs


# Country codes as academic job feeds give them (AcademicJobsOnline's ads:Country; "Singapore (SG)" at the end of a
# Madgex place), spelled out so location filters that name countries ("united kingdom", "switzerland") match them.
COUNTRY_NAMES = {
    "US": "United States", "CA": "Canada", "GB": "United Kingdom", "IE": "Ireland", "AU": "Australia",
    "NZ": "New Zealand", "SG": "Singapore", "JP": "Japan", "KR": "South Korea", "IN": "India", "CN": "China",
    "HK": "Hong Kong", "TW": "Taiwan", "MO": "Macau", "DE": "Germany", "FR": "France", "NL": "Netherlands",
    "BE": "Belgium", "LU": "Luxembourg", "CH": "Switzerland", "AT": "Austria", "IT": "Italy", "ES": "Spain",
    "PT": "Portugal", "DK": "Denmark", "SE": "Sweden", "NO": "Norway", "FI": "Finland", "IS": "Iceland",
    "PL": "Poland", "CZ": "Czech Republic", "SK": "Slovakia", "HU": "Hungary", "RO": "Romania", "BG": "Bulgaria",
    "GR": "Greece", "CY": "Cyprus", "MT": "Malta", "EE": "Estonia", "LV": "Latvia", "LT": "Lithuania",
    "SI": "Slovenia", "HR": "Croatia", "RS": "Serbia", "UA": "Ukraine", "RU": "Russia", "TR": "Turkey",
    "IL": "Israel", "AE": "United Arab Emirates", "QA": "Qatar", "SA": "Saudi Arabia", "EG": "Egypt",
    "ZA": "South Africa", "BR": "Brazil", "MX": "Mexico", "AR": "Argentina", "CL": "Chile", "CO": "Colombia",
    "VN": "Vietnam", "TH": "Thailand", "MY": "Malaysia", "ID": "Indonesia", "PH": "Philippines", "PK": "Pakistan",
    "BD": "Bangladesh", "LK": "Sri Lanka",
}


def _place(*parts: str) -> str:
    """Non-empty parts, each once: AJO can name the country as the state ("Kyiv, Ukraine, UA")."""
    return ", ".join(dict.fromkeys(p.strip() for p in parts if p and p.strip()))


def _feed_items(text: str) -> list[dict[str, str]]:
    """The items of an RSS 2.0 or RSS 1.0 (RDF) feed, each as {child element name without namespace: text}."""
    return [{child.tag.rsplit("}", 1)[-1]: (child.text or "").strip() for child in item}
            for item in ET.fromstring(text).iter() if item.tag.rsplit("}", 1)[-1] == "item"]


# UTF-8 bytes read one character each: "Ã³" for "ó". 10 of 257 AcademicJobsOnline ads (2026-12-04) write characters
# that way, one reference per byte ("Ram&#xC3;&#xB3;n", "Universit&#xC3;&#xA4;t"), in titles, universities, and texts.
_UTF8_AS_LATIN1 = re.compile("[\xc2-\xdf][\x80-\xbf]|[\xe0-\xef][\x80-\xbf]{2}|[\xf0-\xf4][\x80-\xbf]{3}")


def _ajo_text(s: str) -> str:
    """A field of an AcademicJobsOnline ad with byte-per-character runs decoded back ("Ramón"), and without the
    zero-width spaces one title was wrapped in."""
    def decode(m: re.Match) -> str:
        try:
            return m.group().encode("latin-1").decode("utf-8")
        except UnicodeDecodeError:  # not a UTF-8 sequence after all (overlong or a surrogate): left as it is
            return m.group()
    return _UTF8_AS_LATIN1.sub(decode, s).replace("​", "")


def parse_ajo(text: str) -> list[Job]:
    """AcademicJobsOnline's RSS feed (RSS 1.0): every ad of about the last four weeks (257 on 2026-12-04), with the
    university, department, and place in their own fields (ads:Univ, ads:Dept, ads:City, ads:State, ads:Country) and
    the ad's full text. Every job gets the slug "ajo"."""
    jobs = []
    for item in _feed_items(text):
        item = {key: _ajo_text(value) for key, value in item.items()}
        if not item.get("ID") or not item.get("title"):
            continue
        notes = "\n".join(f"{label}: {item[key]}" for key, label in
                          (("Dept", "Department"), ("Disciplines", "Disciplines"), ("Deadline", "Deadline"))
                          if item.get(key))
        country = item.get("Country", "")
        place = _place(item.get("City", ""), item.get("State", ""), COUNTRY_NAMES.get(country, country))
        # The feed's links escape "&" twice ("Psych&amp;Neuro"); /ajo/jobs/<ID> opens the same ad (checked on 33600).
        jobs.append(_job("ajo", "ajo", item["ID"], item.get("Univ") or "AcademicJobsOnline", item["title"], [place], "",
                         f"https://academicjobsonline.org/ajo/jobs/{item['ID']}",
                         html_to_text(f"{notes}\n\n{item.get('description', '')}")))
    return jobs


def _madgex_place(line: str) -> str:
    """A Madgex place line as the employer typed it, with its country code spelled out ("Canton of Zürich (CH)"). Some
    lines have no code ("Oxford, Oxfordshire"); one ran on after it ("Taipei (TW)-a vibrant city ..."): cut there."""
    m = re.search(r"\s*\(([A-Z]{2})\)", line)
    if m and (m.end() == len(line) or m.group(1) in COUNTRY_NAMES):
        line = f"{line[:m.start()]}, {COUNTRY_NAMES.get(m.group(1), m.group(1))}"
    return _place(*line.split(","))


def parse_madgex(text: str, site: str) -> list[Job]:
    """A Madgex job site's RSS search (the Chronicle of Higher Education's and Science Careers' job sites): the newest
    20 matches, titled "<employer>: <title>", each with a short summary whose last line is the place. The full ad is on
    the job's page, fetched for new jobs that pass the filters. Every job of a site gets the site's name as slug."""
    jobs = []
    for item in _feed_items(text):
        employer, _, title = item.get("title", "").partition(": ")
        if not (m := re.search(r"/job/(\d+)/", item.get("link", ""))) or not title:
            continue
        lines = [line.strip() for line in item.get("description", "").splitlines() if line.strip()]
        url = item["link"].split("?", 1)[0]  # without the feed's tracking parameters
        jobs.append(_job(site, site, m.group(1), employer, title, [_madgex_place(lines[-1] if lines else "")], "", url,
                         "\n".join(lines), detail_url=url))
    return jobs


def parse_rippling_detail(data: dict) -> tuple[str, str]:
    """(description, places) from Rippling's single-job API: the role's text, then the company's."""
    text = data.get("description") or {}
    description = "\n\n".join(html_to_text(text.get(k) or "") for k in ("role", "company") if text.get(k))
    return description, "; ".join(data.get("workLocations") or [])


def parse_bamboohr_detail(data: dict) -> tuple[str, str]:
    """(description, place) from BambooHR's single-job API."""
    job = data["result"]["jobOpening"]
    place = ""
    for loc in (job.get("atsLocation") or {}, job.get("location") or {}):
        parts = [loc.get("city"), loc.get("state") or loc.get("province"), loc.get("country") or loc.get("addressCountry")]
        if place := ", ".join(p for p in parts if p):
            break
    return html_to_text(job.get("description") or ""), place


# Every fetch function takes `known`: the keys of jobs already stored. Paged sources (Workday, Amazon) list newest
# first, so they stop after a page with nothing new; `known=None` asks for a full scan.

def fetch_greenhouse(polite: Polite, slug: str, known: set[str] | None = None) -> list[Job]:
    # Without content the list is ~12x smaller; descriptions come later, only for new jobs that pass the filters.
    return parse_greenhouse(polite.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs").json(), slug)


def fetch_lever(polite: Polite, slug: str, known: set[str] | None = None) -> list[Job]:
    return parse_lever(polite.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"}).json(), slug)


def fetch_ashby(polite: Polite, slug: str, known: set[str] | None = None) -> list[Job]:
    return parse_ashby(polite.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}").json(), slug)


def nothing_new(page: list[Job], known: set[str] | None) -> bool:
    return known is not None and all(job.key in known for job in page)


WORKDAY_PAGE = 20  # the list API's page size (seen in its responses)


def fetch_workday(polite: Polite, slug: str, known: set[str] | None = None) -> list[Job]:
    host, site = slug.split("/", 1)
    url = f"https://{host}.myworkdayjobs.com/wday/cxs/{host.split('.')[0]}/{site}/jobs"
    jobs, total, offset = [], None, 0
    while total is None or offset < total:  # pages past the end wrap around to the first page, so stop at `total`
        data = polite.request("POST", url, json={"appliedFacets": {}, "limit": WORKDAY_PAGE, "offset": offset,
                                                 "searchText": ""}).json()
        total = data["total"] if total is None else total  # only the first page reports the total
        page = parse_workday(data, slug)
        jobs += page
        if not page or nothing_new(page, known):
            break
        offset += WORKDAY_PAGE
    return jobs


def fetch_workable(polite: Polite, slug: str, known: set[str] | None = None) -> list[Job]:
    data = polite.get(f"https://apply.workable.com/api/v1/widget/accounts/{slug}", params={"details": "true"}).json()
    return parse_workable(data, slug)


def fetch_rippling(polite: Polite, slug: str, known: set[str] | None = None) -> list[Job]:
    return parse_rippling(polite.get(f"https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs").json(), slug)


def fetch_bamboohr(polite: Polite, slug: str, known: set[str] | None = None) -> list[Job]:
    return parse_bamboohr(polite.get(f"https://{slug}.bamboohr.com/careers/list").json(), slug)


AMAZON_MAX_RESULTS = 500  # newest first per query; new postings between two runs are far fewer


def fetch_amazon(polite: Polite, query: str, known: set[str] | None = None) -> list[Job]:
    jobs, offset = [], 0
    while offset < AMAZON_MAX_RESULTS:
        data = polite.get("https://www.amazon.jobs/en/search.json",
                          params={"base_query": query, "result_limit": 100, "offset": offset, "sort": "recent"}).json()
        page = parse_amazon(data, query)
        jobs += page
        offset += 100
        if len(page) < 100 or offset >= data.get("hits", 0) or nothing_new(page, known):
            break
    return jobs


AJO_FEED = "https://academicjobsonline.org/ajo?joblist-0-0-0-----rss--"  # the one feed its job list links to


def fetch_ajo(polite: Polite, slug: str, known: set[str] | None = None) -> list[Job]:
    """`ajo:all`: every AcademicJobsOnline ad of about the last four weeks, in one request."""
    return parse_ajo(polite.get(AJO_FEED).text)


MADGEX_HOSTS = {"chronicle": "jobs.chronicle.com", "sciencecareers": "jobs.sciencecareers.org"}


def fetch_chronicle(polite: Polite, query: str, known: set[str] | None = None) -> list[Job]:
    return parse_madgex(polite.get(f"https://{MADGEX_HOSTS['chronicle']}/jobsrss/", params={"keywords": query}).text,
                        "chronicle")


def fetch_sciencecareers(polite: Polite, query: str, known: set[str] | None = None) -> list[Job]:
    return parse_madgex(polite.get(f"https://{MADGEX_HOSTS['sciencecareers']}/jobsrss/",
                                   params={"keywords": query}).text, "sciencecareers")


# "ats:slug" in config.yaml -> fetch function. Workday slugs are "<tenant>.<wdN>/<site>"; Amazon, Chronicle, and Science
# Careers slugs are a search query; AcademicJobsOnline has one feed, `ajo:all`.
FETCHERS = {"greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby, "workday": fetch_workday,
            "workable": fetch_workable, "amazon": fetch_amazon, "rippling": fetch_rippling, "bamboohr": fetch_bamboohr,
            "ajo": fetch_ajo, "chronicle": fetch_chronicle, "sciencecareers": fetch_sciencecareers}
# Sources whose config entry is a search or a feed rather than a board: all their jobs get the source's name as slug,
# so a job that two searches find is stored once.
SHARED_SLUG = ("amazon", "ajo", "chronicle", "sciencecareers")


def describe_error(e: Exception) -> str:
    """One short line for a log message."""
    if isinstance(e, Blocked):
        return e.reason
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code}"
    if isinstance(e, httpx.TimeoutException):
        return "timeout"
    return f"{type(e).__name__}: {e}".splitlines()[0][:200]


def fetch_company(polite: Polite, company: str, known: set[str] | None = None) -> list[Job]:
    ats, _, slug = company.partition(":")
    try:
        if ats not in FETCHERS:
            raise ValueError(f"unknown ATS {ats!r}")
        jobs = FETCHERS[ats](polite, slug, known)
    except Exception as e:  # one company failing must never crash the run
        log.warning("%s: skipped (%s)", company, describe_error(e))
        return []
    log.info("%s: %d jobs", company, len(jobs))
    return jobs


def host_group(company: str) -> str:
    """Boards read from the same paced host: one API per ATS, and one data center per Workday `<tenant>.<wdN>`."""
    ats, _, slug = company.partition(":")
    return f"workday:{slug.split('/')[0].rsplit('.', 1)[-1].lower()}" if ats == "workday" else ats


def fetch_all(companies: list[str], *, known: set[str] | None = None, full_scan: set[str] = frozenset(),
              max_workers: int = 16, timeout: float = 20.0, transport: httpx.BaseTransport | None = None,
              on_board=None) -> list[Job]:
    """Jobs from every board, in the order given. With `known`, paged boards stop at a page with nothing new, except
    boards in `full_scan`, which are read to the end. Boards on the same host are read one after another (that host
    gets one request a second anyway) and different hosts in parallel, so a run takes as long as its busiest host.
    `on_board(company, jobs)`, called from worker threads as each board is read, can save them as it goes."""
    groups = defaultdict(list)
    for company in companies:
        groups[host_group(company)].append(company)
    with httpx.Client(timeout=timeout, transport=transport, headers={"User-Agent": USER_AGENT}) as client, \
            ThreadPoolExecutor(max(1, min(max_workers, len(groups)))) as pool:
        polite = Polite(client)

        def read(group: list[str]) -> dict[str, list[Job]]:
            result = {}
            for company in group:
                result[company] = fetch_company(polite, company, None if company in full_scan else known)
                try:
                    if on_board:
                        on_board(company, result[company])
                except Exception as e:  # the jobs are still returned, and stored at the end of the run
                    log.warning("%s: not saved yet (%s)", company, describe_error(e))
            return result

        found = {c: jobs for result in pool.map(read, groups.values()) for c, jobs in result.items()}
    return [job for company in companies for job in found[company]]
