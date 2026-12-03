import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

import pandas as pd
import requests

from src.gemini import GeminiQuotaError
from src.inria import LIST_URL, search_inria
from src.score_cache import ScoreCache
from src.scraper import Job, SearchSettings, search_jobs
from src.shortlist import rank_candidates
from test_step3 import FIT, JOB, fixture_address


TODAY = date(2026, 12, 2)
LOCATIONS = (("Morocco", "Casablanca"), ("France", "Paris / Île-de-France"))
DETAIL = "https://jobs.inria.fr/public/classic/fr/offres/2026-10776"
LIST_HTML = b"""
<main><ul><li><div class="job-card">
<h2><a href="/public/classic/fr/offres/2026-10776">Stage AI en recherche</a></h2>
<ul><li><strong>Ville :</strong> Palaiseau</li>
<li><strong>Date limite pour postuler :</strong> 2027-01-31</li></ul>
</div></li>
<li><div class="job-card"><h2><a href="/public/classic/fr/offres/2026-10799">Stage hors zone</a></h2>
<ul><li>Ville : Sophia Antipolis</li></ul></div></li></ul></main>
"""
DETAIL_HTML = f"""
<main><h1>Stage IA en recherche</h1>
<section><h2>Compétences</h2><p>Vous utiliserez les modèles avec Python et PyTorch.
Texte de l'annonce à ne pas réutiliser.</p></section>
<section><h2>Informations générales</h2><ul>
<li>Ville : Palaiseau</li><li>Date de prise de fonction souhaitée : 2027-01-18</li>
<li>Durée de contrat : 6 mois</li><li>Date limite pour postuler : 2027-01-30</li></ul></section>
<a href="/public/classic/fr/offres/2026-10776/postuler">Postuler à cette offre</a>
<p>Contact : {fixture_address('recruteur')}</p>
</main>
""".encode()


class ShortlistTests(unittest.TestCase):
    def setUp(self):
        self.settings = SearchSettings(("stage data",), LOCATIONS, 100, (), 18)

    def test_relevant_fresh_offer_beats_old_first_arrival_cutoff(self):
        first = Job("Company", "Stage administratif", "Indeed", "https://example.com/first",
                    description="Stage de deux mois.", country="Morocco", date_posted=date(2026, 10, 1))
        strong = replace(
            first, url="https://example.com/strong", role="Stage PFE Data Engineer",
            description="Date de début : février 2027. Contrat de 5 à 6 mois.", date_posted=TODAY,
        )
        sparse = replace(first, url="https://example.com/sparse", role="Stage informatique", date_posted=None)
        expired = replace(strong, url="https://example.com/expired", deadline=date(2026, 12, 1))
        shortlist, pool_size = rank_candidates(
            [first, sparse, expired, strong], replace(self.settings, score_limit=1), TODAY,
        )
        self.assertEqual(shortlist[0].job, strong)
        self.assertEqual(pool_size, 3)
        self.assertIn("target start month", shortlist[0].reasons)
        self.assertIn("target duration", shortlist[0].reasons)
        self.assertIn("posted in the last 7 days", shortlist[0].reasons)

    def test_default_reserves_twelve_and_six_even_with_many_higher_ranked_morocco_jobs(self):
        jobs = [
            Job("Company", "Stage PFE Data Engineer", "Indeed", f"https://example.com/ma/{i}",
                description="Python ETL.", country="Morocco")
            for i in range(24)
        ] + [
            Job("Company", "Stage", "Inria", f"https://example.com/fr/{i}",
                description="Stage de recherche.", country="France")
            for i in range(8)
        ]
        shortlist, pool_size = rank_candidates(jobs, self.settings, TODAY)
        self.assertEqual(pool_size, 32)
        self.assertEqual(sum(item.region == "Morocco" for item in shortlist), 12)
        self.assertEqual(sum(item.region == "France" for item in shortlist), 6)
        shortlist, pool_size = rank_candidates(jobs, replace(self.settings, fetch_limit=8, score_limit=4), TODAY)
        self.assertEqual(pool_size, 8)
        self.assertEqual([item.region for item in shortlist].count("France"), 1)
        shortlist, _ = rank_candidates(jobs[:-8], self.settings, TODAY)
        self.assertEqual(len(shortlist), 18)
        self.assertTrue(all(item.region == "Morocco" for item in shortlist))

    def test_explicit_track_title_beats_incidental_keywords_with_ideal_timing(self):
        incidental = Job("Company", "Stage PFE Supply Chain", "Indeed", "https://example.com/general",
                         description="Stage de 6 mois en février 2027. Des notions Power BI sont utiles.",
                         date_posted=TODAY, country="Morocco")
        explicit = replace(incidental, role="Stage PFE Data Engineer", url="https://example.com/data",
                           description="Développer des pipelines ETL.")
        shortlist, _ = rank_candidates([incidental, explicit], replace(self.settings, score_limit=1), TODAY)
        self.assertEqual(shortlist[0].job, explicit)


