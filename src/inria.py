"""Read public research internship facts from the Inria job board."""

import re
from dataclasses import replace
from datetime import date
from typing import Callable
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

from src.scraper import Job, SearchSettings
from src.shortlist import has_term, matches_area, normalize, parse_date, track_terms


LIST_URL = "https://jobs.inria.fr/public/classic/fr/offres?filtre=stage-recherche"
DETAIL_PATH = re.compile(r"/public/(?:classic/)?(?:fr|en)/offres/(\d{4}-\d+)/?")
MAX_DETAILS = 15
EXTRA_SKILLS = ("python", "pytorch", "tensorflow", "numpy", "scikit learn", "sql", "traitement du signal")


def field(root, labels: tuple[str, ...]) -> str:
    for node in root.select("li, p, dt"):
        label, separator, value = node.get_text(" ", strip=True).partition(":")
        if separator and normalize(label) in labels:
            if node.name == "dt" and not value.strip():
                sibling = node.find_next_sibling("dd")
                return sibling.get_text(" ", strip=True) if sibling else ""
            return value.strip()
    return ""


def listing_cards(html: bytes, url: str) -> list[Job]:
    soup = BeautifulSoup(html, "html.parser")
    jobs = {}
    for link in soup.select('main a[href]'):
        detail = urljoin(url, link["href"])
        parts = urlsplit(detail)
        found = DETAIL_PATH.fullmatch(parts.path)
        if parts.hostname != "jobs.inria.fr" or not found:
            continue
        card = link.find_parent(class_="job-card") or link.find_parent("li")
        if not card or not link.get_text(strip=True):
            continue
        posting_id = found[1]
        jobs[posting_id] = Job(
            company="Inria", role=link.get_text(" ", strip=True), source="Inria", url=detail,
            country="France", location=field(card, ("ville", "city")),
            deadline=parse_date(field(card, ("date limite pour postuler", "application deadline"))),
            posting_ids=(f"inria:{posting_id}",), portal_only=True,
        )
    if not jobs and not re.search(r"\b0 (offres?|vacanc(?:y|ies)|job openings?)\b", normalize(soup.get_text(" ", strip=True))):
        raise ValueError("Inria list layout changed.")
    return list(jobs.values())


def detail_facts(job: Job, html: bytes) -> Job:
    main = BeautifulSoup(html, "html.parser").find("main")
    if main is None or not main.find("h1"):
        raise ValueError("Inria detail layout changed.")
    metadata = main.find("h2", string=lambda value: value and normalize(value) in {
        "informations generales", "general information",
    })
    if metadata is None:
        raise ValueError("Inria detail metadata is missing.")
    info = metadata.parent
    start = parse_date(field(info, ("date de prise de fonction souhaitee", "start date", "desired start date")))
    deadline = parse_date(field(info, ("date limite pour postuler", "application deadline"))) or job.deadline
    date_posted = parse_date(field(info, ("date de publication", "date posted", "publication date")))
    location = field(info, ("ville", "city")) or job.location
    duration = re.fullmatch(r"(\d+) (?:mois|months?)", normalize(field(info, ("duree de contrat", "contract duration"))))
    duration_months = int(duration[1]) if duration else None

    # Derive skill tags from the role sections and keep the listing text out of storage.
    headings = {
        "contexte et atouts du poste", "mission confiee", "principales activites",
        "competences", "l essentiel pour reussir", "context", "assignment",
        "main activities", "skills", "the keys to success",
    }
    details = " ".join(
        heading.parent.get_text(" ", strip=True)
        for heading in main.find_all("h2") if normalize(heading.get_text(" ", strip=True)) in headings
    )
    normalized = normalize(details)
    words = set(normalized.split())
    french = len(words & {"avec", "dans", "pour", "vous", "des", "les", "une", "est", "aux", "et"})
    english = len(words & {"with", "that", "for", "you", "the", "will", "this", "are", "and", "from"})
    skills = list(dict.fromkeys([
        *track_terms(normalized),
        *(skill for skill in EXTRA_SKILLS if has_term(normalized, skill)),
    ]))
    path = urlsplit(job.url).path.rstrip("/")
    apply_url = ""
    for link in main.select("a[href]"):
        candidate = urljoin(job.url, link["href"])
        parts = urlsplit(candidate)
        if parts.hostname == "jobs.inria.fr" and parts.path.rstrip("/") == f"{path}/postuler":
            apply_url = candidate
            break

    in_english = english > french
    facts = [
        "Inria research internship. Apply through the Inria online portal." if in_english
        else "Stage de recherche à Inria. Candidature sur le portail Inria.",
    ]
    skill_label, start_label, duration_label, unit = (
        ("Skills and topics", "Desired start date", "Duration", "months") if in_english
        else ("Compétences et thèmes", "Date de début souhaitée", "Durée", "mois")
    )
    if skills:
        facts.append(f"{skill_label}: {', '.join(skills)}.")
    if start:
        facts.append(f"{start_label}: {start.isoformat()}.")
    if duration_months:
        facts.append(f"{duration_label}: {duration_months} {unit}.")
    return replace(
        job, location=location, deadline=deadline, start_date=start, date_posted=date_posted,
        duration_months=duration_months, description=" ".join(facts), direct_url=apply_url,
        language_hint="EN" if in_english else "FR" if french > english else "",
        alternate_urls=(apply_url,) if apply_url else (),
    )


def search_inria(settings: SearchSettings, today: date, warnings: list[str], *, fetch: Callable) -> list[Job]:
    areas = [city for country, city in settings.locations if normalize(country) == "france"]
    if not areas:
        return []
    try:
        url, html = fetch(LIST_URL)
        if urlsplit(url).hostname != "jobs.inria.fr":
            raise ValueError("Inria list redirected off-site.")
        cards = listing_cards(html, url)
        if cards and not any(card.location for card in cards):
            raise ValueError("Inria list cities are missing.")
    except (requests.RequestException, ValueError):
        warnings.append("Inria internship list unavailable or its layout changed.")
        return []

    eligible = [
        card for card in cards
        if any(matches_area(card.location, area) for area in areas) and (not card.deadline or card.deadline >= today)
    ]
    eligible.sort(key=lambda card: (-len(track_terms(normalize(card.role))), card.deadline or date.max))
    jobs = []
    failures = consecutive_failures = 0
    for card in eligible[:min(MAX_DETAILS, settings.fetch_limit)]:
        try:
            url, html = fetch(card.url)
            if urlsplit(url).hostname != "jobs.inria.fr":
                raise ValueError("Inria listing redirected off-site.")
            job = detail_facts(card, html)
        except (requests.RequestException, ValueError):
            failures += 1
            consecutive_failures += 1
            if consecutive_failures == 3:
                break
            continue
        consecutive_failures = 0
        jobs.append(job)
    if failures:
        warnings.append(f"Inria could not read {failures} internship detail page(s).")
    return jobs
