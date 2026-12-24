# License AGPL-3.0-or-later
"""On-demand text lookup and private favorites inside one authorized conversation."""
from html import escape

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .gallery import _anchor, _history, _window
from .inbox import _message_row, _relative
from .panel import _fold

PAGE = 20


def _term(value):
    if isinstance(value, str) and len(value) <= 128 and "\x00" not in value:
        folded = _fold(value.strip())
        if folded:
            return folded
    raise ValidationError(_("Digite até 128 caracteres para pesquisar."))


def _highlight(text, term, excerpt=False):
    """Return plain text slices for t-esc, preserving the original spelling."""
    folded = _fold(text)
    start = folded.find(term)
    if start == -1:
        return False
    end = start + len(term)
    if len(folded) != len(text):
        # A decomposed accent can occupy more than one source character.
        positions = [i for i, char in enumerate(text) for _ in _fold(char)]
        positions.append(len(text))
        start, end = positions[start], positions[end]
    left, match, right = text[:start], text[start:end], text[end:]
    if excerpt:
        if len(left) > 70:
            left = "…" + left[-70:]
        if len(right) > 100:
            right = right[:100] + "…"
    return [left, match, right]


# Restrict the private relation to this user, channel and a bounded window. Never
# query all of a user's starred IDs or read message contents through sudo.
_FAVORITES = """
    SELECT f.message_id FROM cc_preference_favorite_rel f
    JOIN cc_preference p ON p.id = f.preference_id
    WHERE p.user_id = %s AND p.channel_id = %s
"""


class Preference(models.Model):
    _inherit = "cc.preference"

    # Discuss stars would also put these messages in the native Odoo mailbox.
    favorite_message_ids = fields.Many2many(
        "mail.message", "cc_preference_favorite_rel", "preference_id", "message_id",
        groups="base.group_system", copy=False,
    )


def _page(messages, domain, condition, params):
    # Apply record rules before limiting. Mail checks its own access policies
    # on the resulting IDs. The inner limit keeps the indexed conversation scan.
    candidates = messages._where_calc(domain)
    candidates.add_where(condition, params)
    messages._apply_ir_rules(candidates, "read")
    candidates.order = "mail_message.date DESC, mail_message.id DESC"
    candidates.limit = PAGE + 1
    rows = messages.search([("id", "in", candidates)], order="date desc,id desc")
    return rows[:PAGE], rows[PAGE - 1].id if len(rows) > PAGE else False


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _favorite_ids(self, ch, msgs):
        ids = tuple(m.id for m in msgs if not m.cc_revoked)
        if not ids:
            return set()
        self.env["cc.preference"].flush_model(["user_id", "channel_id", "favorite_message_ids"])
        self.env.cr.execute(_FAVORITES + " AND f.message_id IN %s", [self.env.uid, ch.id, ids])
        return {mid for mid, in self.env.cr.fetchall()}

    @api.model
    def set_favorite(self, channel_id, message_id, favorite):
        if type(favorite) is not bool:
            raise ValidationError(_("Opção de favorito inválida."))
        self = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        ch = self._checked(channel_id)
        msg = _anchor(_history(self.env), [("cc_channel_id", "=", ch.id), ("cc_revoked", "=", False)], message_id)
        pref = self._personal_pref(ch, create=favorite)
        if pref and favorite != (msg.id in self._favorite_ids(ch, msg)):
            pref.write({"favorite_message_ids": [(4 if favorite else 3, msg.id)]})
            ch.cc_box_id._notify_agents(self.env.user)
        return favorite

    @api.model
    def list_favorites(self, channel_id, before=False):
        self = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        ch = self._checked(channel_id)
        messages = _history(self.env)
        scope = [("cc_channel_id", "=", ch.id)]
        domain = scope + [("cc_revoked", "=", False)]
        if before is not False:
            domain += _relative(_anchor(messages, scope, before), "<")
        self.env["cc.preference"].flush_model(["user_id", "channel_id", "favorite_message_ids"])
        rows, cursor = _page(messages, domain, "mail_message.id IN (" + _FAVORITES + ")", [self.env.uid, ch.id])
        media = rows._cc_page_media()
        items = []
        for msg in rows:
            item = _message_row(msg, media)
            item.update(favorite=True, body=item["body"][:180])
            items.append(item)
        return dict(items=items, next=cursor)

    @api.model
    def search_history(self, channel_id, query, before=False):
        self = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        ch = self._checked(channel_id)
        term = _term(query)
        messages = _history(self.env)
        scope = [("cc_channel_id", "=", ch.id)]
        domain = scope + [("cc_revoked", "=", False)]
        if before is not False:
            domain += _relative(_anchor(messages, scope, before), "<")
        # The indexed conversation and cursor restrict the text search. PostgreSQL
        # checks a literal (including % and _) without an extension or a copy of
        # the history. Only Mail's normal search may return records to the user.
        messages.flush_model(["body"])
        rows, cursor = _page(messages, domain,
            "strpos(regexp_replace(normalize(lower(replace(mail_message.body, '  ', ' ')), NFD), "
            "%s, '', 'g'), %s) > 0",
            ["<[^>]*>|[\u0300-\u036f]", escape(term, quote=False)],
        )
        favorites = self._favorite_ids(ch, rows)
        items = []
        for msg in rows:
            # Do not show matches found only inside HTML entities.
            parts = _highlight(msg._cc_text(), term, excerpt=True)
            if parts:
                items.append(dict(
                    id=msg.id, date=fields.Datetime.to_string(msg.date),
                    author=msg.author_id.name or msg.author_guest_id.name or "",
                    direction=msg.cc_direction, parts=parts, favorite=msg.id in favorites,
                ))
        return dict(items=items, next=cursor)

    @api.model
    def history_context(self, channel_id, message_id, query=False):
        self = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        ch = self._checked(channel_id)
        messages = _history(self.env)
        scope = [("cc_channel_id", "=", ch.id)]
        target = _anchor(messages, scope + [("cc_revoked", "=", False)], message_id)
        parts = None
        if query is not False:
            parts = _highlight(target._cc_text(), _term(query))
            if not parts:
                raise AccessError(_("A mensagem mudou. Pesquise novamente."))
        rows = _window(messages, scope, target)
        favorites = self._favorite_ids(ch, messages.browse([row["id"] for row in rows]))
        for row in rows:
            row["favorite"] = row["id"] in favorites
            if parts and row["id"] == target.id:
                row["parts"] = parts
                del row["body"]
        return rows