class InriaTests(unittest.TestCase):
    def setUp(self):
        self.settings = SearchSettings(("stage data",), LOCATIONS, 100, (), 18)

    def test_extracts_facts_and_keeps_inria_portal_route(self):
        fetch = Mock(side_effect=[(LIST_URL, LIST_HTML), (DETAIL, DETAIL_HTML)])
        warnings = []
        (job,) = search_inria(self.settings, TODAY, warnings, fetch=fetch)
        self.assertEqual([call.args[0] for call in fetch.call_args_list], [LIST_URL, DETAIL])
        self.assertEqual(job.posting_ids, ("inria:2026-10776",))
        self.assertEqual(job.location, "Palaiseau")
        self.assertEqual(job.deadline, date(2027, 1, 30))
        self.assertEqual(job.start_date, date(2027, 1, 18))
        self.assertEqual(job.duration_months, 6)
        self.assertEqual(job.language_hint, "FR")
        self.assertTrue(job.portal_only)
        self.assertEqual(job.application_url, DETAIL + "/postuler")
        self.assertIn("pytorch", job.description)
        self.assertNotIn("recruteur@", job.description)
        self.assertNotIn("ne pas réutiliser", job.description)
        self.assertEqual(warnings, [])

    def test_missing_or_changed_inria_list_does_not_discard_jobspy_results(self):
        frame = pd.DataFrame([{
            "site": "indeed", "title": "Stage PFE Data Engineer", "company": "Example",
            "job_url": "https://example.com/job/1", "description": "Stage de six mois.",
        }])
        for fetch in (Mock(side_effect=requests.Timeout()), Mock(return_value=(LIST_URL, b"<main>Unexpected layout</main>"))):
            with self.subTest(fetch=fetch), TemporaryDirectory() as root:
                result = search_jobs(
                    replace(self.settings, locations=(("France", "Paris"),)), set(),
                    root=Path(root), scrape=Mock(return_value=frame), inria_fetch=fetch, today=TODAY,
                )
                self.assertEqual([job.source for job in result.jobs], ["Indeed"])
                self.assertTrue(any("Inria" in warning for warning in result.warnings))

    def test_inria_disabled_when_france_is_outside_query_scope(self):
        fetch = Mock()
        self.assertEqual(search_inria(replace(self.settings, locations=LOCATIONS[:1]), TODAY, [], fetch=fetch), [])
        fetch.assert_not_called()


class CacheTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / ".local" / "score-cache.sqlite3"

    def test_uses_url_aliases_and_ids_across_reopened_cache(self):
        job = replace(JOB, posting_ids=("board:123",), alternate_urls=("https://example.com/apply/1",))
        score = Mock(return_value=FIT)
        self.assertEqual(ScoreCache(self.path).evaluate(job, score), (FIT, False))
        copy = replace(JOB, url="https://example.com/apply/1?utm_source=chat", posting_ids=("other:1",))
        self.assertEqual(ScoreCache(self.path).evaluate(copy, score), (FIT, True))
        self.assertEqual(
            ScoreCache(self.path).evaluate(replace(JOB, url="https://example.com/another", posting_ids=("other:1",)), score),
            (FIT, True),
        )
        score.assert_called_once()

    def test_recipient_is_rechecked_and_portal_only_blocks_cached_recruiter(self):
        cache = ScoreCache(self.path)
        score = Mock(return_value=FIT)
        cache.evaluate(JOB, score)
        for job in (replace(JOB, description="The recruiter address was removed."), replace(JOB, portal_only=True)):
            result, hit = cache.evaluate(job, score)
            self.assertTrue(hit)
            self.assertIsNone(result.recruiter_email)
        score.assert_called_once()

    def test_failed_gemini_call_is_not_cached(self):
        cache = ScoreCache(self.path)
        score = Mock(side_effect=[GeminiQuotaError("Quota"), FIT])
        with self.assertRaises(GeminiQuotaError):
            cache.evaluate(JOB, score)
        self.assertEqual(cache.evaluate(JOB, score), (FIT, False))


if __name__ == "__main__":
    unittest.main()
