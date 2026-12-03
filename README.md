# Local internship feeder

Run the bot once a day and review qualifying offers in the **Applications** tab in
Google Sheets. It can prepare Gmail drafts with the matching PDF CV attached.

## Set up Python

Open Terminal in the project folder and run these commands one at a time.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Copy `profile.example.json` to `profile.json` and replace the example details
with your own. If you already have a `my_background.txt` file in the expected
format, you can create the profile locally with `python -m src.profile`.
Place your PDFs in a local `resume/` folder. The `resumes` section in
`config.yaml` maps your tracks and languages to filenames, with
`resume/Data_Engineering_FR.pdf` as the fallback.

## Authorize Google once

1. Open `.env` in your editor. If it is missing, run `cp .env.example .env`.
   Set `GEMINI_API_KEY` from a free-tier [Google AI Studio project](https://aistudio.google.com/api-keys).
   Set `GOOGLE_SHEET_ID` to the portion of the spreadsheet URL between `/d/` and `/edit`.
2. In the Google Cloud project that owns your Desktop OAuth client, enable the
   [Sheets API](https://console.cloud.google.com/apis/library/sheets.googleapis.com)
   and [Gmail API](https://console.cloud.google.com/apis/library/gmail.googleapis.com).
   If the OAuth app is listed as External and Testing, add your account under
   **Google Auth Platform → Audience → Test users**.
3. Use the existing `client_secret_*.json` download or save your Desktop app
   OAuth file as `credentials.json`. Run `python -m src.sheets --initialize`.
   In the browser, select the account that can edit the spreadsheet and allow
   Sheets access.
4. Run `python -m src.applier --authorize`. In the browser, select the Gmail
   account listed in `profile.json` and allow Gmail compose access.

The authorization commands open the browser when Google needs your consent.
The daily feeder uses the saved tokens. If Google requires consent again,
rerun the relevant setup command. An external OAuth app in Testing may need
reauthorization after seven days.

## Run the daily feeder

```sh
source .venv/bin/activate
python main.py
```

The daily run needs no input and opens no browser windows. It checks the
existing Sheet before scoring and again before writing. The Sheet uses these
columns:

```text
Date | Company | Role | Source | URL | Score | Method (Email/Form) | Resume File | Status | Notes
```

New offers scoring at least `min_score` (7 by default) appear below the
day's colored divider. Offers without a confirmed Gmail draft are marked
**To Apply**. When a verified recruiter address and CV are available, the
bot writes a short email in the posting language and creates an **unsent**
Gmail draft. It marks the row **Drafted** once Gmail confirms. If draft
creation fails, check the row's notes and your Gmail Drafts before sending
an application yourself.

The terminal summary shows fetched candidates, duplicates and dead links
skipped, offers added, and drafts created. Scores are cached locally in
`.local/score-cache.sqlite3`, including scores below the threshold. Failed
scoring calls can retry on a later run.

## Search settings and previews

By default, JobSpy searches LinkedIn, Indeed, and Glassdoor with
`hours_old: 72`. French searches also check
[Inria research internships](https://jobs.inria.fr/public/classic/fr/offres?filtre=stage-recherche)
in configured areas. Create `manual_urls.txt` locally and paste extra links
into it, one per line.
For [PFE Daba](https://pfedaba.ma/), use its weekly alert or browse the listings
and paste the original employer or job-board URLs. If the original listing's
description is unavailable, paste it into `manual_descriptions.yaml` under
the same URL.

The local shortlist ranks up to `fetch_limit: 100` candidates and reserves
12 Morocco slots and six France slots at the default `score_limit: 18`.
The feeder checks shortlisted links before scoring and skips confirmed
404, 410, and “Page Not Found” responses. A login wall, rate limit, or
timeout alone leaves a link eligible for review.

To preview scores and PDF choices without contacting Sheets or Gmail, run:

```sh
python main.py --dry-run --title "stage data" --location Casablanca --limit 3
```

The dry run still uses the local score cache and may show an offer already
in your spreadsheet. Add `--manual-only` to run just your pasted links.
Use `python -m src.scraper` for a search-only preview with Sheets deduplication.

Run unit tests with `python -m unittest discover -s tests -v`.
