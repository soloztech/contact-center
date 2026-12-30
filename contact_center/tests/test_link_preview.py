# License AGPL-3.0-or-later
import io
import time
from unittest.mock import patch

from PIL import Image

from odoo.exceptions import ValidationError
from odoo.tests.common import TransactionCase

from .. import link_preview


class TestLinkPreview(TransactionCase):
    def test_native_reader_without_transport(self):
        url = "https://example.com/help"
        html = """<head><meta property="og:title" content="Página">
        <meta property="og:image" content="cover.png"></head>""".encode()
        image = io.BytesIO()
        Image.new("RGB", (800, 400)).save(image, format="PNG")
        with patch.object(link_preview, "_fetch", side_effect=[
            (url, html, "text/html"), (url, image.getvalue(), "image/png"),
        ]) as fetch:
            card = link_preview.read_card(self.env["mail.link.preview"], url)
        self.assertEqual(fetch.call_args.args[0], "https://example.com/cover.png")
        self.assertEqual(card["title"], "Página")
        self.assertTrue(card["image"])
        checked = link_preview.checked_card("Veja " + url, url, card)
        self.assertEqual(checked["url"], url)
        self.assertTrue(checked["image"])
        for bad in (url + " " + url, "outro", "https://example.com " + url):
            with self.assertRaises(ValidationError):
                link_preview.checked_card(bad, url, card)

    def test_disabled_or_local_preview_never_resolves(self):
        mail = self.env["mail.link.preview"]
        with patch.object(link_preview.socket, "getaddrinfo") as dns:
            for url in ("https://localhost", "https://example.internal", "http://example.com",
                        "https://example.org/my/orders/1?access_token=test",
                        "https://example.org/?lang=pt&%74oken=demo", "https://example.org/?X-Amz-Signature=test",
                        "https://user@example.com", "https://127.0.0.1", "https://example.org:22"):
                self.assertFalse(link_preview.read_card(mail, url))
            self.env["ir.config_parameter"].sudo().set_param("mail.link_preview_throttle", "0")
            self.assertFalse(link_preview.read_card(mail, "https://example.com"))
            dns.assert_not_called()

    def test_preview_checks_dns_redirects_and_response_limits(self):

        url = "https://example.com/a?b=c#fragment"
        public = "93.184.216.34"

        def answers(*hosts):
            return [(None, None, None, None, (host, 443)) for host in hosts]

        with patch.object(link_preview.socket, "getaddrinfo") as dns, \
                patch.object(link_preview, "HTTPSConnectionPool") as pool:
            client = pool.return_value.__enter__.return_value
            reply = client.urlopen.return_value
            for bad in ("127.0.0.1", "192.168.0.1", "169.254.169.254", "100.64.0.1",
                        "::1", "fe80::1", "ff02::1", "::ffff:127.0.0.1"):
                dns.return_value = answers(public, bad)
                self.assertFalse(link_preview.read_card(self.env["mail.link.preview"], url))
            pool.assert_not_called()
            dns.side_effect = [answers(public), answers("10.1.2.3")]
            reply.status = 302
            reply.headers = {"Location": "https://other.example.com/test"}
            self.assertFalse(link_preview.read_card(self.env["mail.link.preview"], url))
            pool.assert_called_once()
            self.assertEqual(pool.call_args.args[0], public)
            self.assertEqual(pool.call_args.kwargs["server_hostname"], "example.com")
            self.assertEqual(client.urlopen.call_args.args, ("GET", "/a?b=c"))
            self.assertFalse(client.urlopen.call_args.kwargs["redirect"])
            reply.close.assert_called_once()
            dns.side_effect = None
            dns.return_value = answers(public)
            reply.status = 200
            reply.headers = {"Content-Type": "image/jpeg"}
            reply.stream.return_value = [b"x"*8192]*257
            with self.assertRaises(ValueError):
                link_preview._fetch(url, time.monotonic()+2, image=True)
