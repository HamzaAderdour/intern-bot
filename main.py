"""Find qualifying internships and feed them into Google Sheets."""

import argparse
import json
import logging
import sqlite3
import sys
from collections import Counter
from dataclasses import replace
from pathlib import Path

import yaml
from google.auth.exceptions import GoogleAuthError
from googleapiclient.errors import HttpError
from httplib2 import HttpLib2Error

from src.applier import ApplicationError, create_gmail_draft, gmail_service
from src.gemini import Gemini, GeminiError, GeminiQuotaError
from src.outreach import OUTREACH_MODEL, OutreachError, draft_outreach
from src.resumes import ResumeSelectionError, select_resume
from src.score_cache import ScoreCache
from src.scorer import SCORING_MODEL, score_job
from src.scraper import SearchSettings, reachable_jobs, search_jobs
from src.sheets import ROOT, SheetsError, connect_from_environment


def run(
    settings: SearchSettings, config: dict, profile: dict, gemini: Gemini, sheets=None, *,
    dry_run: bool = False, manual_only: bool = False, root: Path = ROOT,
) -> Counter[str]:
    threshold = config.get("min_score", 7)
    if type(threshold) is not int or not 1 <= threshold <= 10:
        raise ValueError("Set min_score in config.yaml to a whole number from 1 to 10.")

    logged = set()
    if not dry_run:
        if sheets is None:
            raise SheetsError("Connect Google Sheets before starting the feeder.")
        sheets.initialize()
        logged = sheets.logged_identities()

    result = search_jobs(settings, logged, root=root, manual_only=manual_only)
    jobs = reachable_jobs(result.jobs)
    totals = Counter({
        "fetched": result.fetched, "duplicates": result.duplicates, "dead links": len(result.jobs) - len(jobs),
    })
    if result.warnings:
        totals["search notices"] = len(result.warnings)
    if not jobs:
        return totals

    models = config.get("gemini", {})
    cache = ScoreCache(root / ".local" / "score-cache.sqlite3")
    qualified = []
    fits = {}
    for job in jobs:
        if job.application_url != job.url:
            job = replace(job, url=job.application_url, alternate_urls=(*job.alternate_urls, job.url))
        try:
            fit, cached = cache.evaluate(
                job, lambda: score_job(
                    gemini, profile, job, model=models.get("scoring_model", SCORING_MODEL),
                    preferences=config.get("internship"),
                ),
            )
        except GeminiQuotaError:
            totals["Gemini quota exhausted"] += 1
            break
        except GeminiError:
            totals["scoring failures"] += 1
            continue

        totals["cached scores" if cached else "new scores"] += 1
        if fit.score < threshold and not dry_run:
            continue
        try:
            resume = select_resume(config, fit, root)
        except ResumeSelectionError:
            resume = None
        if dry_run:
            shown = resume.relative_to(root) if resume and resume.is_relative_to(root) else resume
            print(f"{job.role or job.url} | {fit.score}/10 | {fit.track} | {fit.language} | "
                  f"{shown or 'PDF unavailable'} ({'cached' if cached else 'new score'})")
            totals["qualifying previews"] += fit.score >= threshold
            continue

        notes = fit.reason if resume else f"{fit.reason} Selected PDF unavailable."
        offer = replace(
            job, score=fit.score, notes=notes, method="Email" if fit.recruiter_email else "Form",
            resume_file=str(resume) if resume else "",
        )
        qualified.append(offer)
        if fit.recruiter_email and resume:
            fits[offer.url] = fit

    if dry_run or not qualified:
        return totals

    accepted = sheets.append_daily(qualified)
    totals["duplicates"] += len(qualified) - len(accepted)
    totals["added to Sheets"] = len(accepted)
    gmail = None
    draft_blocked = ""
    contact = profile["contact"]
    sender = contact.get("gmail_account_email") or contact.get("email", "")
    for offer in accepted:
        if not (fit := fits.get(offer.url)):
            continue
        if not draft_blocked and gmail is None:
            try:
                gmail = gmail_service(root, sender)
            except ApplicationError as error:
                draft_blocked = str(error)
        if draft_blocked:
            totals["draft failures"] += 1
            sheets.update_review(offer, "To Apply", f"Gmail draft unavailable. {draft_blocked}")
            continue
        try:
            outreach = draft_outreach(gemini, profile, offer, fit, model=models.get("outreach_model", OUTREACH_MODEL))
            draft_id = create_gmail_draft(gmail, outreach, Path(offer.resume_file), from_email=sender)
        except (ApplicationError, GeminiError, OutreachError) as error:
            if isinstance(error, GeminiQuotaError):
                draft_blocked = str(error)
            totals["draft failures"] += 1
            sheets.update_review(offer, "To Apply", f"Gmail draft unavailable. {error}")
            continue
        totals["Gmail drafts"] += 1
        sheets.update_review(offer, "Drafted", f"Gmail draft ID: {draft_id}.")
    return totals


def print_summary(totals: Counter[str]) -> None:
    primary = ("fetched", "duplicates", "dead links", "added to Sheets", "Gmail drafts")
    summary = [f"{totals[key]} {key}" for key in primary]
    summary.extend(f"{count} {key}" for key, count in totals.items() if key not in primary and count)
    print("Summary: " + " · ".join(summary))


def main() -> int:
    logging.getLogger("jobspy").setLevel(logging.CRITICAL)
    logging.getLogger("src.gemini").setLevel(logging.ERROR)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Preview scores and CVs without Sheets or Gmail.")
    parser.add_argument("--manual-only", action="store_true", help="Only search links in manual_urls.txt.")
    parser.add_argument("--title", help="Search one title from config.yaml.")
    parser.add_argument("--location", help="Search one city from config.yaml.")
    parser.add_argument("--limit", type=int, help="Lower the shortlist size for this run.")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1.")

    gemini = None
    try:
        config_path = ROOT / "config.yaml"
        settings = SearchSettings.load(config_path).narrow(args.title, args.location)
        if args.limit is not None:
            settings = replace(settings, score_limit=min(settings.score_limit, args.limit))
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        profile = json.loads((ROOT / "profile.json").read_text(encoding="utf-8"))
        sheets = None if args.dry_run else connect_from_environment()
        gemini = Gemini.from_environment(ROOT)
        totals = run(settings, config, profile, gemini, sheets, dry_run=args.dry_run, manual_only=args.manual_only)
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        return 130
    except (GeminiError, SheetsError, GoogleAuthError, HttpError, HttpLib2Error, sqlite3.Error,
            OSError, ValueError, KeyError, yaml.YAMLError) as error:
        detail = f"Google returned HTTP {error.resp.status}." if isinstance(error, HttpError) else str(error)
        print(f"Run ended: {detail}", file=sys.stderr)
        return 1
    finally:
        if gemini is not None:
            gemini.client.close()

    print_summary(totals)
    return int(bool(totals["scoring failures"] or totals["Gemini quota exhausted"] or totals["draft failures"]))


if __name__ == "__main__":
    raise SystemExit(main())
