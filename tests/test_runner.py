import json
import unittest
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import main
from src.applier import ApplicationError, UncertainApplicationError
from src.gemini import GeminiError, GeminiQuotaError, generate_with_flash_fallback
from src.outreach import Outreach, OutreachCopy
from src.scraper import SearchResult
from test_step3 import FIT, JOB, PROFILE, fixture_address


class FallbackTests(unittest.TestCase):
    def test_503_on_flash_retries_same_data_with_flash_lite(self):
        gemini = Mock()
        gemini.generate.side_effect = [GeminiError("Flash unavailable", status_code=503), "fallback result"]
        with self.assertLogs("src.gemini", level="WARNING"):
            result = generate_with_flash_fallback(gemini, "gemini-3.8-flash", OutreachCopy, "instructions", {"job": "data"})
        self.assertEqual(result, "fallback result")
        calls = [item.args for item in gemini.generate.call_args_list]
        self.assertEqual([args[0] for args in calls], ["gemini-3.8-flash", "gemini-3.5-flash-lite"])
        self.assertEqual(calls[0][1:], calls[1][1:])

    def test_no_fallback_for_429_or_for_flash_lite_503(self):
        for model, code in (("gemini-3.8-flash", 429), ("gemini-3.5-flash-lite", 503)):
            gemini = Mock()
            gemini.generate.side_effect = GeminiError("error", status_code=code)
            with self.assertRaises(GeminiError):
                generate_with_flash_fallback(gemini, model, OutreachCopy, "", {})
            gemini.generate.assert_called_once()


class RunnerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.resume = self.root / "resume" / "Data_Engineering_FR.pdf"
        self.resume.parent.mkdir()
        self.resume.touch()
        self.outreach = Outreach(fixture_address("recrutement"), "Candidature", "Bonjour.")
        self.sheets = Mock()
        self.sheets.logged_identities.return_value = {"url:https://example.com/processed"}
        self.sheets.append_daily.side_effect = lambda offers: offers

        for name in ("search_jobs", "reachable_jobs", "score_job", "draft_outreach", "gmail_service", "create_gmail_draft"):
            patcher = patch.object(main, name)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        self.search_jobs.return_value = SearchResult((JOB,), (), fetched=3, duplicates=2)
        self.reachable_jobs.side_effect = list
        self.score_job.return_value = FIT
        self.draft_outreach.return_value = self.outreach
        self.create_gmail_draft.return_value = "draft-1"

    def run_workflow(self, **kwargs):
        self.stdout = StringIO()
        with redirect_stdout(self.stdout), redirect_stderr(StringIO()):
            return main.run(Mock(), {}, PROFILE, Mock(), self.sheets, root=self.root, **kwargs)

    def test_live_run_is_silent_and_creates_gmail_draft_only_after_sheet_write(self):
        self.create_gmail_draft.side_effect = lambda *_, **__: self.sheets.append_daily.assert_called_once() or "draft-1"
        with patch("builtins.input", side_effect=AssertionError("The feeder must never prompt")):
            totals = self.run_workflow()
        self.assertEqual((totals["fetched"], totals["duplicates"], totals["added to Sheets"], totals["Gmail drafts"]),
                         (3, 2, 1, 1))
        self.assertEqual(self.stdout.getvalue(), "")
        self.assertEqual(self.search_jobs.call_args.args[1], self.sheets.logged_identities.return_value)
        self.assertEqual(self.create_gmail_draft.call_args.args[2], self.resume)
        self.assertEqual(self.sheets.update_review.call_args.args[1:], ("Drafted", "Gmail draft ID: draft-1."))

    def test_no_recruiter_keeps_to_apply_without_calling_gmail(self):
        self.score_job.return_value = replace(FIT, recruiter_email=None)
        self.assertEqual(self.run_workflow()["added to Sheets"], 1)
        self.assertEqual(self.sheets.append_daily.call_args.args[0][0].method, "Form")
        self.sheets.update_review.assert_not_called()
        self.gmail_service.assert_not_called()

    def test_missing_gmail_auth_keeps_review_row_with_note(self):
        self.gmail_service.side_effect = ApplicationError("Authorize Gmail first.")
        totals = self.run_workflow()
        self.assertEqual(totals["draft failures"], 1)
        self.assertEqual(totals["added to Sheets"], 1)
        self.assertEqual(self.sheets.update_review.call_args.args[1], "To Apply")
        self.assertIn("Authorize Gmail first", self.sheets.update_review.call_args.args[2])
        self.draft_outreach.assert_not_called()

    def test_uncertain_gmail_result_is_retained_for_manual_review(self):
        self.create_gmail_draft.side_effect = UncertainApplicationError("Check Drafts.")
        self.assertEqual(self.run_workflow()["draft failures"], 1)
        self.assertIn("Check Drafts.", self.sheets.update_review.call_args.args[-1])

    def test_sheet_rejecting_duplicate_prevents_gmail_draft(self):
        self.sheets.append_daily.side_effect = None
        self.sheets.append_daily.return_value = []
        totals = self.run_workflow()
        self.assertEqual(totals["duplicates"], 3)
        self.assertEqual(totals["added to Sheets"], 0)
        self.gmail_service.assert_not_called()

    def test_dead_listings_and_rejected_scores_never_reach_sheets(self):
        self.reachable_jobs.side_effect = None
        self.reachable_jobs.return_value = []
        self.assertEqual(self.run_workflow()["dead links"], 1)
        self.score_job.assert_not_called()
        self.reachable_jobs.side_effect = list
        self.score_job.return_value = replace(FIT, score=6)
        self.run_workflow()
        self.run_workflow()
        self.score_job.assert_called_once()
        self.sheets.append_daily.assert_not_called()
        self.gmail_service.assert_not_called()

    def test_missing_pdf_keeps_qualifying_offer_available_for_review(self):
        self.resume.unlink()
        self.assertEqual(self.run_workflow()["added to Sheets"], 1)
        self.assertIn("PDF unavailable", self.sheets.append_daily.call_args.args[0][0].notes)
        self.gmail_service.assert_not_called()

    def test_dry_run_never_connects_to_sheets_or_gmail_and_reuses_scores(self):
        self.assertEqual(self.run_workflow(dry_run=True)["new scores"], 1)
        self.assertIn("data_engineering | FR | resume/Data_Engineering_FR.pdf", self.stdout.getvalue())
        self.assertEqual(self.run_workflow(dry_run=True)["cached scores"], 1)
        self.score_job.assert_called_once()
        self.assertEqual(self.sheets.mock_calls, [])
        self.gmail_service.assert_not_called()
        self.draft_outreach.assert_not_called()

    def test_gemini_error_does_not_cache_or_log_failed_scoring(self):
        self.score_job.side_effect = [GeminiError("Temporary error."), FIT]
        self.assertEqual(self.run_workflow()["scoring failures"], 1)
        self.sheets.append_daily.assert_not_called()
        self.assertEqual(self.run_workflow()["added to Sheets"], 1)
        self.assertEqual(self.score_job.call_count, 2)

    def test_quota_exhaustion_keeps_already_qualified_results(self):
        self.search_jobs.return_value = SearchResult((JOB, replace(JOB, url="https://example.com/different")), ())
        self.score_job.side_effect = [FIT, GeminiQuotaError("Quota.")]
        totals = self.run_workflow()
        self.assertEqual((totals["added to Sheets"], totals["Gemini quota exhausted"]), (1, 1))

    def test_daily_cli_is_noninteractive_and_dry_cli_never_connects_to_sheets(self):
        (self.root / "config.yaml").write_text("target_titles: [stage data]\nlocations: {Morocco: [Casablanca]}\n")
        (self.root / "profile.json").write_text(json.dumps(PROFILE))
        with (
            patch.object(main, "connect_from_environment") as connect,
            patch.object(main.Gemini, "from_environment"),
            patch.object(main, "ROOT", self.root),
            patch("sys.stdin.isatty", return_value=False),
            patch.object(main, "run", return_value=Counter()) as workflow,
            redirect_stdout(StringIO()),
        ):
            with patch("sys.argv", ["main.py", "--dry-run"]):
                self.assertEqual(main.main(), 0)
                connect.assert_not_called()
                self.assertIsNone(workflow.call_args.args[4])
            with patch("sys.argv", ["main.py"]):
                self.assertEqual(main.main(), 0)
                connect.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
