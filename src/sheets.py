"""Google Sheets application log and a small read-only connection check."""

import argparse
import json
import os
import re
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import fcntl


ROOT = Path(__file__).resolve().parents[1]
TAB = "Applications"
HEADERS = (
    "Date", "Company", "Role", "Source", "URL", "Score", "Method (Email/Form)",
    "Resume File", "Status", "Notes",
)
DIVIDER_PATTERN = re.compile(r"📅 \d{4}-\d{2}-\d{2} — New Offers")
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
IDENTITY_PREFIX = "[intern-bot identities] "
TRACKING_PARAMETERS = {"fbclid", "gclid", "msclkid", "mc_cid", "mc_eid"}


class SheetsError(Exception):
    """An application log problem that the user can act on."""


def canonical_url(url: str) -> str:
    parts = urlsplit(url.strip())
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
        raise ValueError("Expected a public HTTP or HTTPS job URL.")
    query_parameters = [
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in TRACKING_PARAMETERS
    ]
    # Preserve application routes carried in fragments by some single-page portals.
    fragment = parts.fragment if parts.fragment.startswith(("/", "!/")) else ""
    return urlunsplit((
        parts.scheme, parts.netloc.lower(), parts.path.rstrip("/") or "/",
        urlencode(sorted(query_parameters)), fragment,
    ))


def parse_notes(value: str) -> tuple[str, frozenset[str]]:
    if not value.startswith(IDENTITY_PREFIX):
        return value, frozenset()
    first_line, _, notes = value.partition("\n")
    try:
        identities = json.loads(first_line.removeprefix(IDENTITY_PREFIX))
        if isinstance(identities, list) and all(isinstance(value, str) for value in identities):
            return notes, frozenset(identities)
    except json.JSONDecodeError:
        pass
    raise SheetsError("An Applications row has damaged identity metadata in Notes.")


def identity_text(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value.casefold())
    return " ".join(re.findall(r"[^\W_]+", "".join(char for char in folded if not unicodedata.combining(char))))


def offer_key(company: str, title: str, country: str | None = None) -> str | None:
    title = re.sub(r"\s*[([]?(?<!\w)(?:h\s*/\s*f|f\s*/\s*h|m\s*/\s*f(?:\s*/\s*x)?)[)\]]?\s*$", "", title, flags=re.I)
    parts = [identity_text(company), identity_text(title)]
    if country is not None:
        parts.append(identity_text(country))
    if not all(parts):
        return None
    return ("offer:" if country is not None else "name:") + json.dumps(parts, ensure_ascii=False)


def local_date() -> date:
    return datetime.now(ZoneInfo("Africa/Casablanca")).date()


@dataclass(frozen=True)
class Application:
    company: str
    role: str
    source: str
    url: str
    score: int | None = None
    method: str = ""
    resume_file: str = ""
    notes: str = ""
    alternate_urls: tuple[str, ...] = ()
    posting_ids: tuple[str, ...] = ()  # IDs must be namespaced by the issuing site.

    @property
    def identities(self) -> frozenset[str]:
        return frozenset(
            [*(f"url:{canonical_url(url)}" for url in (self.url, *self.alternate_urls)),
             *(f"id:{posting_id}" for posting_id in self.posting_ids)]
        )


    @property
    def sheet_identities(self) -> frozenset[str]:
        key = offer_key(self.company, self.role)
        return self.identities | ({key} if key else set())


@dataclass(frozen=True)
class SheetRow:
    number: int
    cells: tuple
    identities: frozenset[str]

