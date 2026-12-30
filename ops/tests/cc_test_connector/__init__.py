# License AGPL-3.0-or-later
"""Test-only text adapter. No telephone, credentials or external transport."""
from uuid import uuid4

from odoo import api, fields, models
from odoo.exceptions import UserError


class Connection(models.Model):
    _inherit = "cc.connection"

    @api.model
    def _provider_models(self):
        return {**super()._provider_models(), "fixture": "cc.fixture"}


class Inbox(models.Model):
    _inherit = "cc.inbox"

    @api.model
    def get_panel(self, focus_id=False, filters=None, offset=0, draft_ids=None):
        data = super().get_panel(focus_id, filters, offset, draft_ids)
        boxes = [b["id"] for b in data["boxes"] if b["provider"] == "fixture" and b["mode"] == "live"]
        rows = {r["id"]: r for r in [*data["conversations"], data["focus"]] if r and r["box_id"] in boxes}
        if rows:
            for alias in self.env["cc.alias"].sudo().search([
                ("channel_id", "in", list(rows)), ("box_id", "in", boxes),
            ], order="id"):
                rows[alias.channel_id.id].setdefault("destination", alias.key)
        return data


class Fixture(models.Model):
    _name = "cc.fixture"
    _description = "In-process text fixture"
    _rec_name = "connection_id"

    generation = fields.Char(required=True, default=lambda self: uuid4().hex, copy=False)
    connection_id = fields.Many2one("cc.connection", required=True, ondelete="cascade")
    _sql_constraints = [("one", "unique(connection_id)", "Duplicate fixture.")]

    def _can_send(self):
        return self.connection_id.outbound

    def _cc_capabilities(self):
        return ["start", "text"]

    def _cc_start(self, box, phone):
        alias = self.env["cc.alias"].search([("box_id", "=", box.id), ("key", "=", phone)], limit=1)
        if not alias:
            raise UserError("Unknown fixture address.")
        return {"id": box._checked(alias.channel_id.id).id}

    def _cc_send(self, box, ch, value):
        if value.keys() - {"key", "text", "destination", "reply_to"} or value.get("reply_to"):
            raise UserError("Fixture only accepts plain text.")
        box._validate_text(value["text"])
        peer = self.env["cc.alias"].search([("channel_id", "=", ch.id), ("box_id", "=", box.id)],
                                           order="id", limit=1)
        if not peer or value.get("destination") != peer.key:
            raise UserError("Wrong destination.")
        # A local echo exercises the normal inbound path, including duplicate IDs.
        box.sudo()._receive(peer.key, ch.name, value["text"], value["key"],
                            direction="out", connection=self.connection_id)
