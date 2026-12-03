"""Rank internship candidates locally and reserve space for both target regions."""

import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.scraper import Job, SearchSettings


TRACK_TERMS = {
    "data engineering": (
        "data engineer", "data engineering", "ingenieur data", "ingenierie des donnees",
        "etl", "elt", "data pipeline", "data warehouse", "airflow", "spark", "dbt", "kafka",
    ),
    "data science / AI": (
        "data scientist", "data science", "machine learning", "deep learning", "intelligence artificielle",
        "artificial intelligence", "ia", "ai", "llm", "computer vision", "vision par ordinateur",
        "apprentissage automatique", "apprentissage profond", "statistique", "statistics", "nlp", "eeg",
    ),
    "BI / Anaplan": (
        "anaplan", "business intelligence", "power bi", "epm", "reporting", "bi", "data analyst",
        "analytics", "tableau", "controle de gestion",
    ),
}
INTERNSHIP_TERMS = ("stage", "stages", "stagiaire", "pfe", "intern", "internship", "internships")
MONTHS = (
    ("janvier", "january"), ("fevrier", "february"), ("mars", "march"), ("avril", "april"),
    ("mai", "may"), ("juin", "june"), ("juillet", "july"), ("aout", "august"),
    ("septembre", "september"), ("octobre", "october"), ("novembre", "november"),
    ("decembre", "december"),
)
AREA_ALIASES = {
    "paris ile de france": ("paris", "ile de france", "palaiseau", "gif sur yvette", "saclay",
                            "versailles", "issy les moulineaux", "evry", "velizy"),
    "lyon": ("lyon", "villeurbanne"),
}


def normalize(value: str) -> str:
    ascii_value = unicodedata.normalize("NFKD", value.casefold()).encode("ascii", "ignore").decode("ascii")
    return " ".join(re.findall(r"[a-z0-9]+", ascii_value))


def has_term(normalized: str, term: str) -> bool:
    return f" {term} " in f" {normalized} "


def track_terms(value: str) -> list[str]:
    return list(dict.fromkeys(term for terms in TRACK_TERMS.values() for term in terms if has_term(value, term)))


def parse_date(value) -> date | None:
    if value is None:
        return None
    raw = str(value).strip()
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:\b|T)", raw)
    if match:
        parts = match.groups()
    else:
        match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", raw)
        if not match:
            return None
        day, month, year = match.groups()
        parts = year, month, day
    try:
        return date(*(int(part) for part in parts))
    except ValueError:
        return None


def matches_area(location: str, city: str) -> bool:
    normalized = normalize(location)
    area = normalize(city)
    return bool(area) and any(has_term(normalized, alias) for alias in AREA_ALIASES.get(area, (area,)))


def job_region(job: "Job", settings: "SearchSettings") -> str:
    location = normalize(job.location)
    for country, terms in {
        "Morocco": ("morocco", "maroc"),
        "France": ("france",),
    }.items():
        if any(has_term(location, term) for term in terms):
            return country
    # A named city is stronger evidence than the JobSpy search location.
    for country, city in settings.locations:
        if matches_area(job.location, city):
            return country
    return {"maroc": "Morocco", "morocco": "Morocco", "ma": "Morocco",
            "france": "France", "fr": "France"}.get(normalize(job.country), job.country)


def start_matches(job: "Job", target_months: tuple[str, ...], normalized: str) -> bool:
    if job.start_date:
        return job.start_date.strftime("%Y-%m") in target_months
    for target in target_months:
        year, month = target.split("-")
        if any(has_term(normalized, f"{label} {year}") for label in MONTHS[int(month) - 1]):
            return True
        if re.search(rf"\b{year}-{month}\b", job.description):
            return True
    return False


def duration_matches(job: "Job", target: int, normalized: str) -> bool:
    if job.duration_months is not None:
        return job.duration_months == target
    for lower, upper in re.findall(r"\b(\d+) (?:a |to )?(\d+) (?:mois|months?)\b", normalized):
        if int(lower) <= target <= int(upper):
            return True
    return bool(re.search(rf"\b{target} (?:mois|months?)\b", normalized)) or (
        target == 6 and any(has_term(normalized, term) for term in ("six mois", "six month", "six months"))
    )


@dataclass(frozen=True)
class RankedJob:
    job: "Job"
    region: str
    points: int
    reasons: tuple[str, ...]


def rank_job(job: "Job", settings: "SearchSettings", today: date) -> RankedJob:
    title = normalize(job.role)
    description = normalize(job.description)
    title_tracks = track_terms(title)
    detail_tracks = track_terms(description)
    points = 0
    reasons = []
    for weight, reason in (
        (7 if title_tracks else 2 if detail_tracks else 0,
         "track keywords: " + ", ".join((title_tracks or detail_tracks)[:3])),
        (3 if job.source == "Inria" or any(has_term(f"{title} {description}", term)
                                           for term in INTERNSHIP_TERMS) else 0, "explicit internship"),
        (2 if start_matches(job, settings.start_months, description) else 0, "target start month"),
        (2 if duration_matches(job, settings.duration_months, description) else 0, "target duration"),
    ):
        if weight:
            points += weight
            reasons.append(reason)
    if job.date_posted:
        age = (today - job.date_posted).days
        if 0 <= age <= 30:
            points += 2 if age <= 7 else 1
            reasons.append("posted in the last 7 days" if age <= 7 else "posted in the last 30 days")
    return RankedJob(job, job_region(job, settings), points, tuple(reasons))


def reserve_regions(ranked: list[RankedJob], limit: int) -> list[RankedJob]:
    if limit < 2:
        return ranked[:limit]
    morocco = min(limit - 1, (2 * limit + 1) // 3)
    quotas = {"Morocco": morocco, "France": limit - morocco}
    selected = set()
    for index, candidate in enumerate(ranked):
        if quotas.get(candidate.region, 0) > 0:
            selected.add(index)
            quotas[candidate.region] -= 1
    for index in range(len(ranked)):
        if len(selected) == limit:
            break
        selected.add(index)
    return [ranked[index] for index in sorted(selected)]


def rank_candidates(jobs: list["Job"], settings: "SearchSettings", today: date) -> tuple[list[RankedJob], int]:
    ranked = [rank_job(job, settings, today) for job in jobs if not job.deadline or job.deadline >= today]
    ranked.sort(key=lambda item: (item.points, item.job.date_posted or date.min), reverse=True)
    pool = reserve_regions(ranked, settings.fetch_limit)
    return reserve_regions(pool, settings.score_limit), len(pool)
