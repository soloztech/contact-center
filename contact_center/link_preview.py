# License AGPL-3.0-or-later
"""Read public Open Graph data without saving an unsent draft in Mail."""

import base64
import io
import secrets
import ipaddress
import re
import socket
import ssl
import time
from urllib.parse import parse_qsl, quote, urljoin, urlsplit

from lxml.etree import LxmlError
from PIL import Image
from requests import Response
from urllib3 import HTTPSConnectionPool, Timeout
from urllib3.exceptions import HTTPError

from odoo import _, api, models
from odoo.exceptions import AccessError, ValidationError
from odoo.tools.misc import hmac

HTML_LIMIT = 256 * 1024
IMAGE_LIMIT = 2 * 1024 * 1024
# In particular, do not forward a pasted address or an og:image to a remote
# thumbnail service. Apply the same rules to the document, redirects and images.
HOST = re.compile(r"(?:[a-z0-9][a-z0-9-]{0,62}\.)+[a-z]{2,63}")
UNAVAILABLE = (HTTPError, OSError, ValueError, LookupError, LxmlError, TypeError)


def public_host(url):
    if (not isinstance(url, str) or len(url) > 2048 or
            re.search(r'[\s\\\x00-\x1f\x7f<>"\']', url)):
        raise ValueError
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or parsed.netloc.lower() != host or len(host) > 253
            or not HOST.fullmatch(host)
            or host.endswith((".local", ".localhost", ".internal", ".lan", ".home.arpa", ".onion"))):
        raise ValueError
    return host


def _address(host):
    # Check every answer, then pin the socket to the selected numeric address.
    # No second lookup of the hostname between validation and connect.
    answers = socket.getaddrinfo(host + ".", 443, type=socket.SOCK_STREAM)
    addresses = []
    for answer in answers:
        ip = ipaddress.ip_address(answer[4][0])
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback
                or ip.is_link_local or ip.is_unspecified
                or (ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo
                                         or ip not in ipaddress.ip_network("2000::/3")))):
            raise ValueError
        addresses.append(ip)
    return str(min(addresses, key=lambda ip: ip.version))


def _fetch(url, deadline, *, image=False):
    for _ in range(3):
        if time.monotonic() >= deadline:
            raise TimeoutError
        host = public_host(url)
        # Avoid visiting portal, reset and signed links while the operator is typing.
        parsed = urlsplit(url)
        if any(name.lower() in {"access_token", "token", "auth", "code", "signature", "x-amz-signature"}
               for name, _ in parse_qsl(parsed.query, keep_blank_values=True)):
            raise ValueError
        address = _address(host)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        # Keep SNI, certificate verification and Host bound to the URL. Do
        # not inherit cookies, credentials, proxies or automatic redirects.
        with HTTPSConnectionPool(
            address, port=443, server_hostname=host, assert_hostname=host,
            cert_reqs=ssl.CERT_REQUIRED, timeout=Timeout(total=remaining, connect=1.5, read=1.5),
        ) as pool:
            path = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
            if parsed.query:
                path += "?" + quote(parsed.query, safe="/?%:@!$&'()*+,;=-._~")
            response = pool.urlopen(
                "GET", path, redirect=False, retries=False, preload_content=False,
                headers={"Host": host, "Accept-Encoding": "identity", "Odoo-Link-Preview": "True",
                         "User-Agent": "Mozilla/5.0 (compatible; Odoo Link Preview)"},
            )
            try:
                if response.status in (301, 302, 303, 307, 308):
                    url = urljoin(url, response.headers["Location"])
                    continue
                mime = response.headers.get("Content-Type", "").split(";")[0].lower().strip()
                allowed = ("image/jpeg", "image/png", "image/webp") if image else ("text/html",)
                if (response.status != 200 or mime not in allowed
                        or response.headers.get("Content-Encoding", "identity").lower() != "identity"):
                    raise ValueError
                limit = IMAGE_LIMIT if image else HTML_LIMIT
                if image and int(response.headers.get("Content-Length", 0)) > limit:
                    raise ValueError
                body = bytearray()
                for part in response.stream(8192, decode_content=False):
                    if time.monotonic() > deadline:
                        raise TimeoutError
                    body.extend(part)
                    if not image and (len(body) >= limit or b"</head>" in body[-8200:].lower()):
                        break
                    if len(body) > limit:
                        raise ValueError
                return url, bytes(body[:limit]), response.headers.get("Content-Type", "")
            finally:
                response.close()
    raise ValueError


