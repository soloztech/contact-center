# License AGPL-3.0-or-later
"""Apply signed GOWS updates in the webhook transaction, not in a second inbox."""

from markupsafe import escape
from odoo import _, fields, models
from odoo.exceptions import ValidationError

from .gows import peer_prefix

PROGRESS = ("unknown", "accepted", "sent", "delivered", "read", "played")


def advance(old, new):
    if not new or old == new:
        return old
    if old == "failed" and new in ("unknown", "accepted"):
        return old
    if new == "failed":
        return old if old in ("delivered", "read", "played") else new
    if old not in PROGRESS or PROGRESS.index(new) > PROGRESS.index(old):
        return new
    return old


class EarlyUpdate(models.Model):
    """Only for updates received before the original. No raw JSON or second history."""

    _name = "cc.waha.delta"
    _description = "Unmatched WAHA update"
    _rec_name = "ref"

    connection_id = fields.Many2one("cc.waha.connection", required=True, ondelete="cascade")
    peer = fields.Char(required=True)
    alternate = fields.Char()
    direction = fields.Char(required=True)
    ref = fields.Char(required=True)
    state = fields.Char()
    revoked = fields.Boolean()
    edited_at = fields.Datetime()
    replacement = fields.Text()
    _sql_constraints = [
        ("delta_key", "unique(connection_id,ref,direction,peer)", "Duplicate update.")
    ]


class Event(models.Model):
    _inherit = "cc.waha.connection"

    def _addresses(self, ch):
        prefix = peer_prefix(self.owner)
        return [
            a.key
            for a in self.env["cc.alias"].search([("channel_id", "=", ch.id)])
            if a.key.startswith(prefix)
        ]

    def _apply_event(self, values):
        action = values.pop("action")
        state = values.pop("state", False)
        quote = values.pop("quote", False)
        ref = values["native_id"]
        direction = values["direction"]
        keys = {values["remote"], *values.get("aliases", [])}
        ch = (
            self.env["cc.alias"]
            .search([("box_id", "=", self.box_id.id), ("key", "in", list(keys))])
            .channel_id
        )
        if len(ch) > 1:
            raise ValidationError(_("Conflicting peers."))
        if ch:
            ch._cc_lock(change=action != "message.any")
            existing = self._addresses(ch)
            if any(
                k not in existing
                and k.rpartition(":")[0] in {x.rpartition(":")[0] for x in existing}
                for k in keys
            ):
                raise ValidationError(_("Conflicting peer addresses."))
            keys.update(existing)
        else:
            # No channel to lock on first sighting. Serialize only new peers
            # against early updates, not every message of this connection.
            self.env.cr.execute(
                "UPDATE cc_waha_connection SET enabled=enabled WHERE id=%s", [self.id]
            )
        Msg = self.env["mail.message"]
        Delta = self.env["cc.waha.delta"]
        pending = Delta.search(
            [
                ("connection_id", "=", self.id),
                ("ref", "=", ref),
                ("direction", "=", direction),
                "|",
                ("peer", "in", list(keys)),
                ("alternate", "in", list(keys)),
            ]
        )
        if pending:
            keys.update(pending.mapped("peer"))
            keys.update(a for a in pending.mapped("alternate") if a)
            if len({key.rpartition(":")[0] for key in keys}) != len(keys):
                raise ValidationError(_("Conflicting update addresses."))
            values["aliases"] = sorted(keys - {values["remote"]})
        revoked = action == "message.revoked" or any(pending.mapped("revoked"))
        edited = values["occurred_at"] if action == "message.edited" else False
        replacement = values.get("text") if edited else False
        for d in pending:
            state = advance(d.state, state)
            if d.edited_at and (not edited or d.edited_at >= edited):
                edited, replacement = d.edited_at, d.replacement
        if action == "message.any" and not revoked:
            if edited:
                values["text"] = replacement
            msg = self.box_id._receive(**values)
        else:
            msg = ch and Msg.search(
                [
                    ("cc_channel_id", "=", ch.id),
                    ("cc_direction", "=", direction),
                    ("cc_external_id", "=", ref),
                ],
                limit=1,
            )
        if not msg:
            # A tombstone before the original must not create a guest or reopen a channel.
            delta = dict(
                state=state,
                revoked=revoked,
                edited_at=False if revoked else edited,
                replacement=False if revoked else replacement,
            )
            if pending:
                for row in pending:
                    row.write(dict(delta, alternate=next(iter(keys - {row.peer}), False)))
            else:
                Delta.create(
                    dict(
                        delta,
                        connection_id=self.id,
                        peer=values["remote"],
                        alternate=next(iter(keys - {values["remote"]}), False),
                        direction=direction,
                        ref=ref,
                    )
                )
            return False
        if pending:
            pending.unlink()
        if msg.cc_revoked:
            return msg
        change = {}
        if revoked:
            change.update(
                cc_revoked=True, body=_("Mensagem apagada"), cc_quote_id=False, cc_edited_at=False
            )
        elif edited and (not msg.cc_edited_at or edited > msg.cc_edited_at):
            change.update(cc_edited_at=edited, body=escape(replacement))
        if quote and not revoked and not msg.cc_quote_id:
            matches = Msg.search(
                [
                    ("cc_channel_id", "=", msg.cc_channel_id.id),
                    ("cc_external_id", "=", quote),
                    ("id", "!=", msg.id),
                    ("cc_revoked", "=", False),
                ],
                limit=2,
            )
            if len(matches) == 1:
                change["cc_quote_id"] = matches.id
        if change:
            msg.write(change)
            self.box_id._notify_agents()
        if state and not revoked:
            msg._cc_progress(state)
        return msg


class Receipt(models.Model):
    _inherit = "mail.message"

    def _cc_progress(self, state):
        self.ensure_one()
        if not self.env.su or self.cc_revoked or self.cc_direction != "out":
            return
        new = advance(self.cc_state, state)
        if new == self.cc_state:
            return
        self.cc_state = new
        ch = self.cc_channel_id
        if (
            self.cc_sender_id
            and new in ("accepted", "sent", "delivered", "read", "played")
            and self.cc_episode_id
            and ch.cc_episode_id == self.cc_episode_id
        ):
            later = self.search(
                [
                    ("cc_channel_id", "=", ch.id),
                    ("id", ">", self.id),
                    ("cc_direction", "!=", "note"),
                ],
                limit=1,
            )
            if not later:
                ch.cc_due = False
            if not self.search(
                [
                    ("cc_episode_id", "=", self.cc_episode_id.id),
                    ("id", ">", self.id),
                    ("cc_sender_id", "!=", False),
                    ("cc_state", "in", list(PROGRESS[1:])),
                ],
                limit=1,
            ):
                ch.cc_episode_id.last_agent_id = self.cc_sender_id
        ch.cc_box_id._notify_agents()
