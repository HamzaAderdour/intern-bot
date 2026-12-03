"""Persist successful fit scores under all known posting identities."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Callable

from src.scorer import FitScore, verified_recruiter_email
from src.scraper import Job
from src.sheets import offer_key


SCHEMA = """
CREATE TABLE IF NOT EXISTS scores (
    id INTEGER PRIMARY KEY,
    score INTEGER NOT NULL,
    language TEXT NOT NULL,
    reason TEXT NOT NULL,
    track TEXT NOT NULL,
    recruiter_email TEXT
);
CREATE TABLE IF NOT EXISTS identities (
    identity TEXT PRIMARY KEY,
    score_id INTEGER NOT NULL REFERENCES scores(id)
);
"""


class ScoreCache:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
        self.path = path
        with closing(self.connect()) as db:
            db.executescript(SCHEMA)

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=15)

    def evaluate(self, job: Job, score_job: Callable[[], FitScore]) -> tuple[FitScore, bool]:
        identities = set(job.identities)
        if key := offer_key(job.company, job.role, job.country):
            identities.add(key)
        identities = sorted(identities)
        placeholders = ",".join("?" for _ in identities)

        with closing(self.connect()) as db, db:
            # Keep the lookup and successful write together across local runs.
            db.execute("BEGIN IMMEDIATE")
            matched = db.execute(
                f"""SELECT DISTINCT s.id, s.score, s.language, s.reason, s.track, s.recruiter_email
                    FROM identities i JOIN scores s ON s.id = i.score_id
                    WHERE i.identity IN ({placeholders}) ORDER BY s.id""",
                identities,
            ).fetchall()
            if matched:
                score_id, *fields = matched[0]
                fit = FitScore(*fields)
                for duplicate_id, *_ in matched[1:]:
                    db.execute("UPDATE identities SET score_id = ? WHERE score_id = ?", (score_id, duplicate_id))
                    db.execute("DELETE FROM scores WHERE id = ?", (duplicate_id,))
            else:
                fit = score_job()
                score_id = db.execute(
                    "INSERT INTO scores(score, language, reason, track, recruiter_email) VALUES (?, ?, ?, ?, ?)",
                    (fit.score, fit.language, fit.reason, fit.track, fit.recruiter_email),
                ).lastrowid
            db.executemany(
                "INSERT OR IGNORE INTO identities(identity, score_id) VALUES (?, ?)",
                [(identity, score_id) for identity in identities],
            )
        recipient = verified_recruiter_email(job, fit.recruiter_email)
        return replace(fit, recruiter_email=recipient), bool(matched)