def _html(mail, url, content, content_type):
    response = Response()
    response.raw = io.BytesIO(content)
    charset = re.search(r'charset\s*=\s*["\']?([a-z0-9._-]+)', content_type, re.I)
    response.encoding = charset[1] if charset else "utf-8"
    if not re.fullmatch(r"(?:utf-?8|windows-125[0-8]|iso-8859-\d+|us-ascii)", response.encoding, re.I):
        response.encoding = "utf-8"

    # The 16.0 parser expects a session. Its only GET reads our bounded
    # response, never the URL itself.
    class FetchedPage:
        def get(self, url, **kwargs):
            return response

    return mail._get_link_preview_from_html(url, FetchedPage())


def _clean(value, size):
    # One line, safe for the relay and the composer. Keep the URL separate.
    text = re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", " ", value or "")
    return " ".join(text.split())[:size].strip()


def thumbnail(data, *, downloaded=False):
    """Return an inline JPEG, stripped of metadata, never a remote image URL."""
    if not downloaded and (not isinstance(data, str) or len(data) > 350000):
        raise ValidationError("Escolha uma miniatura JPEG ou PNG de até 256 KiB.")
    try:
        raw = data if downloaded else base64.b64decode(data, validate=True)
        if len(raw) > (IMAGE_LIMIT if downloaded else 256 * 1024):
            raise ValueError
        formats = ["JPEG", "PNG", "WEBP"] if downloaded else ["JPEG", "PNG"]
        with Image.open(io.BytesIO(raw), formats=formats) as im:
            if (max(im.size) > (4096 if downloaded else 2048) or im.width * im.height > 8_000_000
                    or getattr(im, "is_animated", False)):
                raise ValueError
            im.thumbnail((480, 480))
            image = io.BytesIO()
            im.convert("RGB").save(image, "JPEG", quality=82)
            if image.tell() > 256 * 1024:
                raise ValueError
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        raise ValidationError("Miniatura inválida. Use JPEG ou PNG de até 2048 × 2048.")
    return base64.b64encode(image.getvalue()).decode("ascii")


def read_card(mail, url):
    if not mail._is_link_preview_enabled():
        return False
    deadline = time.monotonic() + 4
    try:
        final, content, content_type = _fetch(url, deadline)
        metadata = _html(mail, final, content, content_type)
        title = metadata and _clean(metadata.get("og_title"), 255)
        if not title:
            return False
    except UNAVAILABLE:
        return False
    card = dict(url=url, title=title, description=_clean(metadata.get("og_description"), 1024), image=False)
    if metadata.get("og_image"):
        try:
            image_url = urljoin(final, metadata["og_image"].strip())
            _, raw, _ = _fetch(image_url, deadline, image=True)
            card["image"] = thumbnail(raw, downloaded=True)
        except UNAVAILABLE + (ValidationError,):
            pass  # Preserve a useful text preview with the local icon.
    return card


