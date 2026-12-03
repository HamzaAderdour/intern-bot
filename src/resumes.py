"""Select and verify an existing PDF for an application."""

from pathlib import Path

from src.scorer import FitScore
from src.sheets import ROOT


DEFAULT_RESUME = "resume/Data_Engineering_FR.pdf"


class ResumeSelectionError(Exception):
    """No usable PDF was found at the requested path."""


def existing_pdf(path: str | Path, root: Path = ROOT) -> Path:
    candidate = root / Path(path).expanduser()
    if candidate.suffix.lower() != ".pdf" or not candidate.is_file():
        raise ResumeSelectionError(f"PDF file not found: {candidate}")
    return candidate


def select_resume(config: dict, fit: FitScore, root: Path = ROOT) -> Path:
    resumes = config.get("resumes", {})
    matched = resumes.get(fit.track, {}).get(fit.language)
    fallback = resumes.get("default", DEFAULT_RESUME)
    if matched and matched != fallback:
        try:
            return existing_pdf(matched, root)
        except ResumeSelectionError:
            pass
    return existing_pdf(fallback, root)
