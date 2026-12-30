# License AGPL-3.0-or-later
"""One private attachment per media message, no provider URLs or extra filestore."""

import re
from collections import defaultdict
from datetime import timedelta
from io import BytesIO

from odoo import _, fields, models
from odoo.exceptions import AccessError, MissingError, ValidationError
from odoo.tools import html2plaintext
from PIL import Image

from .inbox import CHANNEL

# Application ceilings. Adapters can impose lower transport limits.
MAX_SEND = 37 * 1024 * 1024
MAX_RECEIVE = 127 * 1024 * 1024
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
    "sticker": "Figurinha",
    "gif": "GIF",
    "ptv": "Nota de vídeo",
}


# Documents are always downloaded. Never render arbitrary user-controlled HTML or SVG.
DOCUMENTS = {
    "doc": "application/msword", "xls": "application/vnd.ms-excel",
    "ppt": "application/vnd.ms-powerpoint", "zip": "application/zip",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "odt": "application/vnd.oasis.opendocument.text",
    "ods": "application/vnd.oasis.opendocument.spreadsheet",
    "odp": "application/vnd.oasis.opendocument.presentation",
    "csv": "text/csv", "txt": "text/plain",
    "rar": "application/vnd.rar", "7z": "application/x-7z-compressed",
}
TYPES.update({mime: ("file", ext) for ext, mime in DOCUMENTS.items()})
TYPES.update({"image/webp": ("sticker", "webp"), "image/gif": ("gif", "gif")})


def _format(raw):
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP" and len(raw) <= 500 * 1024:
        # Odoo preloads a restricted set of Pillow plugins. Do not change its global decoders.
        try:
            from PIL import _webp

            info = _webp.WebPAnimDecoder(raw).get_info()
            width, height = info[0] if isinstance(info[0], tuple) else info[:2]
            if 0 < width <= 512 and 0 < height <= 512:
                return "image/webp"
        except (ImportError, AttributeError, OSError, ValueError, RuntimeError):
            pass
        return None
    if raw.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a")):
        try:
            with Image.open(BytesIO(raw)) as image:
                if image.width * image.height > 20000000 or image.format not in ("JPEG", "PNG", "GIF"):
                    return None
                if image.format == "JPEG" and not raw.endswith(b"\xff\xd9"):
                    # Some cameras append one JFXX extension after EOI. Check
                    # the APP0 length and decode the scan, keeping the original.
                    end = raw.rfind(b"\xff\xd9\xff\xe0", -65539)
                    if (end < 0 or not raw.startswith(b"JFXX\0", end + 6)
                            or int.from_bytes(raw[end + 4:end + 6], "big") != len(raw) - end - 4):
                        return None
                    image.load()
                else:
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


def _document(raw, name):
    """Recognize common documents without unpacking untrusted archives."""
    ext = name.lower().rsplit(".", 1)[-1]
    if ext not in DOCUMENTS:
        return None
    if ext in ("txt", "csv"):
        if b"\0" in raw:
            return None
        try:
            raw[:65536].decode("utf-8", errors="strict")
        except UnicodeError as exc:
            if exc.reason != "unexpected end of data" or len(raw) <= 65536:
                return None
    elif ext in ("doc", "xls", "ppt"):
        if not raw.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
            return None
    elif ext == "rar":
        if not raw.startswith(b"Rar!\x1a\x07"):
            return None
    elif ext == "7z":
        if not raw.startswith(b"7z\xbc\xaf\x27\x1c"):
            return None
    else:
        if not raw.startswith((b"PK\x03\x04", b"PK\x05\x06")) or b"PK\x05\x06" not in raw[-65557:]:
            return None
        marker = {"docx": b"word/", "xlsx": b"xl/", "pptx": b"ppt/"}.get(ext)
        if marker and (marker not in raw or b"[Content_Types].xml" not in raw):
            return None
        if ext in ("odt", "ods", "odp") and DOCUMENTS[ext].encode() not in raw[:2048]:
            return None
    return DOCUMENTS[ext]


