import tempfile
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

from src.sheets import (
    HEADERS, Application, SheetsError, SheetsLog, canonical_url, find_oauth_client, google_credentials,
)


TODAY = date(2026, 12, 3)
DIVIDER = f"📅 {TODAY} — New Offers"
TAB = {"title": "Applications", "sheetId": 7, "gridProperties": {"rowCount": 1000}}


class SheetsLogTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.service = Mock()
        self.spreadsheets = self.service.spreadsheets.return_value
        self.values = self.spreadsheets.values.return_value
        self.spreadsheets.get.return_value.execute.return_value = {"sheets": [{"properties": TAB}]}
        self.values.get.return_value.execute.return_value = {"values": [list(HEADERS)]}
        self.log = SheetsLog(self.service, "test-sheet", self.root / "sheet.lock")
        self.job = Application("Société Générale", "Stage Data (H/F)", "Indeed", "https://example.com/jobs/7", score=9)

    def existing(self, rows):
        self.values.get.return_value.execute.return_value = {"values": rows}

    def requests(self):
        return self.spreadsheets.batchUpdate.call_args.kwargs["body"]["requests"]

    def test_creates_tab_and_exact_header(self):
        self.spreadsheets.get.return_value.execute.return_value = {"sheets": []}
        self.spreadsheets.batchUpdate.return_value.execute.return_value = {
            "replies": [{"addSheet": {"properties": TAB}}],
        }
        self.existing([])
        self.assertTrue(self.log.initialize())
        self.assertEqual(self.requests(), [{"addSheet": {"properties": {"title": "Applications"}}}])
        self.values.update.assert_called_once_with(
            spreadsheetId="test-sheet", range="'Applications'!A1:J1", valueInputOption="RAW",
            body={"values": [list(HEADERS)]},
        )

    def test_read_only_never_creates_tab_or_header(self):
        for tabs in ([], [{"properties": TAB}]):
            self.spreadsheets.get.return_value.execute.return_value = {"sheets": tabs}
            self.existing([])
            self.assertFalse(self.log.initialize(read_only=True))
        self.spreadsheets.batchUpdate.assert_not_called()
        self.values.update.assert_not_called()

    def test_preserves_existing_header_and_rejects_conflicts(self):
        self.assertTrue(self.log.initialize())
        self.existing([["Notes"]])
        with self.assertRaisesRegex(SheetsError, "different headers"):
            self.log.initialize()
        self.values.update.assert_not_called()

    def test_divider_and_first_offer_use_one_styled_atomic_write(self):
        self.log.initialize()
        self.existing([])
        self.assertEqual(self.log.append_daily([self.job], today=TODAY), [self.job])
        batch = self.requests()
        self.assertEqual(batch[0]["updateCells"]["start"]["rowIndex"], 1)
        rows = batch[0]["updateCells"]["rows"]
        self.assertEqual(rows[0]["values"][0]["userEnteredValue"], {"stringValue": DIVIDER})
        self.assertEqual(rows[1]["values"][5]["userEnteredValue"], {"numberValue": 9})
        self.assertEqual(rows[1]["values"][8]["userEnteredValue"], {"stringValue": "To Apply"})
        self.assertEqual(batch[1]["mergeCells"]["range"]["endColumnIndex"], 10)
        formatting = batch[2]["repeatCell"]["cell"]["userEnteredFormat"]
        self.assertTrue(formatting["textFormat"]["bold"])
        self.assertGreater(formatting["textFormat"]["fontSize"], 10)
        self.assertIn("backgroundColor", formatting)
        self.spreadsheets.batchUpdate.assert_called_once()

    def test_same_day_reuses_divider_and_inserts_under_it_before_next_day(self):
        self.log.initialize()
        self.existing([[DIVIDER], ["2026-12-03", "Existing", "Different"], ["📅 2026-12-04 — New Offers"]])
        self.log.append_daily([self.job], today=TODAY)
        batch = self.requests()
        self.assertEqual(batch[0]["insertDimension"]["range"]["startIndex"], 3)
        self.assertEqual(batch[1]["updateCells"]["start"]["rowIndex"], 3)
        self.assertEqual(len(batch), 2)

    def test_reuses_final_divider_and_grows_grid_if_needed(self):
        self.log.initialize()
        self.log.grid_rows = 2
        self.existing([[DIVIDER]])
        self.log.append_daily([self.job], today=TODAY)
        self.assertEqual(self.requests()[0]["appendDimension"]["length"], 1)
        self.assertEqual(len(self.requests()), 2)

    def test_sheet_deduplicates_by_name_id_or_normalized_url_and_ignores_dividers(self):
        self.log.initialize()
        self.existing([
            [DIVIDER],
            ["2026-12-03", "Societe Generale", "Stage Data", "Glassdoor", "https://glassdoor.example/1"],
            ["", "Other", "Role", "", "https://pick.example/6?utm_source=x", "", "", "", "Applied"],
            ["", "Another", "Role", "", "", "", "", "", "Applied", '[intern-bot identities] ["id:ats:42"]'],
        ])
        self.assertEqual([row.number for row in self.log.rows()], [3, 4, 5])
        alias = replace(self.job, company="New", url="https://pick.example/6")
        verified_id = replace(self.job, company="Newer", posting_ids=("ats:42",))
        self.assertEqual(self.log.append_daily([self.job, alias, verified_id], today=TODAY), [])
        self.spreadsheets.batchUpdate.assert_not_called()

    def test_batch_deduplicates_its_own_offers_without_creating_extra_row(self):
        self.log.initialize()
        self.existing([])
        other = replace(self.job, url="https://board.example/other")
        self.assertEqual(self.log.append_daily([self.job, other], today=TODAY), [self.job])
        self.assertEqual(len(self.requests()[0]["updateCells"]["rows"]), 2)

    def test_updates_only_status_and_notes_and_preserves_identity_aliases(self):
        self.existing([[DIVIDER], ["2026-12-03", self.job.company, self.job.role, "Indeed", self.job.url,
                                   9, "Email", "cv.pdf", "To Apply", '[intern-bot identities] ["id:ats:1"]\nGood fit.']])
        self.log.update_review(self.job, "Drafted", "Gmail draft ID: 42.")
        kwargs = self.values.update.call_args.kwargs
        self.assertEqual(kwargs["range"], "'Applications'!I3:J3")
        self.assertEqual(kwargs["body"]["values"], [
            ["Drafted", '[intern-bot identities] ["id:ats:1"]\nGood fit. Gmail draft ID: 42.'],
        ])

    def test_failed_read_prevents_batch_write(self):
        self.values.get.return_value.execute.side_effect = TimeoutError("Sheets unavailable")
        with self.assertRaises(TimeoutError):
            self.log.append_daily([self.job], today=TODAY)
        self.spreadsheets.batchUpdate.assert_not_called()

    def test_unattended_oauth_does_not_launch_a_browser_without_a_token(self):
        with patch("google_auth_oauthlib.flow.InstalledAppFlow.from_client_config") as flow:
            with self.assertRaisesRegex(SheetsError, r"python -m src.sheets --initialize"):
                google_credentials(self.root, "sheets-token.json", "scope", "Login")
        flow.assert_not_called()

    def test_canonical_url_keeps_posting_ids_and_application_routes(self):
        self.assertEqual(canonical_url("https://example.com/jobs/?job=7&gclid=ad#/open"),
                         "https://example.com/jobs?job=7#/open")
        self.assertNotEqual(canonical_url("https://example.com/?job=7"), canonical_url("https://example.com/?job=8"))

    def test_oauth_file_discovery(self):
        download = self.root / "client_secret_example.json"
        download.touch()
        self.assertEqual(find_oauth_client(self.root), download)
        (self.root / "client_secret_other.json").touch()
        with self.assertRaises(SheetsError):
            find_oauth_client(self.root)
        preferred = self.root / "credentials.json"
        preferred.touch()
        self.assertEqual(find_oauth_client(self.root), preferred)


if __name__ == "__main__":
    unittest.main()
