"""freehire.me source: US internships + co-ops (every field) and full-time roles in tech categories.

freehire aggregates ~800k US postings from Workday, Greenhouse, SuccessFactors, iCIMS and more.
Its search API caps paging at offset+limit <= 10,000, so:
  - full sweep (twice a week, its own workflow; ~3 hours because the API throttles sustained use):
    every slice is read completely, splitting a big slice by `source` (each posting has exactly
    one source, so the split never double-counts or skips). Also drops postings that closed.
  - incremental (every refresh, 6-hourly): read each slice newest-first (sort=created_at) only until reaching
    postings already seen, so a regular run is a few dozen requests instead of ~3,000.
State lives in data/freehire_store.json.gz; a full sweep writes data/freehire_full.json.gz, which
the next incremental run adopts.

Usage:  python3 src/freehire.py --full     (full sweep -> freehire_full.json.gz)
        fetch_jobs.py calls update(): incremental, or a full sweep when run locally with no store
Standard library only.
"""
import concurrent.futures as cf
import gzip
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "data" / "freehire_store.json.gz"
FULL = ROOT / "data" / "freehire_full.json.gz"
API = "https://freehire.me/api/v1"
UA = {"User-Agent": "Mozilla/5.0 (job-finder personal script)"}
CAP = 10_000          # the API refuses offset + limit beyond this
PAGE = 100            # the API's max page size
OVERLAP = timedelta(hours=3)  # incremental runs re-read this much before the last run, to be safe

# Full-time roles are kept only in these categories; internships are kept in every category.
TECH_CATEGORIES = [
    "software_engineering", "backend", "frontend", "fullstack", "mobile", "devops", "sre",
    "ml_ai", "ai_engineering", "data_science", "data_engineering", "data_analytics",
    "hardware", "embedded", "engineering_design", "industrial_engineering", "qa", "security",
    "network_engineering", "solutions_engineering",
]
SLICES = [{"employment_type": "internship"}] + [{"category": c} for c in TECH_CATEGORIES]


MIN_GAP = 0.25  # seconds between requests across all threads (~240/min, under the API's 600 limit)
_lock = threading.Lock()
_next = [0.0]


def _pace():
    with _lock:
        wait = _next[0] - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _next[0] = max(_next[0], time.monotonic()) + MIN_GAP


def get(path, params, tries=6):
    url = f"{API}{path}?" + urllib.parse.urlencode({"countries": "us", **params}, doseq=True)
    for i in range(tries):
        _pace()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
                if int(r.headers.get("x-ratelimit-remaining", 100)) < 10:
                    time.sleep(5)
                return json.load(r)
        except urllib.error.HTTPError as e:
            if i == tries - 1:
                raise
            # 429: the API asked us to slow down; honour Retry-After, else wait a minute
            time.sleep(int(e.headers.get("Retry-After") or 60) if e.code == 429 else 3 * (i + 1))
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(3 * (i + 1))


# Since late Nov 2026 the API leaves "url" empty and only gives apply_url, a freehire redirect.
# external_id still names the posting on the employer's hiring system, so for the common systems
# the direct link is rebuilt from it (checked against the redirect targets); others use the redirect.
def _parts(ext, n):
    """'a/b:c' -> pieces split on the first ':' then '/', or None if the shape doesn't match."""
    left, sep, right = ext.partition(":")
    if not sep or not right:
        return None
    bits = left.split("/") + [right]
    return bits if len(bits) == n and all(bits) else None


