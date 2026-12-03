"""Find internships and remove duplicates before scoring."""

import argparse
import json
import logging
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, datetime
from itertools import chain, product, zip_longest
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests
import yaml
from bs4 import BeautifulSoup
from jobspy import scrape_jobs

from src.sheets import Application, SheetsError, canonical_url, connect_from_environment, offer_key
from src.shortlist import RankedJob, job_region, normalize, parse_date, rank_candidates


ROOT = Path(__file__).resolve().parents[1]
BOARD_NAMES = {"linkedin": "LinkedIn", "indeed": "Indeed", "glassdoor": "Glassdoor", "google": "Google Jobs"}
DEFAULT_SITES = ("linkedin", "indeed", "glassdoor")
SOURCE_PRIORITY = {"Manual": 3, "Indeed": 2, "LinkedIn": 2, "Glassdoor": 0}
NOT_FOUND_HEADING = re.compile(r"^(?:(?:error|erreur) )?(?:404|page not found|page introuvable|job not found|offre introuvable)\b")
MAX_PAGE_BYTES = 2_000_000
JOBSPY_QUERY_LIMIT = 10


@dataclass(frozen=True)
class Job(Application):
    description: str = ""
    location: str = ""
    direct_url: str = ""
    country: str = ""
    date_posted: date | None = None
    deadline: date | None = None
    start_date: date | None = None
    duration_months: int | None = None
    language_hint: str = ""
    portal_only: bool = False

    @property
    def application_url(self) -> str:
        return self.direct_url or self.url


@dataclass(frozen=True)
class SearchSettings:
    titles: tuple[str, ...]
    locations: tuple[tuple[str, str], ...]  # (country, city)
    fetch_limit: int
    excluded_keywords: tuple[str, ...]
    score_limit: int = 18
    duration_months: int = 6
    start_months: tuple[str, ...] = ("2027-01", "2027-02")
    sites: tuple[str, ...] = DEFAULT_SITES
    hours_old: int = 72

    def narrow(self, title: str | None, city: str | None):
        titles = self.titles
        locations = self.locations
        if title:
            titles = tuple(item for item in titles if item.casefold() == title.strip().casefold())
            if not titles:
                raise ValueError("Choose a title from target_titles in config.yaml.")
        if city:
            locations = tuple(pair for pair in locations if pair[1].casefold() == city.strip().casefold())
            if not locations:
                raise ValueError("Choose a city from locations in config.yaml.")
        return replace(self, titles=titles, locations=locations)

    @classmethod
    def load(cls, path: Path):
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("config.yaml must contain a mapping of settings.")
        titles = text_list(config.get("target_titles"), "target_titles")
        locations = config.get("locations")
        if not isinstance(locations, dict) or not locations:
            raise ValueError("Set locations in config.yaml as a mapping of countries to cities.")
        if not all(isinstance(country, str) and country.strip() for country in locations):
            raise ValueError("Each country in locations must be a nonempty name.")
        country_cities = tuple(
            (country.strip(), city)
            for country, cities in locations.items()
            for city in text_list(cities, f"cities for {country}")
        )
        fetch_limit = positive_int(config.get("fetch_limit", 100), "fetch_limit")
        if "score_limit" not in config and "max_results" in config:
            score_limit = positive_int(config["max_results"], "max_results")
        else:
            score_limit = positive_int(config.get("score_limit", min(18, fetch_limit)), "score_limit")
        if score_limit > fetch_limit:
            raise ValueError("Set score_limit to a value no greater than fetch_limit.")
        preferences = config.get("internship", {})
        if not isinstance(preferences, dict):
            raise ValueError("Set internship preferences as a mapping in config.yaml.")
        duration = positive_int(preferences.get("duration_months", 6), "internship.duration_months")
        months = text_list(preferences.get("start_months", ["2027-01", "2027-02"]), "internship.start_months")
        if not all(re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month) for month in months):
            raise ValueError("Set internship.start_months to months in YYYY-MM format.")
        excludes = text_list(config.get("excluded_keywords", []), "excluded_keywords", allow_empty=True)
        sites = text_list(config.get("sites", list(DEFAULT_SITES)), "sites")
        if any(site not in BOARD_NAMES for site in sites):
            raise ValueError("Set sites to supported JobSpy boards.")
        hours_old = positive_int(config.get("hours_old", 72), "hours_old")
        return cls(titles, country_cities, fetch_limit, excludes, score_limit, duration, months, sites, hours_old)


