# License AGPL-3.0-or-later
from odoo import http
from odoo.exceptions import AccessError, MissingError, UserError
from odoo.http import request

from .media import MAX_SEND


class Media(http.Controller):
    @http.route(
        "/contact-center/media/<int:message_id>/<int:attachment_id>",
        type="http",
        auth="user",
        methods=["GET", "HEAD"],
    )
    def content(self, message_id, attachment_id, download=False, thumbnail=False, **kwargs):
        try:
            msg = request.env["mail.message"].search(
                [
                    ("id", "=", message_id),
                    ("cc_channel_id", "!=", False),
                    ("cc_revoked", "=", False),
                    ("cc_media_state", "in", ["ready", "linked"]),
                ],
                limit=1,
            )
            if not msg:
                return request.not_found()
            request.env["cc.inbox"]._checked(msg.cc_channel_id.id)
            if msg.cc_media_state == "linked":
                attachment = msg._cc_original_files().get(msg.id, {}).get(attachment_id)
            else:
                attachment = msg._cc_file()
            if not attachment or attachment.id != attachment_id:
                return request.not_found()
            attachment.check("read")
            binary = request.env["ir.binary"]
            if thumbnail:
                if msg.cc_media_kind != "image" or attachment.mimetype not in ("image/png", "image/jpeg"):
                    return request.not_found()
                stream = binary._get_image_stream_from(
                    attachment, "raw", filename=attachment.name, width=540, height=360
                )
            else:
                stream = binary._get_stream_from(attachment, "raw", filename=attachment.name)
            if stream.type not in ("path", "data"):
                return request.not_found()
            stream.conditional = True
            stream.public = False
            response = stream.get_response(
                as_attachment=bool(download)
                or msg.cc_media_kind not in ("voice", "audio", "image", "video", "pdf", "gif", "ptv", "sticker"),
                max_age=0,
            )
            response.headers.update(
                {
                    "Cache-Control": "private, no-store",
                    "X-Content-Type-Options": "nosniff",
                    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
                    "Referrer-Policy": "no-referrer",
                }
            )
            return response
        except (AccessError, MissingError, FileNotFoundError):
            return request.not_found()

    @http.route("/contact-center/media/send", type="http", auth="user", methods=["POST"], csrf=True, max_content_length=MAX_SEND + 65536)
    def upload(self, **kwargs):
        req = request.httprequest
        files = req.files.getlist("file")
        if len(files) != 1 or not req.content_length or req.content_length > MAX_SEND + 65536:
            return request.make_json_response(
                {"error": "Envie um arquivo de até 37 MiB."}, status=413
            )
        form = req.form
        try:
            with request.env.cr.savepoint():
                panel = request.env["cc.inbox"]
                cid = int(form["channel_id"])
                panel._checked(cid)
                content = {
                    "raw": files[0].read(MAX_SEND + 1),
                    "note": form.get("note") == "1",
                    "name": files[0].filename,
                    "voice": form.get("voice") == "1",
                }
                panel.perform(
                    cid,
                    "send",
                    {
                        "upload": content,
                        "key": form["key"],
                        "text": form.get("text", "").strip(),
                        "destination": form["destination"],
                        "route_revision": form.get("route_revision"),
                        **({"provider": form["provider"]} if "provider" in form else {}),
                        "reply_to": int(form.get("reply_to") or 0) or False,
                    },
                )
        except (AccessError, MissingError):
            return request.make_json_response(
                {"error": "Conversa ou arquivo indisponível."}, status=403
            )
        except (ValueError, KeyError):
            return request.make_json_response({"error": "Dados de envio inválidos."}, status=400)
        except UserError as exc:
            return request.make_json_response({"error": str(exc)}, status=400)
        return request.make_json_response({"ok": True})
