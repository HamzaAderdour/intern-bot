"""Create application drafts in Gmail."""

import argparse
import base64
import json
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path

from google.auth.exceptions import GoogleAuthError
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from httplib2 import HttpLib2Error
from oauthlib.oauth2 import OAuth2Error

from src.outreach import Outreach
from src.scorer import EMAIL_PATTERN
from src.sheets import ROOT, SheetsError, google_credentials


GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.compose"


class ApplicationError(Exception):
    """The draft could not be prepared."""


class UncertainApplicationError(ApplicationError):
    """The user must check whether a draft already exists."""


def gmail_service(root: Path = ROOT, account_email: str = "", *, interactive: bool = False):
    account = account_email or "the account you want to use for applications"
    try:
        credentials = google_credentials(
            root, "gmail-token.json", GMAIL_SCOPE,
            f"In the Google login window, choose {account}, then allow Gmail compose access.",
            interactive=interactive,
        )
        return build("gmail", "v1", credentials=credentials, cache_discovery=False)
    except SheetsError as error:
        raise ApplicationError(str(error)) from None
    except (OAuth2Error, GoogleAuthError, ValueError, OSError):
        raise ApplicationError("Gmail authorization failed. Check the Gmail API and your Google test-user access.") from None


def create_gmail_draft(service, outreach: Outreach, resume: Path, *, from_email: str = "") -> str:
    if not EMAIL_PATTERN.fullmatch(outreach.to):
        raise ApplicationError("The recruiter address is invalid.")
    if from_email and not EMAIL_PATTERN.fullmatch(from_email):
        raise ApplicationError("The Gmail account address in profile.json is invalid.")
    try:
        message = EmailMessage(policy=SMTP)
        message["To"] = outreach.to
        if from_email:
            message["From"] = from_email
        message["Subject"] = outreach.subject
        message.set_content(outreach.body)
        message.add_attachment(resume.read_bytes(), maintype="application", subtype="pdf", filename=resume.name)
    except (ValueError, OSError):
        raise ApplicationError("Could not prepare the draft and its PDF attachment.") from None
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")
    try:
        result = service.users().drafts().create(userId="me", body={"message": {"raw": raw}}).execute(num_retries=0)
    except HttpError as error:
        if error.resp.status < 500 and error.resp.status != 408:
            raise ApplicationError(f"Gmail rejected draft creation (HTTP {error.resp.status}).") from None
        raise UncertainApplicationError("Gmail did not confirm creation. Check Drafts before retrying.") from None
    except GoogleAuthError:
        raise ApplicationError("Gmail authorization is no longer valid.") from None
    except (HttpLib2Error, OSError):
        raise UncertainApplicationError("The Gmail connection was interrupted. Check Drafts before retrying.") from None
    if not result.get("id"):
        raise UncertainApplicationError("Gmail gave no draft ID. Check Drafts before retrying.")
    return result["id"]



def main() -> None:
    parser = argparse.ArgumentParser(description="Authorize Gmail for unattended draft creation.")
    parser.add_argument("--authorize", action="store_true", required=True)
    parser.parse_args()
    try:
        contact = json.loads((ROOT / "profile.json").read_text(encoding="utf-8"))["contact"]
        gmail_service(ROOT, contact.get("gmail_account_email") or contact.get("email", ""), interactive=True)
    except (ApplicationError, OSError, ValueError, KeyError) as error:
        raise SystemExit(f"Gmail setup could not finish: {error}") from None
    print("Gmail authorization is ready.")


if __name__ == "__main__":
    main()
