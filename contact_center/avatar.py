# License AGPL-3.0-or-later
"""Only local, authorized thumbnails. Never fetch profile photos to render a page."""
import base64
from io import BytesIO
from urllib.parse import urlsplit

import requests
from PIL import Image
from urllib3.exceptions import HTTPError

from odoo import http, models
from odoo.exceptions import AccessError, MissingError
from odoo.http import request
from odoo.tools.mimetypes import guess_mimetype


PICTURE_LIMIT = 1024 * 1024


def picture(result, field, host):
    """Validate relay bytes and direct CDN responses identically. No remote markup."""
    try:
        if "cc_photo" in result:
            encoded = result["cc_photo"]
            if not encoded:
                return False
            if not isinstance(encoded, str) or len(encoded) > 4 * ((PICTURE_LIMIT + 2) // 3):
                raise ValueError()
            raw = base64.b64decode(encoded, validate=True)
        else:
            url = result.get(field)
            if not url:
                return False
            parsed = urlsplit(url)
            if parsed.scheme != "https" or parsed.netloc != host:
                raise ValueError()
            with requests.get(url, stream=True, timeout=(3, 5), allow_redirects=False,
                              headers={"Accept-Encoding": "identity"}) as response:
                if (response.status_code != 200
                        or response.headers.get("Content-Encoding", "identity") != "identity"):
                    raise ValueError()
                raw = response.raw.read(PICTURE_LIMIT + 1)
        if len(raw) > PICTURE_LIMIT:
            raise ValueError()
        with Image.open(BytesIO(raw), formats=["JPEG", "PNG"]) as image:
            if image.width * image.height > 4_000_000:
                raise ValueError()
            image.thumbnail((384, 384))
            out = BytesIO()
            image.convert("RGB").save(out, format="JPEG", quality=85)
        return base64.b64encode(out.getvalue()).decode()
    except (requests.RequestException, HTTPError, OSError, ValueError, Image.DecompressionBombError):
        raise ValueError() from None


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _avatar_versions(self, partner_ids):
        # Only for IDs previously authorized by _linked_contacts. bin_size on
        # image_128 can still read every file in Odoo 16. Use metadata only.
        self.env["res.partner"].check_field_access_rights("read", ["image_128"])
        # Like the native Binary field, inspect res_field metadata as sudo.
        # The endpoint reads the actual field as the caller, never via raw.
        files = self.env["ir.attachment"].sudo().search_read([
            ("res_model", "=", "res.partner"), ("res_field", "=", "image_128"),
            ("res_id", "in", partner_ids), ("type", "=", "binary"),
            ("mimetype", "in", ("image/jpeg", "image/png", "image/webp", "image/gif")),
            ("checksum", "!=", False),
        ], ["res_id", "checksum"], order="id")
        return {f["res_id"]: f"p{f['id']}-{f['checksum'][:16]}" for f in files}

    def _contact_avatars(self, rows, contacts):
        if not contacts:
            return
        try:
            versions = self._avatar_versions(list({p.id for p in contacts.values()}))
        except AccessError:
            return
        for row in rows:
            partner = contacts.get(row["id"])
            if partner and partner.id in versions:
                row["avatar"] = f"/contact-center/avatar/{row['id']}/{versions[partner.id]}"

    def _avatar_bytes(self, channel_id, version):
        ch = self._checked(channel_id)
        partner = self._linked_contacts(ch).get(ch.id)
        if not partner or version != self._avatar_versions(partner.ids).get(partner.id):
            return False
        return partner.image_128


class Avatar(http.Controller):
    @http.route("/contact-center/avatar/<int:channel_id>/<string:version>",
                type="http", auth="user", methods=["GET", "HEAD"])
    def content(self, channel_id, version, **kwargs):
        if not 0 < channel_id <= 2147483647:
            return request.not_found()
        try:
            panel = request.env["cc.inbox"].sudo(False)
            photo = panel._avatar_bytes(channel_id, version)
            raw = base64.b64decode(photo) if photo else b""
            mime = guess_mimetype(raw) if raw else None
            if mime not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
                return request.not_found()
            return request.make_response(raw, headers=[
                ("Content-Type", mime), ("Cache-Control", "private, no-store"),
                ("X-Content-Type-Options", "nosniff"), ("Content-Security-Policy", "default-src 'none'"),
            ])
        except (AccessError, MissingError, FileNotFoundError, ValueError):
            return request.not_found()
