# License AGPL-3.0-or-later
"""Read-only navigation over existing private messages; no attachment catalogue."""

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .inbox import _message_row, _relative

PAGE = 24
KINDS = {
    "image": ["image", "sticker", "gif"],
    "audio": ["audio", "voice"],
    "video": ["video", "ptv"],
    "document": ["pdf", "file"],
}
READY = [("cc_media_state", "=", "ready"), ("cc_revoked", "=", False)]


def _history(env):
    messages = env["mail.message"]
    # Odoo 18 Mail executes its visibility query without flushing custom
    # domain fields. Include attachments received/revoked in this transaction.
    messages.flush_model(["cc_media_state", "cc_media_kind", "cc_revoked", "date", "cc_channel_id"])
    return messages


def _anchor(self, domain, mid):
    if type(mid) is int and 0 < mid <= 2147483647:
        msg = self.search(domain + [("id", "=", mid)], limit=1)
        if msg and msg.date:
            return msg
    raise AccessError(_("Mensagem indisponível nesta conversa."))


def _window(messages, scope, target):
    older = messages.search(scope + _relative(target, "<"), order="date desc,id desc", limit=10)
    newer = messages.search(scope + _relative(target, ">"), order="date,id", limit=10)
    window = messages.browse(older.ids[::-1] + [target.id] + newer.ids)
    media = window._cc_page_media()
    rows = [_message_row(m, media) for m in window]
    for row in rows:
        if row["revoked"]:
            row["body"] = ""
    return rows


class Inbox(models.Model):
    _inherit = "cc.inbox"

    @api.model
    def get_files(self, channel_id, kind="", start="", end="", before=False):
        ch = self._checked(channel_id)
        if not isinstance(kind, str) or (kind and kind not in KINDS):
            raise ValidationError(_("Tipo de arquivo inválido."))
        messages = _history(self.env)
        scope = [("cc_channel_id", "=", ch.id)]
        domain = scope + READY
        if kind:
            domain.append(("cc_media_kind", "in", KINDS[kind]))
        lower = self._day_bound(start) if start != "" else None
        upper = self._day_bound(end, following=True) if end != "" else None
        if lower and upper and lower >= upper:
            raise ValidationError(_("Confira as datas de início e fim."))
        if lower:
            domain.append(("date", ">=", lower))
        if upper:
            domain.append(("date", "<", upper))
        if before is not False:
            # A revoked cursor still denotes a position, never a downloadable file.
            domain += _relative(_anchor(messages, scope, before), "<")
        page = messages.search(domain, order="date desc,id desc", limit=PAGE + 1)
        more = len(page) > PAGE
        items = []
        page = page[:PAGE]
        by_message = page._cc_page_media()
        for msg in page:
            media = by_message.get(msg.id)
            if media and media.get("id"):
                items.append(
                    dict(
                        id=msg.id,
                        author=msg.author_id.name or msg.author_guest_id.name or "",
                        date=fields.Datetime.to_string(msg.date),
                        direction=msg.cc_direction,
                        body=msg._cc_text()[:160],
                        media=media,
                    )
                )
        return dict(items=items, more=more, next=page[PAGE - 1].id if more else False)

    @api.model
    def message_context(self, channel_id, message_id):
        """Seek directly to the original without changing read state or the active draft."""
        ch = self._checked(channel_id)
        messages = _history(self.env)
        scope = [("cc_channel_id", "=", ch.id)]
        target = _anchor(messages, scope + READY, message_id)
        if not target._cc_file():
            raise AccessError(_("Arquivo indisponível."))
        return _window(messages, scope, target)