def checked_card(text, url, card):
    """Validate the browser snapshot independently of how a connector transports it."""
    try:
        host = public_host(url)
        valid = (isinstance(text, str) and url in text.split()
                 and len(re.findall("https?://", text, re.I)) == 1)
    except ValueError:
        valid = False
    if not valid:
        raise ValidationError(_("Confira o endereço ou envie sem a prévia."))
    if card is None:
        return dict(url=url, title=host, description="", image=False)
    if (not isinstance(card, dict) or card.get("url") != url
            or card.keys() - {"url", "title", "description", "image"}):
        raise ValidationError(_("A prévia não corresponde ao link."))
    title = card.get("title")
    description = card.get("description", "")
    if (not isinstance(title, str) or not title.strip() or len(title) > 255
            or not isinstance(description, str) or len(description) > 1024
            or re.search(r"[\x00-\x1f\x7f]", title + description)):
        raise ValidationError(_("Título ou descrição inválidos."))
    return dict(url=url, title=title.strip(), description=description.strip(),
                image=thumbnail(card["image"]) if card.get("image") else False)


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _preview_destination(self, adapter, ch):
        # A connector may provide a cheaper lookup than reading the authorized
        # panel. Existing text-only connectors need no new methods or fields.
        if hasattr(adapter, "_cc_text_destination"):
            return adapter._cc_text_destination(ch.sudo())
        panel = self.get_panel(focus_id=ch.id, filters={})
        for row in [panel["focus"], *panel["conversations"]]:
            if row and row["id"] == ch.id and not row.get("blocked") and not row.get("read_only"):
                return row.get("destination")
        return False

    def _preview_proof(self, ch, adapter, destination, url):
        # A native preview can make the provider fetch a page. Only permit
        # URLs successfully previewed for this exact operator and route.
        return hmac(self.sudo().env, "cc.link.preview", (
            self.env.uid, ch.id, ch.cc_episode_id.id, adapter.connection_id.id,
            adapter.generation, destination, url,
        ))

    @api.model
    def preview_link(self, channel_id, destination, url, provider, route_revision):
        """Preview one URL for an authorized text composer, without sending or saving it."""
        self = self.with_context({}, allowed_company_ids=[self.env.company.id])
        if not isinstance(provider, str) or not provider or not isinstance(destination, str) or not destination:
            raise AccessError(_("Confira a conversa e a permissão de envio."))
        adapter = self._operation_adapter(channel_id, "text", provider)
        self._check_route_revision(adapter, route_revision)
        ch = self._checked(channel_id)
        if (not ch.cc_episode_id or self.env.user not in ch._cc_active(ch.cc_box_id._eligible())
                or destination != self._preview_destination(adapter, ch)):
            raise AccessError(_("Confira a conversa e a permissão de envio."))
        card = read_card(self.env["mail.link.preview"], url)
        if card and "native_preview" in adapter._cc_capabilities():
            card["proof"] = self._preview_proof(ch, adapter, destination, url)
        return card

    def _send_with_preview(self, adapter, ch, value, caps):
        """Pass only ordinary text to adapters without a preview transport."""
        if (value.keys() - {"key", "destination", "text", "reply_to", "link_url", "link_card"}
                or value.get("reply_to")):
            raise ValidationError(_("Envie a prévia sem citação, anexos ou menções."))
        payload = value.copy()
        url = payload.pop("link_url", None)
        snapshot = payload.pop("link_card", None)
        proof = None
        if isinstance(snapshot, dict) and "native_preview" in caps:
            snapshot = snapshot.copy()
            proof = snapshot.pop("proof", None)
        self._validate_text(payload.get("text"))
        card = checked_card(payload["text"], url, snapshot)
        if "native_preview" in caps and snapshot is not None:
            expected = self._preview_proof(ch, adapter, payload.get("destination"), url)
            if not isinstance(proof, str) or not proof.isascii() or not secrets.compare_digest(proof, expected):
                raise ValidationError(_("Atualize a prévia antes de enviar."))
            if self.env["mail.link.preview"]._is_link_preview_enabled():
                return adapter._cc_send_link(self, ch, payload, card)
        if "link_card" in caps:
            return adapter._cc_send_link(self, ch, payload, card)
        return adapter._cc_send(self, ch, payload)
