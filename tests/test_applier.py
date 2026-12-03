import base64
import tempfile
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import Mock, patch

from src.applier import (
    UncertainApplicationError, create_gmail_draft,
)
from src.outreach import Outreach
from test_step3 import fixture_address


class GmailTests(unittest.TestCase):
    def test_creates_unsent_utf8_mime_draft_with_pdf_attachment(self):
        service = Mock()
        drafts = service.users.return_value.drafts.return_value
        drafts.create.return_value.execute.return_value = {"id": "draft-1"}
        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "cv.pdf"
            pdf.write_bytes(b"%PDF-1.7 fixture")
            outreach = Outreach(fixture_address("recrutement"), "Candidature – stage", "Bonjour, voici mon CV.")
            self.assertEqual(create_gmail_draft(service, outreach, pdf, from_email=fixture_address("sender")), "draft-1")
        raw = drafts.create.call_args.kwargs["body"]["message"]["raw"]
        message = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw))
        self.assertEqual(drafts.create.call_args.kwargs["userId"], "me")
        self.assertEqual(message["To"], outreach.to)
        self.assertEqual(message["From"], fixture_address("sender"))
        self.assertEqual(message["Subject"], outreach.subject)
        self.assertIn(outreach.body, message.get_body().get_content())
        attachment, = message.iter_attachments()
        self.assertEqual(attachment.get_filename(), "cv.pdf")
        self.assertEqual(attachment.get_content_type(), "application/pdf")
        self.assertEqual(attachment.get_content(), b"%PDF-1.7 fixture")
        drafts.create.return_value.execute.assert_called_once_with(num_retries=0)
        drafts.send.assert_not_called()

    def test_connection_failure_does_not_repeat_an_ambiguous_draft_create(self):
        service = Mock()
        drafts = service.users.return_value.drafts.return_value
        drafts.create.return_value.execute.side_effect = TimeoutError("response lost")
        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "cv.pdf"
            pdf.write_bytes(b"fixture")
            with self.assertRaises(UncertainApplicationError):
                create_gmail_draft(service, Outreach(fixture_address("demo"), "Application", "Hello"), pdf)
        drafts.create.assert_called_once()



if __name__ == "__main__":
    unittest.main()
