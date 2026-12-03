import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

from google.genai.errors import ClientError
import yaml

from src.gemini import Gemini, GeminiError, GeminiQuotaError
from src.outreach import OutreachCopy, OutreachError, draft_outreach
from src.resumes import ResumeSelectionError, select_resume
from src.scorer import FitResponse, FitScore, score_job
from src.scraper import Job


def fixture_address(local_part: str) -> str:
    return f"{local_part}@example.com"


PROFILE = {
    "contact": {"name": "Demo Candidate", "email": fixture_address("candidate"), "phone": " ".join(("+1", "202", "555", "0100"))},
    "education": [{"degree": "Engineering", "institution": "Test School", "dates": "2024–2027"}],
    "skills": {"Programming": ["Python", "SQL"]},
    "experience": [{
        "id": "experience-1", "role": "Data Engineering Intern", "organization": "Test Employer",
        "dates": "2025", "bullets": ["Built pipelines with Python.", "Processed 500 test records."],
    }],
    "projects": [{
        "id": "project-1", "title": "Data Project", "bullets": ["Used SQL to prepare samples."],
    }],
    "languages": [{"language": "French", "proficiency": "Fluent"}],
}
JOB = Job("Example Employer", "Stage Data <Engineering>", "Manual", "https://example.com/jobs/1",
          description=f"Pour postuler, écrivez à {fixture_address('recrutement')}. Tests: {fixture_address('no-reply')}.")
FIT = FitScore(8, "FR", "Les compétences correspondent.", "data_engineering", fixture_address("recrutement"))


class ScorerTests(unittest.TestCase):
    def test_scores_with_flash_lite_and_resolves_local_email_reference(self):
        client = Mock()
        client.models.generate_content.return_value = SimpleNamespace(
            text='{"score":8,"language":"FR","track":"data_engineering",'
                 '"reason":"Les compétences correspondent.","recruiter_email":"email_1"}'
        )
        result = score_job(Gemini(client, min_interval=0), PROFILE, JOB)
        self.assertEqual(result, FIT)
        call = client.models.generate_content.call_args.kwargs
        self.assertEqual(call["model"], "gemini-3.5-flash-lite")
        self.assertIn("[email_1]", call["contents"])
        properties = call["config"].response_json_schema["properties"]
        self.assertEqual(set(properties["track"]["enum"]), {"data_engineering", "data_science_ai", "bi_anaplan"})
        self.assertIn("recruiter_email", properties)
        for private in (fixture_address("candidate"), "Demo Candidate", PROFILE["contact"]["phone"], fixture_address("recrutement"), JOB.url):
            self.assertNotIn(private, call["contents"])

    def test_rejects_email_not_in_posting_and_noreply(self):
        gemini = Mock()
        for email in (fixture_address("invented"), "email_2"):
            with self.subTest(email=email):
                gemini.generate.return_value = FitResponse(
                    score=7, language="EN", track="data_science_ai", reason="Relevant skills.", recruiter_email=email,
                )
                self.assertIsNone(score_job(gemini, PROFILE, JOB).recruiter_email)

    def test_keeps_application_address_at_end_of_long_description(self):
        job = replace(JOB, description="Posting details. " * 1_000 + f"Apply at {fixture_address('recruiter')}.")
        gemini = Mock()
        gemini.generate.return_value = FitResponse(
            score=7, language="EN", track="bi_anaplan", reason="Relevant skills.", recruiter_email="email_1",
        )
        self.assertEqual(score_job(gemini, PROFILE, job).recruiter_email, fixture_address("recruiter"))

    def test_invalid_track_and_exhausted_quota_are_controlled_errors(self):
        client = Mock()
        gemini = Gemini(client, min_interval=0)
        client.models.generate_content.return_value = SimpleNamespace(
            text='{"score":8,"language":"EN","track":"unknown","reason":"Relevant skills.","recruiter_email":null}'
        )
        with self.assertRaises(GeminiError):
            score_job(gemini, PROFILE, JOB)
        client.models.generate_content.side_effect = ClientError(429, {"error": {"message": "quota"}})
        with self.assertRaises(GeminiQuotaError):
            score_job(gemini, PROFILE, JOB)


class ResumeSelectionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = yaml.safe_load((Path(__file__).resolve().parents[1] / "config.yaml").read_text())
        (self.root / "resume").mkdir()

    def test_selects_each_configured_cv_by_track_and_language(self):
        for track, prefix in {
            "data_engineering": "Data_Engineering",
            "data_science_ai": "Data_Science_AI",
            "bi_anaplan": "BI_Anaplan",
        }.items():
            for language in ("FR", "EN"):
                with self.subTest(track=track, language=language):
                    expected = self.root / "resume" / f"{prefix}_{language}.pdf"
                    expected.touch()
                    self.assertEqual(select_resume(self.config, replace(FIT, track=track, language=language), self.root), expected)

    def test_uses_fallback_for_missing_match_and_fails_if_fallback_is_missing(self):
        fit = replace(FIT, track="data_science_ai", language="EN")
        with self.assertRaisesRegex(ResumeSelectionError, "Data_Engineering_FR.pdf"):
            select_resume(self.config, fit, self.root)
        default = self.root / "resume" / "Data_Engineering_FR.pdf"
        default.touch()
        self.assertEqual(select_resume(self.config, fit, self.root), default)


class OutreachTests(unittest.TestCase):
    def test_drafts_only_email_in_detected_language_and_uses_local_signature(self):
        gemini = Mock()
        gemini.generate.return_value = OutreachCopy(
            subject="Candidature au stage Data",
            body="Bonjour, j’ai utilisé SQL pour préparer des échantillons.",
            evidence_ids=["project-1-bullet-1"],
        )
        draft = draft_outreach(gemini, PROFILE, JOB, FIT)
        model, schema, _, payload = gemini.generate.call_args.args
        gemini.generate.assert_called_once()
        self.assertEqual(model, "gemini-3.8-flash")
        self.assertEqual(set(schema.model_fields), {"subject", "body", "evidence_ids"})
        self.assertEqual(payload["language"], "FR")
        self.assertNotIn(draft.to, str(payload))
        self.assertNotIn(PROFILE["contact"]["name"], str(payload))
        self.assertTrue(draft.body.endswith(PROFILE["contact"]["name"]))

    def test_rejects_unverified_recipient_and_unsupported_claim(self):
        gemini = Mock()
        with self.assertRaises(OutreachError):
            draft_outreach(gemini, PROFILE, JOB, replace(FIT, recruiter_email=fixture_address("invented")))
        gemini.generate.assert_not_called()
        gemini.generate.return_value = OutreachCopy(
            subject="Application",
            body="I processed 600 test records.",
            evidence_ids=["experience-1-bullet-2"],
        )
        with self.assertRaisesRegex(OutreachError, "unsupported"):
            draft_outreach(gemini, PROFILE, JOB, replace(FIT, language="EN"))


if __name__ == "__main__":
    unittest.main()