EMPLOYER_URL = {
    "workday": lambda e: (lambda p: p and f"https://{p[0]}{p[1]}")(e.partition(":")[::2] if ":/" in e else None),
    "oracle": lambda e: (lambda p: p and f"https://{p[0]}/hcmUI/CandidateExperience/en/sites/{p[1]}/job/{p[2]}")(_parts(e, 3)),
    "smartrecruiters": lambda e: (lambda p: p and f"https://jobs.smartrecruiters.com/{p[0]}/{p[1]}")(_parts(e, 2)),
    "paycom": lambda e: (lambda p: p and f"https://www.paycomonline.net/v4/ats/web.php/portal/{p[0]}/jobs/{p[1]}")(_parts(e, 2)),
    "ukg": lambda e: (lambda p: p and f"https://{p[0]}/{p[1]}/JobBoard/{p[2]}/OpportunityDetail?opportunityId={p[3]}")(_parts(e, 4)),
    "paylocity": lambda e: (lambda p: p and f"https://recruiting.paylocity.com/Recruiting/Jobs/Details/{p[1]}")(_parts(e, 2)),
    "icims": lambda e: (lambda p: p and f"https://{p[0]}/jobs/{p[1]}/job")(_parts(e, 2)),
    "greenhouse": lambda e: (lambda p: p and f"https://job-boards.greenhouse.io/{p[0]}/jobs/{p[1]}")(_parts(e, 2)),
    "phenom": lambda e: (lambda p: p and f"https://{p[0]}/us/en/job/{p[1]}")(_parts(e, 2)),
    "careerplug": lambda e: (lambda p: p and f"https://{p[0]}.careerplug.com/jobs/{p[1]}")(_parts(e, 2)),
    "adpmyjobs": lambda e: (lambda p: p and f"https://myjobs.adp.com/{p[0]}/cx/job/{p[1]}")(_parts(e, 2)),
    "dayforce": lambda e: (lambda p: p and f"https://jobs.dayforcehcm.com/en-US/{p[0]}/{p[1]}/jobs/{p[2]}")(_parts(e, 3)),
    "jazzhr": lambda e: (lambda p: p and f"https://{p[0]}.applytojob.com/apply/{p[1]}")(_parts(e, 2)),
    "ukgready": lambda e: (lambda p: p and f"https://{p[0]}/ta/{p[1]}.careers?ShowJob={p[2]}")(_parts(e, 3)),
    "bamboohr": lambda e: (lambda p: p and f"https://{p[0]}.bamboohr.com/careers/{p[1]}")(_parts(e, 2)),
    "ashby": lambda e: (lambda p: p and f"https://jobs.ashbyhq.com/{p[0]}/{p[1]}")(_parts(e, 2)),
    "lever": lambda e: (lambda p: p and f"https://jobs.lever.co/{p[0]}/{p[1]}")(_parts(e, 2)),
    "applitrack": lambda e: (lambda p: p and f"https://www.applitrack.com/{p[0]}/onlineapp/jobpostings/view.asp?AppliTrackJobId={p[1]}")(_parts(e, 2)),
    "workable": lambda e: (lambda p: p and f"https://apply.workable.com/{p[0]}/j/{p[1]}/")(_parts(e, 2)),
    "taleo": lambda e: (lambda p: p and f"https://{p[0]}/careersection/{p[1]}/jobdetail.ftl?job={p[2]}&lang=en")(_parts(e, 3)),
    "manatal": lambda e: (lambda p: p and f"https://www.careers-page.com/{p[0]}/job/{p[1]}")(_parts(e, 2)),
    "hrmdirect": lambda e: (lambda p: p and f"https://apply.clearcompany.com/{p[0]}?jobId={p[1]}")(_parts(e, 2)),
    "applicantpro": lambda e: (lambda p: p and f"https://{p[0]}.applicantpro.com/jobs/{p[1]}")(_parts(e, 2)),
    "isolvedhire": lambda e: (lambda p: p and f"https://{p[0]}.isolvedhire.com/jobs/{p[1]}")(_parts(e, 2)),
    "rippling": lambda e: (lambda p: p and f"https://ats.rippling.com/{p[0]}/jobs/{p[1]}")(_parts(e, 2)),
    "zohorecruit": lambda e: (lambda p: p and f"https://{p[0]}/jobs/Careers/{p[1]}")(_parts(e, 2)),
    "eightfold": lambda e: (lambda p: p and f"https://{p[0]}/careers/job/{p[2]}")(_parts(e, 3)),
    "jobappnetwork": lambda e: (lambda p: p and f"https://apply.jobappnetwork.com/clients/{p[0]}/posting/{p[1]}/")(_parts(e, 2)),
    "paycor": lambda e: (lambda p: p and f"https://recruitingbypaycor.com/career/JobIntroduction.action?clientId={p[0]}&id={p[1]}")(_parts(e, 2)),
    "adp": lambda e: (lambda p: p and len(p) == 3 and all(p) and
                      f"https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html?cid={p[0]}&ccId={p[1]}&jobId={p[2]}")(e.split(":")),
    "linkedin": lambda e: e.isdigit() and f"https://www.linkedin.com/jobs/view/{e}/",
    "dice": lambda e: e.startswith(":") and len(e) > 1 and f"https://www.dice.com/job-detail/{e[1:]}",
    "devglobaljobs": lambda e: e.startswith(":") and len(e) > 1 and f"https://devglobaljobs.com/jobs/detail/{e[1:]}",
}