@dataclass(frozen=True)
class SearchResult:
    jobs: tuple[Job, ...]
    warnings: tuple[str, ...]
    pool_size: int = 0
    ranked: tuple[RankedJob, ...] = ()
    fetched: int = 0
    duplicates: int = 0


def positive_int(value, label: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"Set {label} in config.yaml to a positive whole number.")
    return value


def text_list(value, label: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or not (value or allow_empty) or not all(text(item) for item in value):
        raise ValueError(f"Set {label} to a list of nonempty text values.")
    return tuple(dict.fromkeys(text(item) for item in value))


def text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def valid_url(value) -> str:
    url = text(value)
    try:
        if not url or any(letter.isspace() for letter in url):
            return ""
        canonical_url(url)
        # Reject malformed ports before handing URLs to Requests or Playwright.
        urlsplit(url).port
    except ValueError:
        return ""
    return url


def location_text(value) -> str:
    if isinstance(value, dict):
        return ", ".join(dict.fromkeys(
            part for key in ("city", "state", "country") if (part := text(value.get(key)))
        ))
    return text(value)


def board_job(row: dict, sites: tuple[str, ...], location: str, country: str) -> Job | None:
    site = text(row.get("site")).lower()
    if not site and len(sites) == 1:
        site = sites[0]
    listing_url = valid_url(row.get("job_url"))
    direct_url = valid_url(row.get("job_url_direct"))
    role = text(row.get("title"))
    if site not in sites or not role or not (listing_url or direct_url):
        return None
    posting_id = text(row.get("id"))
    ids = (f"{site}:{posting_id}",) if posting_id.lower() not in {"", "none", "go-none"} else ()
    return Job(
        company=text(row.get("company")), role=role, source=BOARD_NAMES[site],
        url=listing_url or direct_url, alternate_urls=(direct_url,) if direct_url != listing_url and direct_url else (),
        posting_ids=ids, description=text(row.get("description")),
        location=location_text(row.get("location")) or location, direct_url=direct_url,
        country=country, date_posted=parse_date(row.get("date_posted")),
    )


def matching_jobs(settings: SearchSettings, scrape: Callable, warnings: list[str]) -> dict[str, list[Job]]:
    by_board = {BOARD_NAMES[site]: [] for site in settings.sites}
    for title, (country, city) in product(settings.titles, settings.locations):
        location = f"{city}, {country}"
        # JobSpy uses a French Glassdoor storefront for locations without a Moroccan storefront.
        groups = [(settings.sites, country)]
        if country.casefold() == "morocco" and "glassdoor" in settings.sites:
            groups = [(tuple(site for site in settings.sites if site != "glassdoor"), country),
                      (("glassdoor",), "France")]

        def search_group(sites: tuple[str, ...], storefront: str) -> None:
            try:
                results = scrape(
                    site_name=list(sites), search_term=title,
                    google_search_term=f"{title} internship jobs near {location}" if "google" in sites else None,
                    location=location, country_indeed=storefront, job_type="internship",
                    results_wanted=min(JOBSPY_QUERY_LIMIT, settings.fetch_limit),
                    description_format="plain", fetch_description=True,
                    hours_old=settings.hours_old, verbose=None,
                )
            except Exception as error:
                if len(sites) > 1:
                    for site in sites:
                        search_group((site,), storefront)
                else:
                    warnings.append(f"{BOARD_NAMES[sites[0]]} search in {location} failed ({type(error).__name__}).")
                return

            for site in results.attrs.get("errors", {}):
                warnings.append(f"{BOARD_NAMES.get(site, site)} reported a search error in {location}.")
            for row in results.to_dict(orient="records"):
                job = board_job(row, sites, location, country)
                if job is not None:
                    by_board[job.source].append(job)

        for sites, storefront in groups:
            if sites:
                search_group(sites, storefront)
    return by_board


def manual_overrides(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    entries = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(entries, dict):
        raise ValueError("manual_descriptions.yaml must map each URL to its description.")
    overrides = {}
    for url, entry in entries.items():
        if isinstance(entry, str):
            entry = {"description": entry}
        if not valid_url(url) or not isinstance(entry, dict) or not text(entry.get("description")):
            raise ValueError("Each entry in manual_descriptions.yaml needs a job URL and description.")
        overrides[canonical_url(url)] = entry
    return overrides


def read_public_html(url: str) -> tuple[str, bytes]:
    with requests.get(url, timeout=(4, 8), stream=True) as response:
        response.raise_for_status()
        if "html" not in response.headers.get("Content-Type", "").lower():
            raise ValueError("Expected an HTML job listing.")
        page = bytearray()
        for chunk in response.iter_content(16_384):
            page.extend(chunk)
            if len(page) > MAX_PAGE_BYTES:
                raise ValueError("Listing page exceeds the download limit.")
        return response.url, bytes(page)


def public_listing(url: str) -> tuple[str, dict]:
    """Read public HTML without opening a browser or logging in."""
    final, html = read_public_html(url)
    return final, extract_posting(html)


def job_postings(data):
    if isinstance(data, dict):
        types = data.get("@type", [])
        if types == "JobPosting" or isinstance(types, list) and "JobPosting" in types:
            yield data
        yield from job_postings(data.get("@graph"))
    elif isinstance(data, list):
        for item in data:
            yield from job_postings(item)


def extract_posting(html: bytes) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.get_text())
        except ValueError:
            continue
        for posting in job_postings(data):
            description_html = text(posting.get("description"))
            if description_html:
                description = BeautifulSoup(description_html, "html.parser").get_text("\n", strip=True)
                organization = posting.get("hiringOrganization")
                location = posting.get("jobLocation")
                if isinstance(location, list):
                    location = location[0] if location else None
                address = location.get("address") if isinstance(location, dict) else None
                address = address if isinstance(address, dict) else {}
                return {
                    "title": text(posting.get("title")),
                    "company": text(organization.get("name")) if isinstance(organization, dict) else "",
                    "description": description,
                    "location": location_text({
                        "city": address.get("addressLocality"),
                        "state": address.get("addressRegion"),
                        "country": address.get("addressCountry"),
                    }),
                    "date_posted": posting.get("datePosted"),
                    "deadline": posting.get("validThrough"),
                }

    body = soup.select_one("[itemprop='description'], main article, article, main")
    if not body:
        return {}
    for element in body.select("script, style, nav, footer, form"):
        element.decompose()
    heading = soup.find("h1")
    description = body.get_text("\n", strip=True)
    if not heading or len(description.split()) < 35:
        return {}
    return {"title": heading.get_text(" ", strip=True), "description": description}


def manual_jobs(root: Path, fetch: Callable, warnings: list[str]) -> list[Job]:
    path = root / "manual_urls.txt"
    if not path.exists():
        return []
    overrides = manual_overrides(root / "manual_descriptions.yaml")
    jobs = []
    seen = set()
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        url = valid_url(line)
        if not url:
            warnings.append(f"manual_urls.txt line {number} is not a valid HTTP(S) URL.")
            continue
        if urlsplit(url).hostname in {"pfedaba.ma", "www.pfedaba.ma"}:
            warnings.append(f"manual_urls.txt line {number}: paste the original posting URL from PFE Daba.")
            continue
        key = canonical_url(url)
        if key in seen:
            continue
        seen.add(key)

        metadata = overrides.get(key)
        final_url = url
        if metadata is None:
            try:
                final_url, metadata = fetch(url)
            except (ValueError, requests.RequestException):
                metadata = {}
        alternate = valid_url(final_url)
        jobs.append(Job(
            company=text(metadata.get("company")), role=text(metadata.get("title")), source="Manual", url=url,
            location=text(metadata.get("location")), description=text(metadata.get("description")),
            alternate_urls=(alternate,) if alternate and canonical_url(alternate) != key else (),
            country=text(metadata.get("country")), date_posted=parse_date(metadata.get("date_posted")),
            deadline=parse_date(metadata.get("deadline")), start_date=parse_date(metadata.get("start_date")),
            duration_months=metadata.get("duration_months") if type(metadata.get("duration_months")) is int else None,
        ))
    return jobs


def merge_jobs(preferred: Job, other: Job) -> Job:
    return replace(
        preferred,
        company=preferred.company or other.company, role=preferred.role or other.role,
        location=preferred.location or other.location, description=preferred.description or other.description,
        direct_url=(other.direct_url if other.portal_only else "") or preferred.direct_url or other.direct_url,
        country=preferred.country or other.country,
        date_posted=preferred.date_posted or other.date_posted,
        deadline=preferred.deadline or other.deadline,
        start_date=preferred.start_date or other.start_date,
        duration_months=preferred.duration_months or other.duration_months,
        language_hint=preferred.language_hint or other.language_hint,
        portal_only=preferred.portal_only or other.portal_only,
        alternate_urls=tuple(dict.fromkeys(
            url for url in (*preferred.alternate_urls, other.url, *other.alternate_urls)
            if canonical_url(url) != canonical_url(preferred.url)
        )),
        posting_ids=tuple(dict.fromkeys((*preferred.posting_ids, *other.posting_ids))),
    )


def unique_jobs(candidates, logged_identities: set[str]):
    groups = {}
    index_by_identity = {}
    blocked_groups = set()
    for rank, job in enumerate(candidates):
        identities = job.identities
        if key := offer_key(job.company, job.role, job.country):
            identities = identities | {key}
        matches = sorted({index_by_identity[key] for key in identities if key in index_by_identity})
        index = matches[0] if matches else rank
        if not job.sheet_identities.isdisjoint(logged_identities) or blocked_groups.intersection(matches):
            blocked_groups.add(index)
        if matches:
            for match in reversed(matches):
                existing = groups.pop(match)
                if SOURCE_PRIORITY.get(job.source, 1) > SOURCE_PRIORITY.get(existing.source, 1):
                    job = merge_jobs(job, existing)
                else:
                    job = merge_jobs(existing, job)
        groups[index] = job
        if len(matches) > 1:
            for key, group in index_by_identity.items():
                if group in matches:
                    index_by_identity[key] = index
        index_by_identity.update(dict.fromkeys(identities | job.identities, index))
        if key := offer_key(job.company, job.role, job.country):
            index_by_identity[key] = index
    return [groups[index] for index in sorted(groups)
            if index not in blocked_groups and groups[index].sheet_identities.isdisjoint(logged_identities)]


def link_is_dead(url: str) -> bool:
    """Check for confirmed dead pages while tolerating transient errors and bot blocks."""
    try:
        with requests.get(url, stream=True, timeout=(2, 3), allow_redirects=True) as response:
            if response.status_code in {404, 410}:
                return True
            if response.status_code != 200 or "html" not in response.headers.get("Content-Type", "").lower():
                return False
            chunk = next(response.iter_content(16_384), b"")
            soup = BeautifulSoup(chunk, "html.parser")
            return any(NOT_FOUND_HEADING.match(normalize(heading.get_text(" ", strip=True)))
                       for heading in soup.find_all(["title", "h1"]))
    except requests.RequestException:
        return False


def reachable_jobs(jobs: tuple[Job, ...], *, dead: Callable = link_is_dead) -> list[Job]:
    def check(job: Job) -> Job | None:
        if not dead(job.application_url):
            return job
        if not job.portal_only and job.application_url != job.url and not dead(job.url):
            return replace(job, direct_url="")
        return None

    if not jobs:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(jobs))) as executor:
        return [job for job in executor.map(check, jobs) if job is not None]


