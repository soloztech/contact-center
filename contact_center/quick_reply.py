# License AGPL-3.0-or-later
"""Editable plain text, scoped to one inbox. No Mail broadcast or provider call."""

import re

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError


def _shortcut(value, *, partial=False):
    if not isinstance(value, str) or not re.fullmatch(r"[\w-]{0,40}", value.lower()):
        raise ValidationError(_("Use até 40 letras, números, hífens ou sublinhados, sem a barra."))
    if not value and not partial:
        raise ValidationError(_("Informe o atalho."))
    return value.lower()


class QuickReply(models.Model):
    _name = "cc.quick.reply"
    _description = "Resposta rápida"
    _order = "shortcut, id"
    _sql_constraints = [
        (
            "unique_shortcut",
            "unique(box_id, shortcut)",
            "Esse atalho já existe na caixa. Confira também as respostas arquivadas.",
        ),
    ]

    box_id = fields.Many2one(
        "cc.inbox",
        string="Caixa",
        required=True,
        ondelete="restrict",
        domain=lambda self: [
            ("company_id", "=", self.env.company.id),
            ("user_ids", "in", [self.env.uid]),
            ("active", "=", True),
        ],
    )
    shortcut = fields.Char(string="Atalho", required=True, copy=False)
    name = fields.Char(string="Título", required=True, size=80)
    body = fields.Text(string="Texto", required=True)
    active = fields.Boolean(string="Ativa", default=True)

    @api.constrains("name", "body")
    def _check_content(self):
        for reply in self:
            if not (reply.name or "").strip():
                raise ValidationError(_("Informe um título."))
            self.env["cc.inbox"]._validate_text(reply.body)

    @api.model_create_multi
    def create(self, vals_list):
        # Check before INSERT, including defaults from the action or RPC context.
        defaults = self.default_get(["box_id", "shortcut"])
        rows = [dict(defaults, **vals) for vals in vals_list]
        if not self.env.su:
            boxes = self.env["cc.inbox"].with_context(active_test=True)._authorized()
            if any(row.get("box_id") not in boxes.ids for row in rows):
                raise AccessError(_("Escolha uma caixa ativa da sua equipe e empresa atual."))
        for row in rows:
            row["shortcut"] = _shortcut(row.get("shortcut"))
        return super().create(rows)

    def write(self, vals):
        if "box_id" in vals and any(reply.box_id.id != vals["box_id"] for reply in self):
            raise ValidationError(_("Crie uma resposta separada para a outra caixa."))
        if "shortcut" in vals:
            vals = dict(vals, shortcut=_shortcut(vals["shortcut"]))
        return super().write(vals)


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _quick_reply_box(self, channel_id):
        if type(channel_id) is not int or not 0 < channel_id <= 2147483647:
            raise AccessError(_("Conversa indisponível."))
        ch = self._checked(channel_id)
        if not self.env.user.active or not ch._cc_active(self.env.user):
            raise AccessError(_("Entre na conversa para usar respostas rápidas."))
        return ch.cc_box_id

    @api.model
    def quick_replies(self, channel_id, query=""):
        box = self._quick_reply_box(channel_id)
        prefix = _shortcut(query, partial=True)
        domain = [("box_id", "=", box.id), ("active", "=", True)]
        if prefix:
            domain.append(("shortcut", "=like", prefix.replace("_", r"\_") + "%"))
        # Ascending shortcuts put the exact match ahead of longer completions.
        replies = self.env["cc.quick.reply"].search(domain, limit=8)
        return [
            dict(
                id=reply.id,
                shortcut=reply.shortcut,
                name=reply.name,
                preview=" ".join(reply.body.split())[:100],
            )
            for reply in replies
        ]

    @api.model
    def quick_reply_text(self, channel_id, reply_id):
        box = self._quick_reply_box(channel_id)
        if type(reply_id) is int and 0 < reply_id <= 2147483647:
            reply = self.env["cc.quick.reply"].search(
                [("id", "=", reply_id), ("box_id", "=", box.id), ("active", "=", True)],
                limit=1,
            )
            if reply:
                return reply.body
        raise UserError(_("Resposta indisponível. Abra as sugestões novamente."))
