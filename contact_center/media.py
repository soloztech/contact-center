# License AGPL-3.0-or-later
"""One private attachment per media message, no provider URLs or extra filestore."""

import re
from datetime import timedelta
from io import BytesIO

from odoo import _, fields, models
from odoo.exceptions import ValidationError
from odoo.tools import html2plaintext
from PIL import Image

from .inbox import CHANNEL

MAX_RECEIVE = 8 * 1024 * 1024
MAX_SEND = 5 * 1024 * 1024
TYPES = {
    "image/jpeg": ("image", "jpg"),
    "image/png": ("image", "png"),
    "audio/ogg": ("audio", "ogg"),
    "audio/mpeg": ("audio", "mp3"),
    "audio/mp4": ("audio", "m4a"),
    "audio/webm": ("audio", "webm"),
    "application/pdf": ("pdf", "pdf"),
    "video/mp4": ("video", "mp4"),
}
LABELS = {
    "voice": "Mensagem de voz",
    "audio": "Áudio",
    "image": "Imagem",
    "pdf": "Documento PDF",
    "video": "Vídeo",
    "file": "Arquivo",
}


def _format(raw):
    if raw.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")):
        try:
            with Image.open(BytesIO(raw)) as image:
                if image.width * image.height > 20000000 or image.format not in ("JPEG", "PNG"):
                    return None
                if image.format == "JPEG" and not raw.endswith(b"\xff\xd9"):
                    return None
                image.verify()
                return Image.MIME[image.format]
        except (OSError, ValueError, Image.DecompressionBombError, SyntaxError):
            return None
    if re.match(rb"%PDF-\d\.\d", raw) and b"%%EOF" in raw[-1024:]:
        return "application/pdf"
    if raw.startswith(b"OggS") and (b"OpusHead" in raw[:128] or b"vorbis" in raw[:128]):
        return "audio/ogg"
    if raw.startswith(b"\x1aE\xdf\xa3") and b"webm" in raw[:128]:
        # Match CodecID elements. A seek table can mention the first cluster before the tracks.
        tracks = raw[:4096]
        if (
            b"\x86\x86A_OPUS" in tracks
            and b"OpusHead" in tracks
            and not re.search(rb"\x86[\x82-\xfe]V_", tracks)
        ):
            return "audio/webm"
    if raw[4:8] == b"ftyp" and b"moov" in raw:
        if b"vide" in raw:
            return "video/mp4"
        if b"soun" in raw:
            return "audio/mp4"
    if len(raw) > 128 and (
        raw.startswith(b"ID3") or raw[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")
    ):
        return "audio/mpeg"
    return None


def prepare_file(raw, name, *, voice=False, expected=None):
    """Return safe metadata only after inspecting the bytes, not the HTTP MIME."""
    if not isinstance(raw, bytes) or not raw or len(raw) > (MAX_RECEIVE if expected else MAX_SEND):
        raise ValidationError(_("Arquivo vazio ou acima do limite."))
    mime = _format(raw)
    if mime not in TYPES or (expected and expected != mime):
        raise ValidationError(_("Formato inválido ou não suportado."))
    kind, extension = TYPES[mime]
    if voice:
        if mime not in ("audio/webm", "audio/ogg", "audio/mp4") or (
            mime == "audio/ogg" and b"OpusHead" not in raw[:128]
        ):
            raise ValidationError(_("Formato da gravação não suportado."))
        kind = "voice"
    if not expected and mime == "audio/webm" and not voice:
        raise ValidationError(_("Use o gravador para enviar voz em WebM."))
    if not expected and kind == "video":
        raise ValidationError(_("Envio de vídeo ainda não habilitado."))
    base = re.split(r"[\\/]", name or "")[-1].rsplit(".", 1)[0]
    base = re.sub(r"[^\w -]", "_", base).strip("_ ")[:96] or kind
    return dict(kind=kind, name=base + "." + extension, mimetype=mime, raw=raw)


class Message(models.Model):
    _inherit = "mail.message"

    cc_media_kind = fields.Selection(list(LABELS.items()), copy=False)
    cc_media_state = fields.Selection(
        [
            ("pending", "Recebendo"),
            ("ready", "Disponível"),
            ("unavailable", "Sem arquivo"),
            ("too_large", "Acima do limite"),
            ("unsupported", "Formato não suportado"),
            ("expired", "Expirado"),
            ("failed", "Falha na captura"),
        ],
        copy=False,
    )

    def _cc_preview(self):
        body = self.body or ""
        # Avoid parsing an HTML tree for a plain single paragraph. Keep Odoo's
        # conversion for entities, markup, line breaks and whitespace handling.
        plain = body[3:-4] if body.startswith("<p>") and body.endswith("</p>") else body
        if plain and not re.search(r"[<>&\r\n]|  ", plain) and plain.strip():
            return plain.strip()
        return html2plaintext(body) or LABELS.get(self.cc_media_kind, "")

    def _cc_file(self):
        self.ensure_one()
        files = self.attachment_ids
        if (
            not self.cc_revoked
            and self.cc_media_kind
            and self.cc_channel_id
            and len(files) == 1
            and files.res_model == CHANNEL
            and files.res_id == self.cc_channel_id.id
            and files.type == "binary"
            and not files.public
            and not files.access_token
        ):
            return files
        return self.env["ir.attachment"]

    def _cc_media_info(self):
        if not self.cc_media_kind or self.cc_revoked:
            return False
        result = {"kind": self.cc_media_kind, "state": self.cc_media_state, "id": False}
        if self.cc_media_state == "ready":
            file = self._cc_file()
            if file:
                result.update(id=file.id, mime=file.mimetype, name=file.name, size=file.file_size)
            else:
                result["state"] = "unavailable"
        elif (
            self.cc_media_state == "pending"
            and self.create_date < fields.Datetime.now() - timedelta(minutes=3)
        ):
            result["state"] = "expired"
        return result

    def _cc_attach(self, content):
        self.ensure_one()
        if not self.env.su or not self.cc_channel_id or self.cc_revoked or self.attachment_ids:
            raise ValidationError(_("Não é possível anexar o arquivo."))
        attachment = (
            self.env["ir.attachment"]
            .with_context(image_no_postprocess=True)
            .create(
                {
                    "res_model": CHANNEL,
                    "res_id": self.cc_channel_id.id,
                    "type": "binary",
                    "public": False,
                    "name": content["name"],
                    "raw": content["raw"],
                    "mimetype": content["mimetype"],
                }
            )
        )
        attachment.invalidate_recordset(["raw"])
        if attachment.raw != content["raw"] or attachment.mimetype != content["mimetype"]:
            raise ValidationError(_("Não foi possível conferir o arquivo salvo."))
        self.write(
            {
                "attachment_ids": [(4, attachment.id)],
                "cc_media_state": "ready",
                "cc_media_kind": content["kind"],
            }
        )

    def _cc_revoke_file(self):
        file = self._cc_file()
        if file:
            self.write({"attachment_ids": [(3, file.id)]})
            if not self.search_count([("attachment_ids", "in", file.ids)]):
                file.unlink()
        self.write({"cc_media_state": False, "cc_media_kind": False})
