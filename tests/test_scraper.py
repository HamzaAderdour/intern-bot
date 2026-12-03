import tempfile
import unittest
from datetime import date
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd
import requests

from src.scraper import Job, SearchSettings, extract_posting, link_is_dead, reachable_jobs, search_jobs, unique_jobs
from src.sheets import Application, SheetsLog


def board_row(site, identifier, **fields):
    return {
        "id": identifier,
        "site": site,
        "title": f"Stage PFE Data {identifier}",
        "company": "Example",
        "job_url": f"https://{site}.example/jobs/{identifier}",
        "description": "Build and maintain data pipelines.",
        **fields,
    }


class ScraperTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.settings = SearchSettings(("stage PFE data",), (("France", "Paris"),), 10, ("senior",))
        self.scrape = Mock(return_value=pd.DataFrame())
        self.fetch = Mock(side_effect=requests.Timeout())

    def run_search(self, logged=None, **options):
        return search_jobs(
            self.settings, logged or set(), root=self.root, scrape=self.scrape, fetch=self.fetch,
            inria_fetch=lambda url: (url, b"<main>0 offre</main>"), **options,
        )

    def write(self, name, content):
        (self.root / name).write_text(content, encoding="utf-8")

    def test_loads_and_validates_search_config(self):
        path = self.root / "config.yaml"
        self.write("config.yaml", "target_titles: [stage data, stage data]\nlocations: {France: [Paris]}\nmax_results: 3\n")
        self.assertEqual(SearchSettings.load(path), SearchSettings(("stage data",), (("France", "Paris"),), 100, (), 3))
        self.write("config.yaml", "target_titles: [stage data]\nlocations: {France: [Paris]}\nmax_results: true\n")
        with self.assertRaisesRegex(ValueError, "max_results"):
            SearchSettings.load(path)

    def test_default_boards_use_72_hours_without_google(self):
        self.settings = replace(self.settings, locations=(("Morocco", "Casablanca"),))
        self.run_search()
        primary, glassdoor = [call.kwargs for call in self.scrape.call_args_list]
        self.assertEqual(primary["site_name"], ["linkedin", "indeed"])
        self.assertEqual(primary["country_indeed"], "Morocco")
        self.assertEqual(primary["job_type"], "internship")
        self.assertIsNone(primary["google_search_term"])
        self.assertEqual(primary["hours_old"], 72)
        self.assertEqual(glassdoor["hours_old"], 72)
        self.assertIsNone(glassdoor["google_search_term"])
        self.assertEqual(glassdoor["site_name"], ["glassdoor"])
        self.assertEqual(glassdoor["country_indeed"], "France")
        self.assertEqual(glassdoor["location"], "Casablanca, Morocco")

    def test_partial_board_errors_preserve_results_and_interleave_sources(self):
        self.settings = replace(self.settings, score_limit=3, sites=(*self.settings.sites, "google"))
        frame = pd.DataFrame([
            board_row("linkedin", "a"), board_row("linkedin", "b"), board_row("linkedin", "c"),
            board_row("indeed", "d"), board_row("google", "e"),
        ])
        frame.attrs["errors"] = {"glassdoor": "source unavailable"}
        self.scrape.return_value = frame
        result = self.run_search()
        self.assertEqual([job.source for job in result.jobs], ["LinkedIn", "Indeed", "Google Jobs"])
        self.assertIn("Glassdoor", result.warnings[0])

    def test_isolates_board_exceptions_and_keeps_successes(self):
        self.settings = replace(self.settings, sites=(*self.settings.sites, "google"))
        def scrape(**arguments):
            sites = arguments["site_name"]
            if len(sites) > 1 or sites == ["indeed"]:
                raise RuntimeError("source unavailable")
            return pd.DataFrame([board_row(sites[0], sites[0])])

        self.scrape.side_effect = scrape
        result = self.run_search()
        self.assertEqual([job.source for job in result.jobs], ["LinkedIn", "Glassdoor", "Google Jobs"])
        self.assertIn("Indeed", result.warnings[0])

    def test_pasted_manual_description_skips_fetch_and_takes_priority(self):
        self.settings = replace(self.settings, score_limit=1)
        self.write("manual_urls.txt", "# jobs\n\nftp://example.com/jobs\nhttps://example.com/jobs/7?utm_source=chat\nhttps://example.com/jobs/7\n")
        self.write("manual_descriptions.yaml", """"https://example.com/jobs/7":
  title: Stage Data
  company: Example
  description: |
    Work with Python and SQL.
""")
        self.scrape.return_value = pd.DataFrame([board_row("linkedin", "a")])
        result = self.run_search()
        self.fetch.assert_not_called()
        self.assertEqual(len(result.jobs), 1)
        self.assertEqual(result.jobs[0].source, "Manual")
        self.assertEqual(result.jobs[0].description, "Work with Python and SQL.")
        self.assertIn("line 3", result.warnings[0])

    def test_unavailable_manual_listing_can_be_retried_with_pasted_text(self):
        url = "https://example.com/jobs/7"
        self.write("manual_urls.txt", url)
        result = self.run_search(manual_only=True)
        self.assertEqual(result.jobs, ())
        self.assertIn("manual_descriptions.yaml", result.warnings[0])
        self.write("manual_descriptions.yaml", f'"{url}": "An internship with a public data team."')
        result = self.run_search(manual_only=True)
        self.assertEqual(len(result.jobs), 1)
        self.scrape.assert_not_called()

    def test_manual_pfe_daba_links_require_original_posting(self):
        self.write("manual_urls.txt", "https://pfedaba.ma/stages/example")
        result = self.run_search(manual_only=True)
        self.assertEqual(result.jobs, ())
        self.assertIn("original posting URL", result.warnings[0])
        self.fetch.assert_not_called()

    def test_manual_redirect_and_posting_aliases_match_the_sheet(self):
        url = "https://example.com/jobs/7"
        redirect = "https://employer.example/jobs/7"
        self.write("manual_urls.txt", url)
        self.fetch.side_effect = None
        self.fetch.return_value = redirect, {"title": "Stage PFE", "description": "Build data tools."}
        self.scrape.return_value = pd.DataFrame([
            board_row("linkedin", "li-1", job_url_direct=redirect),
            board_row("indeed", "in-8"),
        ])
        service = Mock()
        service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {
            "values": [["", "", "", "", "https://linkedin.example/jobs/li-1?utm_campaign=sheet"]],
        }
        logged = SheetsLog(service, "test").logged_identities()
        result = self.run_search(logged)
        self.assertEqual([job.source for job in result.jobs], ["Indeed"])

    def test_merges_bridge_listing_and_keeps_every_verified_identity(self):
        url = "https://employer.example/jobs/7"
        self.write("manual_urls.txt", url)
        self.fetch.side_effect = None
        self.fetch.return_value = url, {}
        self.scrape.return_value = pd.DataFrame([
            board_row("linkedin", "li-1", job_url_direct=url, description=None),
            board_row("indeed", "in-1", job_url_direct=url, description="Build data tools."),
        ])
        (job,) = self.run_search().jobs
        self.assertEqual(job.source, "Manual")
        self.assertEqual(job.description, "Build data tools.")
        self.assertEqual(job.application_url, url)
        self.assertEqual(set(job.posting_ids), {"indeed:in-1", "linkedin:li-1"})
        self.assertEqual(len(job.alternate_urls), 2)

    def test_matches_posting_id_after_permalink_changes(self):
        application = Application("Example", "Stage Data", "LinkedIn", "https://linkedin.example/old", posting_ids=("linkedin:li-1",))
        self.scrape.return_value = pd.DataFrame([board_row("linkedin", "li-1")])
        self.assertEqual(self.run_search(application.identities).jobs, ())

    def test_cross_board_normalized_names_prefer_indeed_or_linkedin_over_glassdoor(self):
        first = Job("Société Générale", "Stage Data (H/F)", "Glassdoor", "https://glassdoor.example/1",
                    country="Morocco", posting_ids=("glassdoor:1",))
        for source in ("Indeed", "LinkedIn"):
            with self.subTest(source=source):
                better = Job("Societe Generale", "STAGE DATA", source, f"https://{source.lower()}.example/2",
                             country="Morocco", posting_ids=(f"{source.lower()}:2",))
                other_country = replace(better, country="France", url="https://example.com/France", posting_ids=())
                merged, french = unique_jobs([first, better, other_country], set())
                self.assertEqual(merged.source, source)
                self.assertIn(first.url, merged.alternate_urls)
                self.assertIn("glassdoor:1", merged.posting_ids)
                self.assertEqual(french.country, "France")

    def test_sheet_company_and_title_blocks_a_new_board_url(self):
        self.scrape.return_value = pd.DataFrame([
            board_row("indeed", "1", title="Stage Data (H/F)", company="Société Générale"),
        ])
        existing = Application("Societe Generale", "STAGE DATA", "Glassdoor", "https://glassdoor.example/old")
        result = self.run_search(existing.sheet_identities)
        self.assertEqual(result.jobs, ())
        self.assertEqual(result.fetched, 1)
        self.assertEqual(result.duplicates, 1)

    def test_old_board_dated_offers_are_excluded(self):
        self.scrape.return_value = pd.DataFrame([
            board_row("indeed", "old", date_posted=date(2026, 11, 20)),
            board_row("indeed", "new", date_posted=date(2026, 12, 2)),
        ])
        result = self.run_search(today=date(2026, 12, 3))
        self.assertEqual(len(result.jobs), 1)
        self.assertTrue(result.jobs[0].url.endswith("/new"))

    def test_late_bridge_links_two_groups_and_excludes_a_logged_duplicate(self):
        self.settings = replace(self.settings, sites=(*self.settings.sites, "google"))
        linkedin = board_row("linkedin", "li-1")
        indeed = board_row("indeed", "in-1")
        bridge = board_row(
            "google", "go-1", job_url=linkedin["job_url"], job_url_direct=indeed["job_url"],
        )
        self.scrape.return_value = pd.DataFrame([linkedin, indeed, bridge])
        logged = Application("Example", "Stage Data", "Indeed", indeed["job_url"]).identities
        self.assertEqual(self.run_search(logged).jobs, ())

    def test_filters_titles_case_insensitively_and_ignores_missing_fields(self):
        self.scrape.return_value = pd.DataFrame([
            board_row("indeed", "1", title="SENIOR data engineer"),
            board_row("indeed", "2", job_url=None),
            board_row("indeed", "3", description=None),
            board_row("indeed", "0", company=None, description="Work with senior data engineers."),
        ])
        result = self.run_search()
        self.assertEqual(len(result.jobs), 1)
        self.assertEqual(result.jobs[0].company, "")
        self.assertNotIn("None", result.jobs[0].company)
        self.assertIn("/jobs/3", result.warnings[0])

    def test_extracts_public_job_posting_json_ld(self):
        metadata = extract_posting(b"""
          <script type="application/ld+json">invalid</script>
          <script type="application/ld+json">
            {"@graph": [{"@type":["JobPosting"], "title":"Data Intern",
            "hiringOrganization":{"name":"Employer"}, "description":"<p>Work with <b>SQL</b>.</p>"}]}
          </script>
        """)
        self.assertEqual(metadata["title"], "Data Intern")
        self.assertEqual(metadata["company"], "Employer")
        self.assertIn("SQL", metadata["description"])
        self.assertEqual(extract_posting(b"<main><h1>Sign in</h1><form>Password</form></main>"), {})