@contextmanager
def local_sheet_lock(path: Path):
    """Serialize check-and-write operations among local runs sharing this workspace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


class SheetsLog:
    def __init__(self, service, spreadsheet_id: str, lock_path: Path | None = None):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", spreadsheet_id):
            raise SheetsError("Set GOOGLE_SHEET_ID to the part of the spreadsheet URL between /d/ and /edit.")
        self.spreadsheets = service.spreadsheets()
        self.values = self.spreadsheets.values()
        self.spreadsheet_id = spreadsheet_id
        self.lock_path = lock_path or ROOT / ".local" / f"sheets-{spreadsheet_id}.lock"

    def _read(self, range_name: str) -> list:
        response = self.values.get(
            spreadsheetId=self.spreadsheet_id, range=f"'{TAB}'!{range_name}",
            valueRenderOption="UNFORMATTED_VALUE",
        ).execute()
        return response.get("values", [])

    def _write(self, range_name: str, cells: list) -> None:
        self.values.update(
            spreadsheetId=self.spreadsheet_id, range=f"'{TAB}'!{range_name}",
            valueInputOption="RAW", body={"values": [cells]},
        ).execute()

    def initialize(self, *, read_only: bool = False) -> bool:
        """Check the header and prepare the tab if writes are enabled."""
        if read_only:
            return self._initialize(read_only=True)
        with local_sheet_lock(self.lock_path):
            return self._initialize(read_only=False)

    def _initialize(self, *, read_only: bool) -> bool:
        response = self.spreadsheets.get(
            spreadsheetId=self.spreadsheet_id, fields="sheets(properties(title,sheetId,gridProperties(rowCount)))",
        ).execute()
        tabs = {sheet["properties"]["title"]: sheet["properties"] for sheet in response.get("sheets", [])}
        properties = tabs.get(TAB)
        if properties is None:
            if read_only:
                return False
            result = self._batch([{"addSheet": {"properties": {"title": TAB}}}])
            properties = result["replies"][0]["addSheet"]["properties"]
        self.sheet_id = properties["sheetId"]
        self.grid_rows = properties["gridProperties"]["rowCount"]

        rows = self._read("1:1")
        header = rows[0] if rows else []
        if not any(cell != "" for cell in header):
            if read_only:
                return False
            self._write("A1:J1", list(HEADERS))
        elif tuple(header) != HEADERS:
            raise SheetsError("The Applications tab has different headers. Compare row 1 with the README.")
        return True

    def _batch(self, requests: list) -> dict:
        return self.spreadsheets.batchUpdate(
            spreadsheetId=self.spreadsheet_id, body={"requests": requests},
        ).execute()

    @staticmethod
    def _application_rows(raw_rows: list) -> list[SheetRow]:
        rows = []
        for number, raw_cells in enumerate(raw_rows, 2):
            if not raw_cells or DIVIDER_PATTERN.fullmatch(str(raw_cells[0])):
                continue
            cells = tuple(raw_cells) + ("",) * (len(HEADERS) - len(raw_cells))
            _, identities = parse_notes(str(cells[9]))
            if key := offer_key(str(cells[1]), str(cells[2])):
                identities = identities | {key}
            if cells[4]:
                try:
                    identities = identities | {f"url:{canonical_url(str(cells[4]))}"}
                except ValueError:
                    pass  # Old manually entered rows may still be matched by name or ID.
            if identities:
                rows.append(SheetRow(number, cells, identities))
        return rows

    def rows(self) -> list[SheetRow]:
        return self._application_rows(self._read("A2:J"))

    def logged_identities(self) -> set[str]:
        return set().union(*(row.identities for row in self.rows()))

    def append_daily(self, applications: list[Application], *, today: date | None = None) -> list[Application]:
        """Claim offers by writing review rows before offering to make any Gmail drafts."""
        if not applications:
            return []
        today = today or local_date()
        divider = f"📅 {today.isoformat()} — New Offers"
        with local_sheet_lock(self.lock_path):
            raw = self._read("A2:J")
            existing = set().union(*(row.identities for row in self._application_rows(raw)))
            accepted = []
            for application in applications:
                if application.sheet_identities.isdisjoint(existing):
                    accepted.append(application)
                    existing.update(application.sheet_identities)
            if not accepted:
                return []

            dividers = [(index, row[0]) for index, row in enumerate(raw, 1)
                        if row and DIVIDER_PATTERN.fullmatch(str(row[0]))]
            todays_index = next((index for index, label in dividers if label == divider), None)
            end = len(raw) + 1
            start = next((index for index, _ in dividers if todays_index is not None and index > todays_index), end)
            cells = [self._cells(job, "To Apply", today=today) for job in accepted]
            if todays_index is None:
                cells.insert(0, [divider])
            requests = []
            growth = max(0, start + len(cells) - self.grid_rows)
            if growth:
                requests.append({"appendDimension": {
                    "sheetId": self.sheet_id, "dimension": "ROWS", "length": growth,
                }})
            if start < end:
                requests.append({"insertDimension": {"range": {
                    "sheetId": self.sheet_id, "dimension": "ROWS",
                    "startIndex": start, "endIndex": start + len(cells),
                }, "inheritFromBefore": False}})
            requests.append({"updateCells": {
                "start": {"sheetId": self.sheet_id, "rowIndex": start, "columnIndex": 0},
                "rows": [{"values": [{"userEnteredValue": {
                    "numberValue" if isinstance(value, int) else "stringValue": value,
                }} for value in row]} for row in cells],
                "fields": "userEnteredValue,userEnteredFormat" if start < end else "userEnteredValue",
            }})
            if todays_index is None:
                row_range = {
                    "sheetId": self.sheet_id, "startRowIndex": start, "endRowIndex": start + 1,
                    "startColumnIndex": 0, "endColumnIndex": len(HEADERS),
                }
                requests.extend([
                    {"mergeCells": {"range": row_range, "mergeType": "MERGE_ALL"}},
                    {"repeatCell": {"range": row_range, "cell": {"userEnteredFormat": {
                        "backgroundColor": {"red": 0.89, "green": 0.94, "blue": 0.99},
                        "textFormat": {"bold": True, "fontSize": 14},
                        "verticalAlignment": "MIDDLE",
                    }}, "fields": "userEnteredFormat"}},
                    {"updateDimensionProperties": {"range": {
                        "sheetId": self.sheet_id, "dimension": "ROWS", "startIndex": start, "endIndex": start + 1,
                    }, "properties": {"pixelSize": 30}, "fields": "pixelSize"}},
                ])
            self._batch(requests)
            self.grid_rows += growth + (len(cells) if start < end else 0)
            return accepted

    def update_review(self, application: Application, status: str, note: str) -> None:
        """Update only the status and notes of the offer previously added by the feeder."""
        with local_sheet_lock(self.lock_path):
            row = next((row for row in self.rows() if application.identities & row.identities), None)
            if row is None:
                raise SheetsError("The new offer row is missing from Applications.")
            if row.cells[8] != "To Apply":
                return
            current_note, aliases = parse_notes(str(row.cells[9]))
            notes = " ".join(part for part in (current_note, note) if part)
            if aliases or notes.startswith(IDENTITY_PREFIX):
                notes = f"{IDENTITY_PREFIX}{json.dumps(sorted(aliases))}\n{notes}"
            self._write(f"I{row.number}:J{row.number}", [status, notes])

    @staticmethod
    def _cells(application: Application, status: str, *, today: date) -> list:
        if application.score is not None and (
            type(application.score) is not int or not 1 <= application.score <= 10
        ):
            raise ValueError("Score must be an integer from 1 to 10.")
        if application.method not in {"", "Email", "Form"}:
            raise ValueError("Application method must be Email or Form.")
        primary_identity = f"url:{canonical_url(application.url)}"
        aliases = application.identities - {primary_identity}
        notes = application.notes
        if aliases or notes.startswith(IDENTITY_PREFIX):
            notes = f"{IDENTITY_PREFIX}{json.dumps(sorted(aliases))}\n{notes}"
        return [
            today.isoformat(),
            application.company, application.role, application.source, application.url,
            "" if application.score is None else application.score, application.method,
            application.resume_file, status, notes,
        ]


def find_oauth_client(root: Path) -> Path:
    named = root / "credentials.json"
    if named.is_file():
        return named
    candidates = sorted(root.glob("client_secret_*.json"))
    if len(candidates) == 1:
        return candidates[0]
    raise SheetsError("Save your Google Desktop app OAuth download as credentials.json in this folder.")


def google_credentials(root: Path, token_name: str, scope: str, prompt: str, *, interactive: bool = False):
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    token_path = root / ".local" / token_name
    credentials = None
    if token_path.is_file():
        try:
            credentials = Credentials.from_authorized_user_file(str(token_path), [scope])
            if credentials.expired and credentials.refresh_token:
                credentials.refresh(Request())
        except (ValueError, RefreshError):
            credentials = None
    if not credentials or not credentials.valid:
        if not interactive:
            command = "src.sheets --initialize" if token_name == "sheets-token.json" else "src.applier --authorize"
            raise SheetsError(f"Google authorization is missing or expired. Run python -m {command} once.")
        client_path = find_oauth_client(root)
        config = json.loads(client_path.read_text(encoding="utf-8"))
        if "installed" not in config:
            raise SheetsError("Download a Desktop app OAuth client from Google Cloud.")
        print(prompt)
        flow = InstalledAppFlow.from_client_config(config, [scope])
        credentials = flow.run_local_server(port=0)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=token_path.parent, delete=False) as file:
        temporary_path = Path(file.name)
        try:
            file.write(credentials.to_json())
            file.close()
            temporary_path.replace(token_path)
        finally:
            temporary_path.unlink(missing_ok=True)
    return credentials


def connect_from_environment(root: Path = ROOT, *, interactive: bool = False) -> SheetsLog:
    from dotenv import load_dotenv
    from googleapiclient.discovery import build

    load_dotenv(root / ".env")
    spreadsheet_id = os.environ.get("GOOGLE_SHEET_ID", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", spreadsheet_id):
        raise SheetsError("Fill in GOOGLE_SHEET_ID in .env using the part of the spreadsheet URL between /d/ and /edit.")
    credentials = google_credentials(
        root, "sheets-token.json", SHEETS_SCOPE,
        "In the Google browser window, select the account that can edit your spreadsheet and allow Sheets access.",
        interactive=interactive,
    )
    service = build("sheets", "v4", credentials=credentials, cache_discovery=False)
    return SheetsLog(service, spreadsheet_id, root / ".local" / f"sheets-{spreadsheet_id}.lock")


def main() -> None:
    from googleapiclient.errors import HttpError
    from oauthlib.oauth2 import OAuth2Error

    parser = argparse.ArgumentParser(description="Check the internship spreadsheet connection.")
    parser.add_argument("--initialize", action="store_true", help="Create the Applications tab or its headers if missing.")
    args = parser.parse_args()
    try:
        log = connect_from_environment(interactive=True)
        if log.initialize(read_only=not args.initialize):
            print(f"Sheets connection works. Found {len(log.rows())} logged application(s).")
        else:
            print("Sheets connection works. Run again with --initialize to prepare the Applications tab.")
    except HttpError as error:
        raise SystemExit(
            f"Google Sheets returned HTTP {error.resp.status}. Check the Sheet ID, account access, and that the Sheets API is enabled."
        ) from None
    except (SheetsError, OAuth2Error, ValueError, OSError) as error:
        raise SystemExit(f"Sheets setup could not finish: {error}") from None


if __name__ == "__main__":
    main()