def employer_url(j):
    """Direct link to the posting: the API's url, else rebuilt from external_id, else the redirect."""
    if j.get("url"):
        return j["url"]
    build = EMPLOYER_URL.get(j.get("source") or "")
    try:
        u = build and build(j.get("external_id") or "")
    except Exception:
        u = None
    if u:
        return u
    return go_url(j.get("public_slug") or "") if j.get("public_slug") else (j.get("apply_url") or "")


def go_url(slug):
    """freehire's redirect to the employer's page (works for every source)."""
    return f"https://freehire.me/api/v1/go/{slug}"


def slim(j):
    """Keep only what the pipeline uses (the raw rows are ~3 KB each)."""
    e = j.get("enrichment") or {}
    r = j.get("reality") or {}
    url = employer_url(j)
    if "utm_" in url:  # freehire tags outbound links; drop its tracking params
        p = urllib.parse.urlsplit(url)
        q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query) if not k.startswith("utm_")]
        url = urllib.parse.urlunsplit(p._replace(query=urllib.parse.urlencode(q)))
    return {
        "slug": j.get("public_slug"), "title": j.get("title") or "", "company": j.get("company") or "",
        "location": j.get("location") or "", "cities": j.get("cities") or [], "url": url,
        "work_mode": j.get("work_mode") or "", "posted_at": (j.get("posted_at") or "")[:10],
        "created_at": (j.get("created_at") or "")[:19], "skills": (j.get("skills") or [])[:25],
        "description": (j.get("description") or "")[:1200], "source": j.get("source") or "",
        "employment_type": e.get("employment_type") or "", "seniority": e.get("seniority") or "",
        "category": e.get("category") or "", "visa_sponsorship": e.get("visa_sponsorship"),
        "years_min": e.get("experience_years_min"), "summary": (e.get("summary") or "")[:300],
        "repost_count": r.get("repost_count"), "mass_posting_count": r.get("mass_posting_count"),
        "fake_freshness": r.get("fake_freshness"),
    }


def total(params):
    return get("/jobs/search", {**params, "limit": 1})["meta"]["total"]


def read_slice(params, stop_before=None):
    """All rows of one slice (<= CAP), newest first. With stop_before, stop at older rows.

    The slice's end comes from the API's own total, not from a short page: under load the API
    sometimes returns a short or empty page in the middle of a slice (the Dec 12 sweep lost a
    quarter of all jobs by stopping there). Such pages are asked for again."""
    rows, offset, want = [], 0, None
    while offset + PAGE <= CAP:
        for attempt in range(4):
            d = get("/jobs/search", {**params, "limit": PAGE, "offset": offset, "sort": "created_at"})
            page = d.get("data") or []
            if want is None:
                want = min((d.get("meta") or {}).get("total", 0), CAP)
            if len(page) == PAGE or offset + len(page) >= want:
                break
            time.sleep(5 * (attempt + 1))  # a short page before the end: ask again
        rows += page
        if not page or offset + len(page) >= want:
            break
        if stop_before and page[-1].get("created_at", "")[:19] < stop_before:
            break
        offset += PAGE
    return rows