def prepare_file(raw, name, *, voice=False, expected=None, note=False):
    """Return safe metadata only after inspecting the bytes, not the HTTP MIME."""
    if not isinstance(raw, bytes) or not raw or len(raw) > (MAX_RECEIVE if expected else MAX_SEND):
        raise ValidationError(_("Arquivo vazio ou acima do limite."))
    mime = _format(raw) or _document(raw, name)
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
    if note:
        if mime != "video/mp4":
            raise ValidationError(_("A nota de vídeo precisa ser um MP4."))
        kind = "ptv"
    base = re.split(r"[\\/]", name or "")[-1].rsplit(".", 1)[0]
    base = re.sub(r"[^\w -]", "_", base).strip("_ ")[:96] or kind
    return dict(kind=kind, name=base + "." + extension, mimetype=mime, raw=raw)


DOWNLOAD_MIME = "application/octet-stream"


def prepare_received(raw, name, mime, kind, *, download_only=False):
    """Keep a private download when the received media has no safe preview."""
    if mime in TYPES and not download_only:
        try:
            return prepare_file(raw, name, expected=mime, voice=kind == "voice", note=kind == "ptv")
        except ValidationError:
            pass  # Apply the stricter download policy below.
    return prepare_download(raw, name, mime)


def prepare_download(raw, name, mime):
    """Never infer an inline type or extract received files."""
    leaf = re.split(r"[\\/]", name or "")[-1]
    stem, _, ext = leaf.rpartition(".")
    ext = ext.lower()
    head = raw[:4096].removeprefix(b"\xef\xbb\xbf").lstrip().lower()
    if (not raw or len(raw) > MAX_RECEIVE
            or raw.startswith((b"MZ", b"\x7fELF", b"#!"))
            or mime in ("text/html", "image/svg+xml", "application/javascript", "text/javascript")
            or (mime in ("text/xml", "application/xml") and ext != "xml")
            or head.startswith((b"<!doctype", b"<html", b"<svg", b"<script"))
            or ext in {"exe", "com", "bat", "cmd", "ps1", "msi", "apk", "scr", "js",
                       "vbs", "html", "htm", "svg", "lnk", "url", "hta"}):
        raise ValidationError(_("Documento indisponível."))
    # Only keep .xml for ordinary XML, including electronic invoices.
    if ext == "xml" and mime in ("text/xml", "application/xml", DOWNLOAD_MIME):
        # Require a root element within the bounded prefix, without a DTD or stylesheet.
        root = re.match(rb"(?:<\?xml\s[^<>]*\?>\s*)?<([a-z_][\w.:-]*)(?=[\s/>])", head)
        if (not root or root[1].split(b":")[-1] in (b"html", b"svg", b"script")
                or any(tag in head for tag in (b"<!doctype", b"<?xml-stylesheet", b"<script"))):
            raise ValidationError(_("Documento XML inválido."))
    else:
        stem, ext = leaf, "bin"
    base = re.sub(r"[^\w -]", "_", stem).strip("_ ")[:96] or "arquivo"
    return dict(kind="file", name=base + "." + ext, mimetype=DOWNLOAD_MIME, raw=raw)


class Attachment(models.Model):
    _inherit = "ir.attachment"

    def _compute_mimetype(self, values):
        # Odoo normally re-detects generic binary types, including active formats.
        if (self.env.su and self.env.context.get("cc_private_media")
                and values.get("mimetype") == DOWNLOAD_MIME):
            return DOWNLOAD_MIME
        return super()._compute_mimetype(values)

    def _index(self, bin_data, file_type, checksum=None):
        # A text document can otherwise be duplicated in full into the database.
        if self.env.su and self.env.context.get("cc_private_media"):
            return False
        return super()._index(bin_data, file_type, checksum=checksum)


