# License AGPL-3.0-or-later
from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.tests.common import TransactionCase

from ..wire import Invalid, client, content, peer


class TestTransport(TransactionCase):
    def test_private_content_is_not_persisted(self):
        self.assertIsNone(content({"ephemeralMessage": {"message": {"conversation": "test"}}}))
        self.assertIsNone(content({"imageMessage": {"viewOnce": True}}))
        self.assertIsNone(content({"viewOnceMessageV2": {"message": {"videoMessage": {}}}}))
        for jid in ("990000000000@g.us", "status@broadcast", "990000000000@c.us.example"):
            with self.assertRaises(Invalid):
                peer(jid)

    def test_redirect_does_not_forward_credentials(self):
        with patch("requests.sessions.Session.request") as request:
            request.return_value.__enter__.return_value.status_code = 302
            call = client("https://example.invalid", "token", "test")
            with self.assertRaises(Invalid):
                call("GET", "/session/status")
            self.assertEqual(request.call_count, 1)
            self.assertFalse(request.call_args.kwargs["allow_redirects"])

    def test_immutable_https_origin(self):
        servers = self.env["cc.whatsapp.server"].sudo()
        for url in ("https://example.invalid/path", "http://example.invalid", "https://app@example.invalid"):
            with self.assertRaises(ValidationError):
                servers.create({"name": "Test", "url": url})
        server = servers.create({"name": "Test", "url": "https://example.invalid"})
        with self.assertRaises(ValidationError):
            server.write({"url": "https://other.invalid"})