class ReachabilityTests(unittest.TestCase):
    def test_status_and_soft_not_found_are_dead_but_blocks_and_timeouts_are_not(self):
        for status, body, dead in (
            (404, b"", True), (410, b"", True), (429, b"", False), (403, b"", False),
            (200, b"<title>Page Not Found | Board</title>", True),
            (200, b"<title>Data Internship</title><p>Debug a Page Not Found error.</p>", False),
        ):
            with self.subTest(status=status, body=body), patch("src.scraper.requests.get") as get:
                response = get.return_value.__enter__.return_value
                response.status_code = status
                response.headers = {"Content-Type": "text/html"}
                response.iter_content.return_value = iter([body])
                self.assertEqual(link_is_dead("https://example.com/job"), dead)
                self.assertEqual(get.call_args.kwargs["timeout"], (2, 3))
        with patch("src.scraper.requests.get", side_effect=requests.Timeout):
            self.assertFalse(link_is_dead("https://example.com/job"))

    def test_uses_live_board_link_when_direct_link_is_dead(self):
        listing = Job("Example", "Stage data", "Indeed", "https://board.example/1",
                      direct_url="https://employer.example/1")
        self.assertEqual(reachable_jobs((listing,), dead=lambda url: url == listing.direct_url),
                         [replace(listing, direct_url="")])
        self.assertEqual(reachable_jobs((listing,), dead=lambda _: True), [])


if __name__ == "__main__":
    unittest.main()
