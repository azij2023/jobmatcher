"""
Live Entry-Level Job Collector & Scraper
TargetMatch AI - Real-time Job Pipeline

Connects directly to live public search feeds:
1. LinkedIn Public Guest Job Endpoint (Past 24h, Entry-level / Internship, India)
2. Remotive Live Public API (Remote Tech / Data & ML jobs eligible for India/Global)
3. Jobicy Remote Jobs API (India and worldwide-eligible roles)

Fetches real job listings posted within the last 1-24 hours, normalizes data,
runs profile scoring, and assigns semantic skill gaps.
"""

import urllib.request
import urllib.parse
import json
import re
import datetime
import html as html_lib
import os
import sys
import threading
import time
from collections import Counter
import xml.etree.ElementTree as ET
import email.utils

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(SCRIPT_DIR)
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from matching.management_roles import has_excluded_title, is_entry_management_title
from matching.experience import meets_early_career_experience_rule, meets_fresher_experience_rule
from matching.scoring import score_job
from llm.analysis import JobAnalyzer
from matching.semantic_gaps import enrich_job_semantic_gaps
from collectors.career_urls import build_linkedin_jobs_url, build_naukri_jobs_url

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

try:
    with open(os.path.join(ROOT_DIR, "profile.json"), "r", encoding="utf-8") as profile_file:
        PROFILE_JOB_FILTERS = json.load(profile_file).get("job_filters", {})
except (OSError, ValueError):
    PROFILE_JOB_FILTERS = {}

EXCLUDE_TITLES = [
    "senior", "sr.", "lead", "principal", "manager", "director", "head of", "vp",
    "staff", "architect", "5+", "6+", "7+", "8+", "10+", " ii", " iii", " iv",
    "-ii", "-iii", "scientist ii", "scientist iii",
    "engineer ii", "engineer iii", "analyst ii", "analyst iii", "specialist ii", "specialist iii",
    "mid-level", "mid level", "experienced"
]

def parse_relative_time_to_hours(time_str: str) -> float | None:
    """Parse a publisher-provided relative age without guessing when it is missing."""
    text = (time_str or "").lower().strip()
    if text in {"just now", "today"}:
        return 0.0

    match = re.search(
        r"(\d+(?:\.\d+)?)\s*(s|sec|second|m|min|minute|h|hr|hour|d|day|w|week)",
        text,
    )
    if not match:
        return None

    amount = float(match.group(1))
    unit = match.group(2)
    if unit.startswith("s"):
        return amount / 3600.0
    if unit.startswith("m"):
        return amount / 60.0
    if unit.startswith("h"):
        return amount
    if unit.startswith("d"):
        return amount * 24.0
    if unit.startswith("w"):
        return amount * 168.0
    return None