class Message(models.Model):
    _inherit = "mail.message"

    cc_media_kind = fields.Selection(list(LABELS.items()), copy=False)
    cc_media_state = fields.Selection(
        [
            ("pending", "Recebendo"),
            ("linked", "Anexos de origem"),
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
        if self.cc_expired:
            return _("Mensagem expirada")
        return self._cc_text() or (_("Mídia expirada") if self.cc_media_expired else LABELS.get(self.cc_media_kind, ""))

    def _cc_text(self):
        body = str(self.body or "")
        # Avoid parsing an HTML tree for a plain single paragraph. Keep Odoo's
        # conversion for entities, markup, line breaks and whitespace handling.
        plain = body[3:-4] if body.startswith("<p>") and body.endswith("</p>") else body
        if plain and not re.search(r"[<>&\x00-\x1f\x85\u2028\u2029]|  ", plain) and plain.strip():
            return plain.strip()
        return html2plaintext(body)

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

    def _cc_original_files(self):
        """Read-only links. Never pass a document owner's file to _cc_file or retention."""
        linked = self.filtered(
            lambda m: m.cc_media_state == "linked" and not m.cc_media_kind
            and not (m.cc_revoked or m.cc_expired or m.cc_media_expired)
            and m.cc_channel_id and m.model == CHANNEL and m.res_id == m.cc_channel_id.id
        )
        if not linked:
            return {}
        linked = linked.with_context({}, allowed_company_ids=[self.env.company.id])
        # Attachment.check skips missing owners. Check existence and record rules
        # per model first, then the attachment and any protected binary field.
        owners = defaultdict(set)
        candidates = {}
        for f in linked.attachment_ids.sudo():
            if (f.type != "binary" or f.public or f.access_token or not f.checksum
                    or not f.res_id or not f.res_model or f.res_model not in linked.env
                    or f.res_model in ("cc.document.snapshot", "ir.attachment")):
                continue
            model = linked.env[f.res_model]
            field = model._fields.get(f.res_field)
            if model._transient or model._abstract or (f.res_field and (not field or field.type != "binary")):
                continue
            owners[f.res_model].add(f.res_id)
            candidates[f.id] = (f.res_model, f.res_id)
        visible = set()
        for model, ids in owners.items():
            try:
                docs = linked.env[model].with_context(active_test=False).search([("id", "in", list(ids))])
                visible.update((model, rid) for rid in docs.ids)
            except (AccessError, MissingError):
                continue
        sources = linked._cc_readable_sources([fid for fid, owner in candidates.items() if owner in visible])
        result = {}
        for msg in linked:
            for fid in msg.attachment_ids.ids:
                if fid not in sources:
                    continue
                model, rid = candidates[fid]
                if (model == CHANNEL and rid != msg.cc_channel_id.id) or (model == "mail.message" and rid != msg.id):
                    continue
                result.setdefault(msg.id, {})[fid] = sources[fid]
        return result

    def _cc_page_media(self):
        """Assemble metadata only for media on a single visible history page."""
        messages = self.filtered(lambda m: m.cc_media_kind)
        if not messages:
            return {}
        pdfs = messages.filtered(lambda m: m.cc_media_kind == "pdf" and m.cc_media_state == "ready")
        files = pdfs._cc_snapshot_files()
        return {m.id: m._cc_media_info(files) for m in messages}

    def _cc_media_info(self, files=None):
        if not self.cc_media_kind or self.cc_revoked:
            return False
        result = {"kind": self.cc_media_kind, "state": self.cc_media_state, "id": False}
        if self.cc_media_state == "ready":
            file = files[self.id] if files is not None and self.id in files else self._cc_file()
            if file:
                result.update(id=file.id, mime=file.mimetype, name=file.name, size=file.file_size)
            else:
                result["state"] = "unavailable"
        elif (
            self.cc_media_state == "pending"
            and self.create_date < fields.Datetime.now() - timedelta(minutes=5)
        ):
            # A slow or interrupted capture does not prove that the source expired.
            result["state"] = "unavailable"
        return result

    def _cc_attach(self, content):
        self.ensure_one()
        if (not self.env.su or not self.cc_channel_id or self.cc_revoked
                or self.cc_media_expired or self.attachment_ids):
            raise ValidationError(_("Não é possível anexar o arquivo."))
        attachment = (
            self.env["ir.attachment"]
            .with_context(image_no_postprocess=True, cc_private_media=True)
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
        raw = content["raw"]
        if (
            attachment.file_size != len(raw)
            or attachment.mimetype != content["mimetype"]
            or attachment.raw != raw
        ):
            raise ValidationError(_("Não foi possível conferir o arquivo salvo."))
        attachment.invalidate_recordset(["raw"])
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