def read_complete(params, tries=3):
    """A whole slice, re-read while rows are missing. While freehire adds jobs, paging shifts:
    a page can repeat rows from the last one, and each repeat stands in for a row never returned
    (the Dec 2026 sweeps lost 6-8% this way). Rows from all passes are combined."""
    want = min(total(params), CAP)
    got = {}
    for i in range(1 + tries):
        before = len(got)
        got.update((j["public_slug"], j) for j in read_slice(params))
        if len(got) >= want or (i and len(got) == before):
            break  # complete, or another pass found nothing new
    return list(got.values())


def split_by_source(params):
    """Break a slice bigger than the cap into per-source slices (each posting has one source)."""
    facets = get("/jobs/facets", params)["data"]["facets"].get("source", {})
    return [{**params, "source": s} for s, n in sorted(facets.items(), key=lambda x: -x[1]) if n]


def full_sweep():
    plan, incomplete = [], []
    for s in SLICES:
        n = total(s)
        if n <= CAP:
            plan.append(s)
            continue
        for sub in split_by_source(s):
            if total(sub) > CAP:
                incomplete.append(sub)  # read what the cap allows and report it
            plan.append(sub)
    rows, short = {}, []
    def read(s):
        got = read_complete(s)
        want = min(total(s), CAP)
        if len(got) < 0.97 * want:
            short.append((len(got), want, s))
        return got
    with cf.ThreadPoolExecutor(3) as ex:
        for batch in ex.map(read, plan):
            for j in batch:
                rows[j["public_slug"]] = slim(j)
    if short:  # a slice still well under the API's count: report it instead of losing it quietly
        lost = sum(w - g for g, w, _ in short)
        print(f"  WARNING: {len(short)} slice(s) came back short, about {lost:,} jobs missing:")
        for g, w, s in sorted(short, key=lambda x: x[0] - x[1])[:10]:
            print(f"    {g:,} of {w:,}  {s}")
    return rows, incomplete, len(plan)


def incremental(store, since):
    added = 0
    with cf.ThreadPoolExecutor(3) as ex:
        for batch in ex.map(lambda s: read_slice(s, stop_before=since), SLICES):
            for j in batch:
                if j["public_slug"] not in store:
                    added += 1
                store[j["public_slug"]] = slim(j)
    return added


def _load(path):
    return json.loads(gzip.decompress(path.read_bytes())) if path.exists() else {}


def _save(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(json.dumps(state, separators=(",", ":")).encode(), 6))


def sweep():
    """Full sweep into data/freehire_full.json.gz (run by the twice-weekly workflow)."""
    t, now = time.time(), datetime.now(timezone.utc)
    rows, incomplete, n_slices = full_sweep()
    _save(FULL, {"last_full": now.isoformat(), "last_run": now.isoformat(), "jobs": rows})
    note = f" · {len(incomplete)} slice(s) over the 10k cap, read partially" if incomplete else ""
    print(f"  freehire full sweep: {len(rows):,} jobs from {n_slices} slices{note} ({time.time() - t:.0f}s)")


def update():
    """Refresh the store and return its rows. Never starts a full sweep when FREEHIRE_MODE=incremental."""
    state, full = _load(STORE), _load(FULL)
    # a newer full sweep replaces the store (it also drops postings that have since closed)
    if full and full.get("last_full", "") > state.get("last_full", ""):
        state = full
        print(f"  freehire: adopted full sweep from {full['last_full'][:16]} ({len(full['jobs']):,} jobs)")
    if not state:
        if os.environ.get("FREEHIRE_MODE") == "incremental":
            # no sweep yet: start from the last 2 days of new postings until the full sweep lands
            state = {"last_full": "", "last_run": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(), "jobs": {}}
        else:
            sweep()
            state = _load(FULL)
    t, now = time.time(), datetime.now(timezone.utc)
    since = (datetime.fromisoformat(state["last_run"]) - OVERLAP).strftime("%Y-%m-%dT%H:%M:%S")
    added = incremental(state["jobs"], since)
    state["last_run"] = now.isoformat()
    _save(STORE, state)
    print(f"  freehire incremental: +{added:,} new · {len(state['jobs']):,} total ({time.time() - t:.0f}s)")
    return list(state["jobs"].values())


if __name__ == "__main__":
    sweep() if "--full" in sys.argv else update()