def select_queries_for_window(queries, limit, window_hours, now=None):
    """Spread API searches across runs while covering every configured query."""
    if not queries:
        return []
    now = now or datetime.datetime.now(datetime.timezone.utc)
    count = max(1, min(int(limit), len(queries)))
    window = int(now.timestamp() // (window_hours * 3600))
    start = (window * count) % len(queries)
    return [queries[(start + offset) % len(queries)] for offset in range(count)]


def parse_published_datetime(value: str | None) -> datetime.datetime | None:
    """Parse a source publication date (ISO, RFC 2822, Unstop, etc.) and normalize it to UTC."""
    if not value:
        return None
    val_str = str(value).strip()

    # 1. ISO format (e.g. 2026-10-24T12:00:00Z, 2026-10-23T15:30:00+05:30)
    try:
        clean_iso = val_str.replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(clean_iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except (TypeError, ValueError):
        pass

    # 2. RFC 2822 format (e.g. RSS pubDate: 'Fri, 23 Oct 2026 12:30:28 GMT')
    try:
        dt = email.utils.parsedate_to_datetime(val_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except (TypeError, ValueError):
        pass

    # 3. Unstop format (e.g. '2026-10-13 13:00:42 GMT+0530' or '2026-10-13 13:00:42')
    try:
        clean_unstop = re.sub(r'\s*GMT.*', '', val_str).strip()
        dt = datetime.datetime.strptime(clean_unstop, '%Y-%m-%d %H:%M:%S')
        dt = dt.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
        return dt.astimezone(datetime.timezone.utc)
    except (TypeError, ValueError):
        pass

    return None


def get_publication_freshness(
    published_at_value: str | None,
    relative_time: str | None,
    now: datetime.datetime | None = None,
) -> dict | None:
    """Return a real source timestamp or a timestamp derived from source relative time."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)
    else:
        now = now.astimezone(datetime.timezone.utc)
    published_at = parse_published_datetime(published_at_value)
    source = "published_at"

    date_has_time = bool(
        published_at_value and
        re.search(r"[T ]\d{2}:\d{2}", str(published_at_value))
    )
    if published_at is None or (not date_has_time and relative_time):
        age_hours = parse_relative_time_to_hours(relative_time or "")
        if age_hours is None:
            if published_at is None:
                return None
            age_hours = (now - published_at).total_seconds() / 3600.0
        else:
            published_at = now - datetime.timedelta(hours=age_hours)
            source = "relative_time"
    else:
        age_hours = (now - published_at).total_seconds() / 3600.0

    if age_hours < 0:
        return None

    if age_hours < 1:
        label = f"{max(1, round(age_hours * 60))} minutes ago"
    elif age_hours < 24:
        hours = max(1, round(age_hours))
        label = f"{hours} hour{'s' if hours != 1 else ''} ago"
    else:
        days = max(1, round(age_hours / 24))
        label = f"{days} day{'s' if days != 1 else ''} ago"

    return {
        "posted_at": published_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "hours_ago": round(age_hours, 2),
        "relative_time": label,
        "posted_at_source": source,
    }


def is_india_or_worldwide_remote(location: str) -> bool:
    """Limit remote-board results to India or postings explicitly open worldwide."""
    value = (location or "").lower()
    india_terms = ("india", "indian", "apac", "asia pacific", "asia-pacific")
    worldwide_terms = ("worldwide", "anywhere", "global", "all locations", "from anywhere")
    return any(term in value for term in india_terms + worldwide_terms)


def _is_entry_level_listing(title: str, seniority: str, description: str = "") -> bool:
    title_text = (title or "").lower()
    level_text = (seniority or "").lower().replace("-", " ")
    description_text = (description or "").lower()
    combined_text = f"{title_text} {level_text} {description_text}"

    # 1. Reject senior titles and experience requirements above the configured cap.
    if has_excluded_title(title_text, EXCLUDE_TITLES):
        return False
    if has_excluded_title(level_text, ("mid level", "mid-level", "senior", "lead", "principal", "director")) or ("manager" in level_text and not is_entry_management_title(title_text)):
        return False
    max_experience = int(PROFILE_JOB_FILTERS.get("max_experience_years", 4))
    if PROFILE_JOB_FILTERS.get("pure_freshers_only", True):
        if not meets_fresher_experience_rule(combined_text, max_years=max_experience):
            return False
    elif not meets_early_career_experience_rule(combined_text, max_years=max_experience):
        return False

    return True


def _epoch_to_iso(value) -> str | None:
    try:
        timestamp = datetime.datetime.fromtimestamp(float(value), tz=datetime.timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return timestamp.isoformat(timespec="seconds").replace("+00:00", "Z")


def _normalize_seniority(value: str) -> str:
    level = (value or "").strip().lower().replace("-", " ").replace(" ", "_")
    if "intern" in level:
        return "intern"
    if "graduate" in level:
        return "graduate"
    if "associate" in level:
        return "associate"
    if "junior" in level:
        return "junior"
    if "entry" in level:
        return "entry_level"
    if "early_career" in level:
        return "early_career"
    return level


def get_remote_location_label(location: str) -> str:
    value = (location or "").lower()
    if "india" in value or "indian" in value:
        return "Remote (India)"
    if "apac" in value or "asia pacific" in value or "asia-pacific" in value:
        return "Remote (APAC)"
    return "Remote (Worldwide)"


def linkedin_guest_scraping_enabled() -> bool:
    return os.getenv("ENABLE_LINKEDIN_GUEST_SCRAPER", "").strip().lower() in {
        "1", "true", "yes",
    }


def fetch_live_linkedin_jobs(max_queries: int = 3) -> list:
    """
    Fetch verified early-career LinkedIn jobs only when guest scraping is explicitly enabled.
    """
    if not linkedin_guest_scraping_enabled():
        print("[LiveCollector] LinkedIn guest scraping disabled; no request made.")
        return []

    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return []

    priority_queries = ["data analyst India", "data scientist India"][:max(0, max_queries)]
    rotating_limit = max(0, max_queries - len(priority_queries))
    available_queries = [
        "analytics India",
        "associate AI product manager",
        "data product management intern",
        "analytics management trainee",
        "data science project coordinator India",
        "AI program coordinator India",
        "associate data scientist",
        "junior data scientist",
        "junior data analyst",
        "business strategy analyst India",
        "machine learning intern",
        "applied scientist intern",
        "data science intern",
        "ai intern",
        "applied scientist India",
        "decision scientist India",
        "business analyst data India",
        "strategy analyst India",
        "marketing analyst India",
        "operations analyst India",
        "HR analytics analyst India",
        "people analytics analyst India",
        "financial analytics analyst India",
        "financial analyst India",
        "supply chain analyst India",
        "decision science analyst India",
        "quantitative analyst India",
        "forecasting analyst India",
        "time series analyst India",
        "demand planning analyst India",
    ]
    rotating_queries = select_queries_for_window(available_queries, rotating_limit, 1) if rotating_limit else []
    queries = priority_queries + rotating_queries

    rate_limited = threading.Event()

    def fetch_query(q):
        live_jobs = []
        seen = set()
        if rate_limited.is_set():
            return live_jobs
        now = datetime.datetime.now(datetime.timezone.utc)
        params = urllib.parse.urlencode({
            "keywords": q,
            "location": "India",
            "f_TPR": "r432000",  # Match the feed's five-day freshness window.
            "sortBy": "DD",  # most recent postings first
            "start": 0
        })
        url = f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?{params}"

        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=8) as r:
                html = r.read().decode("utf-8", errors="ignore")
                soup = BeautifulSoup(html, "html.parser")
                cards = soup.find_all("li")

                for card in cards:
                    title_el = card.find("h3", class_=re.compile(r"base-search-card__title"))
                    comp_el = card.find("h4", class_=re.compile(r"base-search-card__subtitle"))
                    loc_el = card.find("span", class_=re.compile(r"job-search-card__location"))
                    link_el = card.find("a", class_=re.compile(r"base-card__full-link"))
                    time_el = card.find("time")

                    if not title_el or not link_el:
                        continue

                    raw_title = html_lib.unescape(title_el.get_text(strip=True))
                    company = html_lib.unescape(comp_el.get_text(strip=True)) if comp_el else "Tech Company"
                    loc = html_lib.unescape(loc_el.get_text(strip=True)) if loc_el else "India"
                    clean_link = link_el.get("href", "").split("?")[0]
                    if not clean_link:
                        continue

                    key = f"{company.lower()}::{raw_title.lower()}"
                    if key in seen:
                        continue
                    seen.add(key)

                    lower_t = raw_title.lower()
                    if has_excluded_title(lower_t, EXCLUDE_TITLES):
                        continue

                    time_raw = time_el.get_text(strip=True) if time_el else ""
                    published_raw = time_el.get("datetime") if time_el else None

                    freshness = get_publication_freshness(published_raw, time_raw, now)
                    if freshness is None:
                        continue

                    # Keep the same five-day freshness window used by the search and feed.
                    if freshness.get("hours_ago", 0) > 120.0:
                        continue

                    live_jobs.append({
                        "title": raw_title,
                        "company": company,
                        "location": loc,
                        "url": clean_link or build_linkedin_jobs_url(raw_title, company),
                        "direct_job_url": clean_link,
                        **freshness,
                        "source_type": "LinkedIn",
                        "source_domain": "linkedin.com",
                        "is_post": False,
                    })
        except urllib.error.HTTPError as e:
            print(f"[LiveCollector] Notice while querying LinkedIn '{q}': {e}")
            if e.code == 429:
                rate_limited.set()
        except Exception as e:
            print(f"[LiveCollector] Notice while querying LinkedIn '{q}': {e}")
        finally:
            time.sleep(2.0)

        return live_jobs

    seen, live_jobs = set(), []
    for query in queries:
        for job in fetch_query(query):
            if job['url'] not in seen:
                seen.add(job['url'])
                live_jobs.append(job)
        if rate_limited.is_set():
            break

    # Search terms discover candidates; the public detail page determines eligibility.
    from concurrent.futures import ThreadPoolExecutor
    detail_rejections = Counter()
    rejection_lock = threading.Lock()

    def reject_detail(reason):
        with rejection_lock:
            detail_rejections[reason] += 1
        return None

    def enrich(job):
        try:
            req = urllib.request.Request(job['url'], headers=HEADERS)
            with urllib.request.urlopen(req, timeout=8) as response:
                detail = BeautifulSoup(response.read().decode('utf-8', errors='ignore'), 'html.parser')
            body = detail.select_one('.show-more-less-html__markup')
            if body is None:
                return reject_detail('missing_description')
            description = body.get_text(' ', strip=True)
            if not description:
                return reject_detail('empty_description')
            criteria = {}
            for item in detail.select('.description__job-criteria-item'):
                heading = item.find('h3')
                if heading:
                    value = item.find('span') or item.find('dd')
                    if value:
                        criteria[heading.get_text(' ', strip=True).lower()] = value.get_text(' ', strip=True).lower()
            level = criteria.get('seniority level', '')
            employment = criteria.get('employment type', '')
            if not _is_entry_level_listing(job['title'], level, description):
                return reject_detail('experience_or_seniority')
            internship = ('internship' in level or 'internship' in employment or
                          bool(re.search(r'\b(?:intern|internship|trainee|apprentice)\b', job['title'], re.I)))
            job['raw_description'] = description
            job['seniority'] = _normalize_seniority(level)
            job['is_internship'] = internship
            return job
        except urllib.error.HTTPError as error:
            return reject_detail(f'detail_http_{error.code}')
        except (OSError, ValueError, TypeError):
            return reject_detail('detail_unreadable')

    with ThreadPoolExecutor(max_workers=2) as executor:
        verified = [job for job in executor.map(enrich, live_jobs) if job is not None]
    print(f"[LiveCollector] LinkedIn search candidates={len(live_jobs)}, verified={len(verified)}.")
    if detail_rejections:
        print(f"[LiveCollector] LinkedIn detail rejections: {dict(detail_rejections)}")
    return sorted(verified, key=lambda job: job['hours_ago'])

def fetch_live_jobicy_jobs() -> list:
    """
    Fetches paginated, date-stamped remote data science jobs from Jobicy's public API.
    """
    live_jobs = []
    cursor = None

    for _ in range(5):
        params = {"count": 200}
        if cursor:
            params["cursor"] = cursor
        url = f"https://jobicy.com/api/jobs?{urllib.parse.urlencode(params)}"

        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=15) as response:
                data = json.loads(response.read().decode("utf-8", errors="ignore"))
        except Exception as error:
            print(f"[LiveCollector] Jobicy notice: {error}")
            break

        for job in data.get("jobs", []):
            title = (job.get("jobTitle") or "").strip()
            if not title or has_excluded_title(title.lower(), EXCLUDE_TITLES):
                continue

            level = (job.get("jobLevel") or "").lower()
            entry_level_terms = ("entry", "junior", "intern", "graduate", "associate", "fresher", "early career")
            if any(term in level for term in ("senior", "mid", "lead", "principal", "director")):
                continue
            if not any(term in level for term in entry_level_terms) and not any(
                term in title.lower()
                for term in ("junior", "intern", "graduate", "associate", "trainee", "fresher", "new grad")
            ):
                continue

            source_location = job.get("jobGeo") or ""
            job_url = job.get("url") or ""
            if not job_url or not is_india_or_worldwide_remote(source_location):
                continue

            freshness = get_publication_freshness(job.get("pubDate"), None)
            if freshness is None:
                continue

            company = job.get("companyName") or "Tech Company"
            description = re.sub(r"<[^<]+?>", " ", job.get("jobDescription", ""))
            description = html_lib.unescape(description)
            live_jobs.append({
                "title": title,
                "company": company,
                "location": get_remote_location_label(source_location),
                "url": job_url,
                "direct_job_url": job_url,
                **freshness,
                "source_type": "Jobicy",
                "source_domain": "jobicy.com",
                "raw_description": f"{title} at {company}. {description[:1000]}",
                "is_remote": True,
                "is_post": False
            })

        cursor = data.get("nextCursor")
        if not cursor:
            break

    return live_jobs


def fetch_live_jsearch_jobs() -> list:
    """Fetch India listings from JSearch's multi-publisher jobs API when configured."""
    api_key = os.environ.get("RAPIDAPI_KEY")
    if not api_key:
        print("[LiveCollector] JSearch skipped: configure the RAPIDAPI_KEY repository secret.")
        return []

    queries = (
        "entry level data analyst India",
        "junior data scientist India",
        "machine learning intern India",
        "AI engineer India",
        "associate AI product manager India",
        "analytics management trainee India",
        "data science project coordinator entry level India",
        "strategy analyst India",
        "marketing analyst India",
        "operations analyst India",
        "people analytics analyst India",
        "financial analyst India",
        "finance analyst India",
        "supply chain analytics analyst India",
    )
    live_jobs = []
    for query in select_queries_for_window(queries, os.getenv("JSEARCH_QUERIES_PER_SYNC", "2"), 12):
        params = urllib.parse.urlencode({
            "query": query,
            "page": 1,
            "num_pages": 1,
            "country": "in",
            "date_posted": "week",
        })
        request = urllib.request.Request(
            f"https://jsearch.p.rapidapi.com/search?{params}",
            headers={
                **HEADERS,
                "X-RapidAPI-Key": api_key,
                "X-RapidAPI-Host": "jsearch.p.rapidapi.com",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                data = json.loads(response.read().decode("utf-8", errors="ignore"))
        except urllib.error.HTTPError as error:
            print(f"[LiveCollector] JSearch request failed: HTTP {error.code}.")
            if error.code in {401, 403, 429}:
                break
            continue
        except Exception as error:
            print(f"[LiveCollector] JSearch notice: {error}")
            continue

        for job in data.get("data", []):
            title = (job.get("job_title") or "").strip()
            description = html_lib.unescape(job.get("job_description") or "")
            required_experience = job.get("job_required_experience") or {}
            years = required_experience.get("required_experience_in_months")
            if isinstance(years, (int, float)) and years > 0:
                continue
            no_experience_required = (
                required_experience.get("no_experience_required") is True
                or years == 0
            )
            is_entry_level = (
                _is_entry_level_listing(title, "", description)
                or no_experience_required
            )
            if not title or not is_entry_level:
                continue

            job_url = job.get("job_apply_link") or ""
            if not job_url:
                continue
            country = job.get("job_country") or ""
            remote = job.get("job_is_remote") is True
            location = ", ".join(
                part for part in (
                    job.get("job_city"),
                    job.get("job_state"),
                    country,
                ) if part
            )
            location_unverified = False
            if remote and not location:
                location = "Remote (verify location eligibility)"
                location_unverified = True
            elif not is_india_or_worldwide_remote(location):
                continue

            freshness = get_publication_freshness(job.get("job_posted_at_datetime_utc"), None)
            if freshness is None:
                continue

            company = job.get("employer_name") or "Tech Company"
            live_jobs.append({
                "title": title,
                "company": company,
                "location": location,
                "url": job_url,
                "direct_job_url": job_url,
                **freshness,
                "source_type": "JSearch",
                "source_domain": "jsearch.p.rapidapi.com",
                "job_publisher": job.get("job_publisher"),
                "seniority": "junior",
                "min_years_experience": 0 if no_experience_required else None,
                "location_unverified": location_unverified,
                "raw_description": (
                    f"{title} at {company}. "
                    f"{'No experience required. ' if no_experience_required else ''}"
                    f"{description[:1000]}"
                ),
                "is_remote": remote,
                "is_post": False
            })

    return live_jobs


def fetch_live_himalayas_jobs(max_pages: int = 2) -> list:
    """Search Himalayas' keyless API for remote roles open to India."""
    from collectors.company_pages import is_relevant_role

    live_jobs = []
    seen = set()
    # The search API applies country and timezone eligibility; a blank
    # locationRestrictions array means the role is open worldwide.
    for query in ("data analyst", "data scientist", "business analyst", "machine learning"):
        for page in range(1, max_pages + 1):
            params = {"q": query, "country": "IN", "sort": "recent", "page": page,
                      "ai_training": "hide"}
            url = f"https://himalayas.app/jobs/api/search?{urllib.parse.urlencode(params)}"
            try:
                req = urllib.request.Request(url, headers=HEADERS)
                with urllib.request.urlopen(req, timeout=15) as response:
                    data = json.loads(response.read().decode("utf-8", errors="ignore"))
            except Exception as error:
                print(f"[LiveCollector] Himalayas notice: {error}")
                break

            items = data.get("jobs") or []
            for job in items:
                guid = job.get("guid") or job.get("applicationLink")
                if not guid or guid in seen:
                    continue
                seen.add(guid)
                title = (job.get("title") or "").strip()
                restrictions = job.get("locationRestrictions") or []
                location = ", ".join(restrictions) if restrictions else "Worldwide"
                seniority = " ".join(job.get("seniority") or [])
                description = re.sub(r"<[^<]+?>", " ", job.get("description") or "")
                description = html_lib.unescape(description)
                job_url = job.get("applicationLink") or ""
                published_at = _epoch_to_iso(job.get("pubDate"))
                expires_at = _epoch_to_iso(job.get("expiryDate"))
                if (
                    not title
                    or not job_url
                    or not is_relevant_role(title)
                    or not _is_entry_level_listing(title, seniority, description)
                ):
                    continue

                freshness = get_publication_freshness(published_at, None)
                if freshness is None:
                    continue
                if expires_at and parse_published_datetime(expires_at) <= datetime.datetime.now(datetime.timezone.utc):
                    continue

                company = job.get("companyName") or "Tech Company"
                live_jobs.append({
                    "title": title,
                    "company": company,
                    "location": get_remote_location_label(location),
                    "url": job_url,
                    "direct_job_url": job_url,
                    **freshness,
                    "posted_at_source": "updated_at",
                    "source_type": "Himalayas",
                    "source_domain": "himalayas.app",
                    "seniority": _normalize_seniority(seniority),
                    "raw_description": f"{title} at {company}. {description[:1000]}",
                    "is_remote": True,
                    "is_post": False
                })
            if not items:
                break

    return live_jobs


def fetch_live_adzuna_jobs() -> list:
    """Fetch fresh India listings from Adzuna when API credentials are configured."""
    app_id = os.environ.get("ADZUNA_APP_ID")
    app_key = os.environ.get("ADZUNA_APP_KEY")
    if not app_id or not app_key:
        print("[LiveCollector] Adzuna skipped: configure ADZUNA_APP_ID and ADZUNA_APP_KEY.")
        return []

    queries = (
        "data analyst",
        "data scientist",
        "machine learning engineer",
        "AI engineer",
        "associate data product manager",
        "analytics management trainee",
        "data science project coordinator",
        "strategy analyst",
        "marketing analyst",
        "operations analyst",
        "people analytics analyst",
        "financial analytics analyst",
        "financial analyst",
        "finance analyst",
        "supply chain analyst",
    )
    live_jobs = []
    for query in select_queries_for_window(queries, os.getenv("ADZUNA_QUERIES_PER_SYNC", "3"), 6):
        params = urllib.parse.urlencode({
            "app_id": app_id,
            "app_key": app_key,
            "results_per_page": 50,
            "what": query,
            "where": "India",
            "max_days_old": 7,
            "sort_by": "date",
        })
        url = f"https://api.adzuna.com/v1/api/jobs/in/search/1?{params}"
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=15) as response:
                data = json.loads(response.read().decode("utf-8", errors="ignore"))
        except urllib.error.HTTPError as error:
            print(f"[LiveCollector] Adzuna request failed: HTTP {error.code}.")
            if error.code in {401, 403, 429}:
                break
            continue
        except Exception as error:
            print(f"[LiveCollector] Adzuna notice: {error}")
            continue

        for job in data.get("results", []):
            title = (job.get("title") or "").strip()
            company = (job.get("company") or {}).get("display_name") or "Tech Company"
            location = (job.get("location") or {}).get("display_name") or "India"
            description = html_lib.unescape(job.get("description") or "")
            job_url = job.get("redirect_url") or ""
            if (
                not title
                or not job_url
                or not is_india_or_worldwide_remote(location)
                or not _is_entry_level_listing(title, "", description)
            ):
                continue

            freshness = get_publication_freshness(job.get("created"), None)
            if freshness is None:
                continue

            live_jobs.append({
                "title": title,
                "company": company,
                "location": location,
                "url": job_url,
                "direct_job_url": job_url,
                **freshness,
                "source_type": "Adzuna",
                "source_domain": "adzuna.com",
                "seniority": "junior",
                "raw_description": f"{title} at {company}. {description[:1000]}",
                "is_remote": "remote" in location.lower(),
                "is_post": False
            })

    return live_jobs


def fetch_live_remotive_jobs() -> list:
    """
    Fetches real-time remote tech/data jobs from Remotive public API.
    Filters for worldwide / APAC / India availability and entry-level or junior relevance.
    """
    live_jobs = []
    endpoints = [
        "https://remotive.com/api/remote-jobs?category=data",
        "https://remotive.com/api/remote-jobs?search=intern",
        "https://remotive.com/api/remote-jobs?search=analyst",
        "https://remotive.com/api/remote-jobs?search=data",
    ]
    seen_urls = set()
    now = datetime.datetime.now(datetime.timezone.utc)

    for endpoint in endpoints:
        try:
            req = urllib.request.Request(endpoint, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=10) as r:
                data = json.loads(r.read().decode("utf-8", errors="ignore"))
                for j in data.get("jobs", []):
                    job_url = j.get("url", "")
                    if not job_url or job_url in seen_urls:
                        continue
                    seen_urls.add(job_url)

                    loc = (j.get("candidate_required_location") or "").lower()
                    if not is_india_or_worldwide_remote(loc):
                        continue

                    title = j.get("title", "")
                    if not title or has_excluded_title(title.lower(), EXCLUDE_TITLES):
                        continue

                    company = j.get("company_name", "Tech Company")
                    freshness = get_publication_freshness(
                        j.get("publication_date") or j.get("date_posted"),
                        j.get("relative_time"),
                        now,
                    )
                    if freshness is None:
                        continue
                    clean_desc = re.sub(r'<[^<]+?>', ' ', j.get("description", ""))[:300]

                    live_jobs.append({
                        "title": title,
                        "company": company,
                        "location": get_remote_location_label(loc),
                        "url": job_url,
                        "direct_job_url": job_url,
                        **freshness,
                        "source_type": "Remotive",
                        "source_domain": "remotive.com",
                        "raw_description": f"{title} at {company}. {clean_desc}",
                        "is_remote": True,
                        "is_post": False
                    })
        except Exception as e:
            print(f"[LiveCollector] Remotive notice ({endpoint}): {e}")

    return live_jobs


def fetch_live_unstop_jobs() -> list:
    """Fetch live fresher & internship opportunities from Unstop campus hiring platform."""
    categories = [
        ("jobs", "applied scientist"), ("internships", "applied scientist"),
        ("jobs", "data"), ("jobs", "analyst"), ("jobs", "machine learning"),
        ("internships", "data"), ("internships", "analyst"), ("internships", "ai"),
        ("internships", "machine learning"),
        ("jobs", "business analyst"), ("jobs", "strategy analyst"),
        ("jobs", "marketing analyst"), ("jobs", "operations analyst"),
        ("jobs", "people analytics"), ("jobs", "financial analyst"),
        ("jobs", "supply chain analyst"),
        ("internships", "business analyst"), ("internships", "marketing analyst"),
        ("internships", "operations analyst"), ("internships", "people analytics"),
        ("internships", "financial analyst"), ("internships", "supply chain analyst"),
    ]
    unstop_jobs = []
    seen = set()
    now = datetime.datetime.now(datetime.timezone.utc)

    for opp_type, q in categories:
        url = f"https://unstop.com/api/public/opportunity/search-result?opportunity={opp_type}&searchTerm={urllib.parse.quote(q)}&sortBy=recent&per_page=30"
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=8) as r:
                d = json.loads(r.read().decode('utf-8'))
                for item in d.get('data', {}).get('data', []):
                    job_id = item.get('id')
                    if not job_id or job_id in seen:
                        continue
                    seen.add(job_id)

                    # 1. Hard check: registration must be open and status LIVE
                    if item.get('regn_open') == 0 or item.get('status') != 'LIVE':
                        continue

                    # 2. Hard check: application deadline must NOT have passed
                    end_str = item.get('end_date')
                    if end_str:
                        end_dt = parse_published_datetime(end_str)
                        if end_dt and end_dt < now:
                            continue  # Application closed / deadline passed!

                    title = item.get('title', '').strip()
                    if not title or has_excluded_title(title.lower(), EXCLUDE_TITLES):
                        continue

                    # 3. Real publication timestamp check
                    pub_str = item.get('approved_date') or item.get('updated_at')
                    freshness = get_publication_freshness(pub_str, None, now)
                    if not freshness:
                        continue
                    elif freshness['hours_ago'] > 720.0:
                        # Exclude listings older than 30 days
                        continue

                    company = ((item.get('organisation') or {}).get('name') or "").strip()
                    if not company or company.lower() in ["tech company", "other organization not listed here", "unknown"]:
                        continue  # Must be an identified, verified company
                    job_url = item.get('seo_url') or (f"https://unstop.com/jobs/{job_id}" if opp_type == "jobs" else f"https://unstop.com/internships/{job_id}")
                    if not job_url.startswith('https://unstop.com/'):
                        continue
                    detail = item.get('jobDetail') or {}
                    timing = (detail.get('timing') or '').lower()
                    if opp_type == 'jobs' and timing and timing not in {'full_time', 'full-time', 'full time'}:
                        continue
                    places = item.get('locations') or []
                    cities = [place.get('city') for place in places if isinstance(place, dict) and place.get('city')]
                    loc = ', '.join(dict.fromkeys(cities)) or ', '.join(detail.get('locations') or [])
                    if not loc:
                        loc = "Remote (verify location eligibility)" if detail.get('type') == 'wfh' else "Location not specified"
                    source_description = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', html_lib.unescape(item.get('details') or ''))).strip()
                    if not source_description:
                        continue
                    eligibility = item.get('filters') or []
                    fresher_eligible = any(
                        isinstance(entry, dict) and (entry.get('file_name') or '').lower() == 'fresher'
                        for entry in eligibility
                    )
                    min_experience = detail.get('min_experience')
                    max_experience = detail.get('max_experience')
                    if not isinstance(min_experience, int) or min_experience < 0:
                        min_experience = None
                    if not isinstance(max_experience, int) or max_experience < 0:
                        max_experience = None
                    if fresher_eligible and min_experience is None:
                        min_experience = 0
                    experience_note = " Fresher eligible (Unstop eligibility tag)." if fresher_eligible else ""

                    unstop_jobs.append({
                        "title": title,
                        "company": company,
                        "location": loc,
                        "url": job_url,
                        "direct_job_url": job_url,
                        "source_type": "Unstop",
                        "source_domain": "unstop.com",
                        **freshness,
                        "posted_at_source": "approved_date" if item.get('approved_date') else "updated_at",
                        "deadline": end_str,
                        "raw_description": f"{title} at {company}. {source_description}{experience_note}",
                        "min_years_experience": min_experience,
                        "max_years_experience": max_experience,
                        "experience_source": "publisher" if fresher_eligible or min_experience is not None or max_experience is not None else None,
                        "location_unverified": loc.startswith("Remote (verify") or loc == "Location not specified",
                        "is_internship": opp_type == "internships",
                        "is_post": False
                    })
        except Exception as e:
            print(f"[LiveCollector] Unstop notice ({opp_type}/{q}): {e}")
    return unstop_jobs


def fetch_live_naukri_rss_jobs() -> list:
    """Fetch live entry-level and fresher postings indexed from Naukri.com."""
    query = 'site:naukri.com ("data analyst" OR "data scientist" OR "machine learning" OR "strategy analyst" OR "marketing analyst" OR "operations analyst" OR "people analytics" OR "financial analytics" OR "supply chain analyst") fresher when:7d'
    url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=en-IN&gl=IN&ceid=IN:en"
    jobs = []
    seen = set()
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=10) as r:
            root = ET.fromstring(r.read())
            for item in root.findall('.//item')[:30]:
                raw_title = (item.find('title').text or "").strip()
                pub_el = item.find('pubDate')
                pub_str = pub_el.text.strip() if pub_el is not None and pub_el.text else None
                freshness = get_publication_freshness(pub_str, None, now)
                if not freshness or freshness['hours_ago'] > 168.0:
                    # Discard articles older than 7 days (eliminates 2016 articles!)
                    continue

                parts = [p.strip() for p in raw_title.split(' - ') if p.strip()]
                if not parts:
                    continue
                title = parts[0]
                if title.lower().startswith(('20', '30', '40', '50', '10', '15', 'search', 'jobs')):
                    continue
                if has_excluded_title(title.lower(), EXCLUDE_TITLES):
                    continue

                company = "Tech Company"
                loc = "India"
                if len(parts) >= 3:
                    loc = parts[1]
                    company = parts[2]
                elif len(parts) == 2:
                    company = parts[1].replace("Naukri.com", "").strip() or "Tech Company"

                slug = re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-')
                naukri_url = f"https://www.naukri.com/{slug}-jobs-in-india"
                if naukri_url in seen:
                    continue
                seen.add(naukri_url)

                jobs.append({
                    "title": title,
                    "company": company,
                    "location": loc,
                    "url": naukri_url,
                    "direct_job_url": naukri_url,
                    "source_type": "Naukri",
                    "source_domain": "naukri.com",
                    **freshness,
                    "raw_description": f"{title} at {company} in {loc}. Fresher opportunity listed on Naukri.",
                    "is_post": False
                })
    except Exception as e:
        print(f"[LiveCollector] Naukri feed notice: {e}")
    return jobs


def fetch_live_indeed_rss_jobs() -> list:
    """Fetch live entry-level postings indexed from Indeed India."""
    query = 'site:in.indeed.com ("data analyst" OR "data scientist" OR "machine learning intern" OR "strategy analyst" OR "marketing analyst" OR "operations analyst" OR "people analytics" OR "financial analytics" OR "supply chain analyst") fresher when:7d'
    url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=en-IN&gl=IN&ceid=IN:en"
    jobs = []
    seen = set()
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=10) as r:
            root = ET.fromstring(r.read())
            for item in root.findall('.//item')[:30]:
                raw_title = (item.find('title').text or "").strip()
                title_clean = raw_title.replace(" - Indeed", "").replace(" - Indeed.com", "").strip()
                if any(bad in title_clean.lower() for bad in ["jobs and vacancies", "government vacancy"]):
                    continue
                parts = [p.strip() for p in title_clean.split(' - ') if p.strip()]
                if not parts:
                    continue
                title = parts[0]
                if has_excluded_title(title.lower(), EXCLUDE_TITLES):
                    continue

                pub_el = item.find('pubDate')
                pub_str = pub_el.text.strip() if pub_el is not None and pub_el.text else None
                freshness = get_publication_freshness(pub_str, None, now)
                if not freshness or freshness['hours_ago'] > 168.0:
                    continue

                company = parts[1] if len(parts) > 1 else "Tech Company"
                slug = urllib.parse.quote_plus(title)
                indeed_url = f"https://in.indeed.com/jobs?q={slug}&l=India"
                if indeed_url in seen:
                    continue
                seen.add(indeed_url)

                jobs.append({
                    "title": title,
                    "company": company,
                    "location": "India",
                    "url": indeed_url,
                    "direct_job_url": indeed_url,
                    "source_type": "Indeed",
                    "source_domain": "indeed.com",
                    **freshness,
                    "raw_description": f"{title} at {company}. Fresher opportunity listed on Indeed India.",
                    "is_post": False
                })
    except Exception as e:
        print(f"[LiveCollector] Indeed feed notice: {e}")
    return jobs


def collect_and_score_all_live_jobs(
    include_remotive: bool = True,
    include_himalayas: bool = True,
    include_adzuna: bool = True,
    include_jsearch: bool = True,
    include_linkedin: bool = True,
    include_unstop: bool = True,
) -> list:
    """
    Runs multi-source live collection (LinkedIn, Naukri, Unstop, Indeed, Remotive, Jobicy),
    deduplicates, matches with user profile, scores fit, and attaches semantic skill gaps.
    """
    profile_path = os.path.join(ROOT_DIR, "profile.json")
    if os.path.exists(profile_path):
        with open(profile_path, "r", encoding="utf-8") as f:
            profile = json.load(f)
    else:
        profile = {"target_level": "fresher", "locations": {"require_india_only": False}}

    print("[LiveCollector] Fetching from verified platforms (Multi-Channel, Company Portals, Unstop, LinkedIn, Remotive, Jobicy)...")
    from collectors.company_pages import fetch_company_jobs
    from collectors.multi_channel_collector import fetch_all_channel_jobs, is_unverified_rss_job
    raw_company = fetch_company_jobs()
    raw_unstop = fetch_live_unstop_jobs() if include_unstop else []
    raw_linkedin = fetch_live_linkedin_jobs() if include_linkedin else []
    raw_multi_channel = fetch_all_channel_jobs()
    raw_remotive = fetch_live_remotive_jobs() if include_remotive else []
    raw_jobicy = fetch_live_jobicy_jobs()
    raw_himalayas = fetch_live_himalayas_jobs() if include_himalayas else []
    raw_adzuna = fetch_live_adzuna_jobs() if include_adzuna else []
    raw_jsearch = fetch_live_jsearch_jobs() if include_jsearch else []
    all_raw = raw_company + raw_unstop + raw_linkedin + raw_multi_channel + raw_remotive + raw_jobicy + raw_himalayas + raw_adzuna + raw_jsearch

    source_status = (
        ("Company portals", raw_company, True), ("Unstop", raw_unstop, include_unstop),
        ("LinkedIn", raw_linkedin, include_linkedin), ("RemoteOK", raw_multi_channel, True),
        ("Remotive", raw_remotive, include_remotive), ("Jobicy", raw_jobicy, True),
        ("Himalayas", raw_himalayas, include_himalayas), ("Adzuna", raw_adzuna, include_adzuna),
        ("JSearch", raw_jsearch, include_jsearch),
    )
    def source_summary(name, items, due):
        if name == "Adzuna" and not (os.getenv("ADZUNA_APP_ID") and os.getenv("ADZUNA_APP_KEY")):
            return "Adzuna=disabled (no credentials)"
        if name == "JSearch" and not os.getenv("RAPIDAPI_KEY"):
            return "JSearch=disabled (no credentials)"
        return f"{name}={len(items) if due else 'skipped (cooldown)'}"

    print("[LiveCollector] Source results: " + ", ".join(
        source_summary(name, items, due) for name, items, due in source_status
    ))

    source_counts = Counter(job["source_type"] for job in all_raw)
    print(
        f"[LiveCollector] Retrieved {len(all_raw)} candidates from "
        + ", ".join(f"{source}: {count}" for source, count in sorted(source_counts.items()))
    )

    scored_jobs = []
    seen_keys = set()
    rejection_counts = Counter()
    analyzer = JobAnalyzer()

    for raw in all_raw:
        if is_unverified_rss_job(raw):
            rejection_counts["unverified_rss_search_result"] += 1
            continue
        title = raw["title"].strip()
        company = raw["company"].strip()
        url = raw["url"].strip()

        # Hard guardrail against pseudo-jobs or search landing pages
        c_lower = company.lower()
        t_lower = title.lower()
        u_lower = url.lower()
        if not company or c_lower in ["tech company", "other organization not listed here", "unknown"]:
            rejection_counts["generic_or_missing_company"] += 1
            continue
        if any(bad in t_lower for bad in ["jobs in", "job vacancies", "salary in", "vacancies in", "mba fresher or"]):
            rejection_counts["seo_category_landing_page"] += 1
            continue
        if "indeed.com/jobs?q=" in u_lower or "-jobs-in-india" in u_lower:
            rejection_counts["generic_search_redirect_url"] += 1
            continue

        norm_key = f"{company.lower()}::{title.lower()}"
        if norm_key in seen_keys:
            continue
        seen_keys.add(norm_key)

        loc = raw["location"]
        desc = raw["raw_description"]
        hours_ago = raw["hours_ago"]

        extracted = analyzer.analyze(title, desc)
        scored = score_job({
            **extracted,
            "title": title,
            "company": company,
            "raw_description": desc,
            "location": loc,
            "seniority": raw.get("seniority") or extracted["seniority"],
            "is_internship": raw.get("is_internship", False),
            "hours_ago": hours_ago,
            "url": raw["url"],
            "location_unverified": raw.get("location_unverified", False),
            "experience_source": raw.get("experience_source"),
            "min_years_experience": raw.get("min_years_experience") if raw.get("min_years_experience") is not None else extracted.get("min_years_experience"),
            "max_years_experience": raw.get("max_years_experience") if raw.get("max_years_experience") is not None else extracted.get("max_years_experience"),
        }, profile)

        if scored.get("rejected"):
            rejection_counts[scored.get("rejection_reason", "Unknown match rejection")] += 1
            continue

        final_tier = scored.get("tier") or 2
        final_cat = scored.get("category") or "Data Science"
        final_priority = scored.get("priority") or "Primary"
        final_score = scored.get("final_score") or 0.85
        badge = scored.get("badge") or ("🥇" if final_tier == 1 else ("🥈" if final_tier == 2 else "🥉"))

        linkedin_url = (
            raw.get("direct_job_url")
            if raw["source_domain"] == "linkedin.com"
            else build_linkedin_jobs_url(title, company)
        )
        naukri_url = build_naukri_jobs_url(title)

        job_entry = {
            **extracted,
            "experience_source": raw.get("experience_source"),
            "min_years_experience": raw.get("min_years_experience") if raw.get("min_years_experience") is not None else extracted.get("min_years_experience"),
            "max_years_experience": raw.get("max_years_experience") if raw.get("max_years_experience") is not None else extracted.get("max_years_experience"),
            "title": title,
            "company": company,
            "location": loc,
            "score": round(final_score, 2),
            "tier": final_tier,
            "category": final_cat,
            "priority": final_priority,
            "badge": badge,
            "posted_at": raw["posted_at"],
            "posted_at_source": raw.get("posted_at_source") or raw.get("posted_at", "Direct Channel Feed"),
            "hours_ago": hours_ago,
            "relative_time": raw["relative_time"],
            "url": raw["url"],
            "direct_job_url": raw.get("direct_job_url") or raw["url"],
            "linkedin_url": linkedin_url,
            "naukri_url": naukri_url,
            "company_url": raw.get("company_url") or raw["url"],
            "source_type": raw["source_type"],
            "source_domain": raw["source_domain"],
            "company_job_verified": raw.get("company_job_verified", False),
            "job_publisher": raw.get("job_publisher"),
            "location_unverified": raw.get("location_unverified", False),
            "is_fresher": scored.get("is_fresher", False),
            "is_internship": raw.get("is_internship", False),
            "matched_skills": scored.get("matched_skills", []),
            "missing_skills": scored.get("missing_skills", []),
            "description": desc[:280] + ("..." if len(desc) > 280 else ""),
            "raw_description": desc,
            "contact_email": None,
            "outreach_dm": None,
            "is_post": False,
            "post_author": None,
            "deadline": raw.get("deadline") or raw.get("end_date"),
            "end_date": raw.get("end_date") or raw.get("deadline")
        }

        # Enrich with semantic skill gap analysis
        enrich_job_semantic_gaps(job_entry)
        scored_jobs.append(job_entry)

    # Sort strictly by freshness (lowest hours_ago first)
    scored_jobs.sort(key=lambda j: j.get("hours_ago", 99))
    if rejection_counts:
        print(f"[LiveCollector] Candidate rejections: {dict(rejection_counts)}")
    print(f"[LiveCollector] Successfully scored & processed {len(scored_jobs)} live matching entry-level opportunities.")
    return scored_jobs

if __name__ == "__main__":
    jobs = collect_and_score_all_live_jobs()
    for idx, j in enumerate(jobs[:10], 1):
        safe_title = j['title'].encode('ascii', errors='replace').decode('ascii')
        safe_company = j['company'].encode('ascii', errors='replace').decode('ascii')
        safe_loc = j['location'].encode('ascii', errors='replace').decode('ascii')
        print(f"{idx}. [Tier {j['tier']}] {safe_title} @ {safe_company} ({safe_loc}) - {j['relative_time']} (Score: {int(j['score']*100)}%)")