def search_jobs(
    settings: SearchSettings, logged_identities: set[str], *, root: Path = ROOT,
    manual_only: bool = False, scrape: Callable = scrape_jobs, fetch: Callable = public_listing,
    inria_fetch: Callable | None = None, today: date | None = None,
) -> SearchResult:
    """Gather jobs, combine duplicate listings, and return the ranked shortlist."""
    from src.inria import search_inria

    today = today or datetime.now(ZoneInfo("Africa/Casablanca")).date()
    warnings = []
    manual = manual_jobs(root, fetch, warnings)
    by_board = {}
    if not manual_only:
        by_board = matching_jobs(settings, scrape, warnings)
        by_board["Inria"] = search_inria(settings, today, warnings, fetch=inria_fetch or read_public_html)
    interleaved = (job for group in zip_longest(*by_board.values()) for job in group if job is not None)
    raw = [replace(job, country=job_region(job, settings)) for job in chain(manual, interleaved)]
    candidates = unique_jobs(raw, logged_identities)
    excluded = tuple(keyword.casefold() for keyword in settings.excluded_keywords)
    selected = []
    for job in candidates:
        if any(keyword in job.role.casefold() for keyword in excluded):
            continue
        if (job.source in BOARD_NAMES.values() and job.date_posted
                and (today - job.date_posted).days > (settings.hours_old + 23) // 24):
            continue
        if not job.description:
            if job.source == "Manual":
                warnings.append(f"No description for {job.url}. Add it to manual_descriptions.yaml.")
            else:
                warnings.append(f"No description for {job.url}. Paste the URL and description to include it.")
            continue
        selected.append(job)
    ranked, pool_size = rank_candidates(selected, settings, today)
    return SearchResult(tuple(item.job for item in ranked), tuple(dict.fromkeys(warnings)),
                        pool_size, tuple(ranked), len(raw), len(raw) - len(candidates))


def main() -> None:
    from googleapiclient.errors import HttpError
    from oauthlib.oauth2 import OAuth2Error

    logging.getLogger("jobspy").setLevel(logging.CRITICAL)
    parser = argparse.ArgumentParser(description="Preview internship search results with Sheets deduplication.")
    parser.add_argument("--manual-only", action="store_true", help="Only read links in manual_urls.txt.")
    parser.add_argument("--title", help="Search a single title from config.yaml.")
    parser.add_argument("--location", help="Search a single city from config.yaml.")
    args = parser.parse_args()
    try:
        settings = SearchSettings.load(ROOT / "config.yaml").narrow(args.title, args.location)
        log = connect_from_environment()
        logged = log.logged_identities() if log.initialize(read_only=True) else set()
        result = search_jobs(settings, logged, manual_only=args.manual_only)
    except (HttpError, OAuth2Error, SheetsError, OSError, ValueError, yaml.YAMLError) as error:
        raise SystemExit(f"Search could not finish: {error}") from None

    for warning in result.warnings:
        print(f"Warning: {warning}", file=sys.stderr)
    print(f"Shortlisted {len(result.jobs)} of {result.pool_size} new internship listing(s).")
    for item in result.ranked:
        job = item.job
        print(f"[{job.source}] {job.role or 'Unknown role'} | {job.company or 'Unknown company'}")
        print(f"  {item.region or 'Region unknown'} | {', '.join(item.reasons) or 'No confirmed ranking signals'}")
        print(f"  {job.url}")


if __name__ == "__main__":
    main()
