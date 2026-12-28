# License AGPL-3.0-or-later
"""Individual receipt evidence, independent of the current group roster."""

import hashlib

from odoo import _, fields, models
from odoo.exceptions import ValidationError


class Receipt(models.Model):
    _name = "cc.waha.group.receipt"
    _description = "Individual WhatsApp group receipt"
    _rec_name = "ref"

    group_id = fields.Many2one("cc.waha.group", required=True, ondelete="cascade")
    ref = fields.Char(required=True)
    pn = fields.Char()
    lid = fields.Char()
    level = fields.Integer(required=True)
    _sql_constraints = [
        ("scope_pn", "unique(group_id,ref,pn)", "Repeated phone receipt."),
        ("scope_lid", "unique(group_id,ref,lid)", "Repeated LID receipt."),
        ("actor", "CHECK (pn IS NOT NULL OR lid IS NOT NULL)", "Missing participant."),
    ]

    def _record(self, group, ref, readers, level):
        # Only compare identities within this message. No roster, partner or guest creation.
        keys = {
            key.split(":")[0]: hashlib.sha256(f"{group.id}/{ref}/{key}".encode()).hexdigest()
            for key in readers
        }
        rows = self.search(
            [
                ("group_id", "=", group.id),
                ("ref", "=", ref),
                "|",
                ("pn", "=", keys.get("pn", "-")),
                ("lid", "=", keys.get("lid", "-")),
            ],
            order="id",
        )
        if not rows:
            self.create(dict(keys, group_id=group.id, ref=ref, level=level))
            return True
        for field in ("pn", "lid"):
            for value in filter(None, rows.mapped(field)):
                if keys.setdefault(field, value) != value:
                    raise ValidationError(_("Identidades de recibo incompatíveis."))
        # An authenticated pair may connect earlier single-namespace updates.
        highest = max(level, *rows.mapped("level"))
        if len(rows) == 1 and rows.level == highest and all(rows[k] == v for k, v in keys.items()):
            return False
        rows[1:].unlink()
        rows[:1].write(dict(keys, level=highest))
        return True

    def _summaries(self, group, messages):
        outgoing = {
            m.cc_external_id
            for m in messages
            if m.cc_direction == "out" and m.cc_external_id and not m.cc_revoked
        }
        if not outgoing or not group or not self.env.su:
            return {}
        self.flush_model()
        # Without proof that a lone PN and a lone LID are different people,
        # adding them overstates readership. Count the larger proven minimum.
        self.env.cr.execute(
            """
            SELECT ref, greatest(count(pn), count(lid)),
                   greatest(count(pn) FILTER (WHERE level >= 3), count(lid) FILTER (WHERE level >= 3)),
                   greatest(count(pn) FILTER (WHERE level = 4), count(lid) FILTER (WHERE level = 4))
            FROM cc_waha_group_receipt WHERE group_id = %s AND ref IN %s GROUP BY ref
        """,
            [group.id, tuple(outgoing)],
        )
        return {ref: dict(delivered=d, read=r, played=p) for ref, d, r, p in self.env.cr.fetchall()}


class Connection(models.Model):
    _inherit = "cc.waha.connection"

    def _group_receipt(self, group, values):
        ref = values["native_id"]
        # A receipt can precede the echo. Do not touch channel activity or
        # serialize a burst from different readers on the same channel row.
        changed = self.env["cc.waha.group.receipt"]._record(
            group, ref, values["readers"], values["level"]
        )
        if not changed:
            return False
        channel = (
            self.env["cc.alias"]
            .search([("box_id", "=", self.box_id.id), ("key", "=", values["remote"])], limit=1)
            .channel_id
        )
        if not channel or not channel.cc_is_group:
            return False
        msg = self.env["mail.message"].search(
            [
                ("cc_channel_id", "=", channel.id),
                ("cc_connection_id", "=", self.connection_id.id),
                ("cc_external_id", "=", ref),
                ("cc_direction", "=", "out"),
                ("cc_revoked", "=", False),
            ],
            limit=1,
        )
        if msg:
            self.box_id._notify_agents()
        return msg
