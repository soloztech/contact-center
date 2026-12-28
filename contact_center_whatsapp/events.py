# License AGPL-3.0-or-later
import base64
import json
import re
from datetime import datetime, timezone

from markupsafe import escape

from odoo import _, fields, models
from odoo.addons.contact_center.connection import advance
from odoo.addons.contact_center.inbox import BATCH_REFRESH
from odoo.addons.contact_center.media import MAX_RECEIVE, TYPES, prepare_download, prepare_file
from odoo.exceptions import ValidationError

from .groups import jid
from .wire import Invalid


class Receipt(models.TransientModel):
    """Small, short-lived index for receipts that beat the message or the POST response."""
    _name = "cc.whatsapp.receipt"
    _description = "Early WhatsApp receipt or deletion"
    _transient_max_hours = 24

    connection_id = fields.Many2one("cc.connection", required=True, ondelete="cascade")
    peer = fields.Char(required=True)
    ref = fields.Char(required=True)
    state = fields.Char(required=True)
    direction = fields.Char(required=True, default="out")
    _sql_constraints = [
        ("receipt", "unique(connection_id,ref,peer,direction)", "Repeated receipt."),
    ]


def _attach(msg, media, *, raw=None):
    if (msg.cc_revoked or msg.cc_expired or msg.cc_media_expired
            or msg.cc_media_state not in (False, "unavailable")):
        return
    encoded = media.get("base64")
    if raw is None and not encoded:
        msg.cc_media_state = "unavailable"
        return
    if (raw is None and (not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_RECEIVE + 2) // 3))
            or raw is not None and len(raw) > MAX_RECEIVE):
        msg.cc_media_state = "too_large"
        return
    try:
        if raw is None:
            raw = base64.b64decode(encoded, validate=True)
        name, mime = media["name"], media["mime"]
        if media["kind"] == "file" and mime not in TYPES:
            content = prepare_download(raw, name, mime)
        else:
            content = prepare_file(raw, name, expected=mime, voice=media["kind"] == "voice")
    except (TypeError, ValueError, ValidationError):
        msg.cc_media_state = "unsupported"
        return
    msg._cc_attach(content)


class Adapter(models.AbstractModel):
    _inherit = "cc.whatsapp.adapter"

    def _receive_media(self, msg, media):
        _attach(msg, media)

    def _prefix(self):
        return "whatsapp:pn:" + self.owner + ":"

    def _addresses(self, ch):
        prefix = self._prefix()
        keys = self.env["cc.alias"].sudo().search([("channel_id", "=", ch.id),
            ("box_id", "=", self.box_id.id)], order="id").mapped("key")
        return sorted((key for key in keys if key.startswith(prefix)),
                      key=lambda key: not key.startswith(prefix + "pn:"))

    def _blocked(self, keys):
        blocked = self.env["cc.address.review"]._blocked_keys(self.box_id)
        return any((self.box_id.id, key) in blocked for key in keys)

    def _ingest(self, raw, headers):
        self.ensure_one()
        if not self.env.su or not self.enabled or not self.box_id.active:
            raise PermissionError()
        try:
            self._protocol.authenticate(raw, headers, self._setting("SECRET"))
        except Invalid:
            raise PermissionError() from None
        items = self._protocol.decode(json.loads(raw), self.session, self.owner, instance_id=self.instance_id)
        receipts = {}
        for item in items:
            if item["action"] == "ack":
                key = (item["peer"], tuple(item.get("aliases", ())))
                states = receipts.setdefault(key, {})
                states[item["ref"]] = advance(states.get(item["ref"]), item["state"])
            else:
                self._event(item)
        for (peer, aliases), states in receipts.items():
            self._receipts([peer, *aliases], states)

    def _receipts(self, peers, states):
        keys = [self._prefix() + k for k in peers]
        ch = self.env["cc.alias"].search([("box_id", "=", self.box_id.id), ("key", "in", keys)]).channel_id
        if len(ch) > 1 or self._blocked(keys):
            return
        if ch:
            rows = self.env["mail.message"].search([
                ("cc_connection_id", "=", self.connection_id.id), ("cc_channel_id", "=", ch.id),
                ("cc_direction", "=", "out"), ("cc_external_id", "in", list(states)),
            ])
            changed = False
            for msg in rows.with_context(cc_refresh=BATCH_REFRESH):
                old = msg.cc_state
                msg._cc_progress(states.pop(msg.cc_external_id))
                changed |= old != msg.cc_state
            if changed:
                self.box_id._notify_agents()
        if states:
            if ch:
                ch._cc_lock(change=True)
            self._remember(keys[0], "out", states)

    def _remember(self, peer, direction, states):
        Early = self.env["cc.whatsapp.receipt"]
        for row in Early.search([("connection_id", "=", self.connection_id.id), ("direction", "=", direction),
                                 ("peer", "=", peer), ("ref", "in", list(states))]):
            state = states.pop(row.ref)
            if row.state != "revoked":
                row.state = state if state == "revoked" else advance(row.state, state)
        if states:
            Early.create([dict(connection_id=self.connection_id.id, peer=peer, direction=direction, ref=k, state=s)
                          for k, s in states.items()])

    def _revoke(self, msg):
        if msg.cc_media_kind:
            msg._cc_revoke_file()
        msg.write(dict(body=_("Mensagem apagada"), cc_revoked=True, cc_quote_id=False,
                       cc_quote_ref=False, cc_edited_at=False, cc_origin=False))
        msg._cc_reassess()

    def _early(self, msg, keys):
        rows = self.env["cc.whatsapp.receipt"].search([
            ("connection_id", "=", self.connection_id.id), ("direction", "=", msg.cc_direction),
            ("ref", "=", msg.cc_external_id), ("peer", "in", list(keys)),
        ])
        if "revoked" in rows.mapped("state"):
            self._revoke(msg)
        else:
            for row in rows:
                msg._cc_progress(row.state)
        if rows:
            rows.unlink()

    def _event(self, item):
        if not self.env.su or not self.enabled or not self.box_id.active:
            raise PermissionError()
        peers = [item["peer"], *item.get("aliases", [])]
        grouped = peers[0].startswith("group:")
        if not grouped and any(not re.fullmatch(r"(pn|lid):[1-9][0-9]{4,19}", k) or k == "pn:" + self.owner
                               for k in peers):
            raise Invalid()
        action, direction, ref = item["action"], item["direction"], item["ref"]
        if grouped and (len(peers) != 1 or action != "message" or not item.get("timestamp")):
            return
        if action == "ack":
            return self._receipts(peers, {ref: item["state"]})
        keys = [self._prefix() + k for k in peers]
        box, link = self.box_id, self.connection_id
        Msg = self.env["mail.message"]
        stamp = item.get("timestamp")
        if stamp:
            stamp = datetime.fromtimestamp(stamp, timezone.utc).replace(tzinfo=None)
        if action != "message":
            ch = self.env["cc.alias"].search([("box_id", "=", box.id), ("key", "in", keys)]).channel_id
            if len(ch) > 1 or self._blocked(keys):
                return
            if ch:
                ch._cc_lock(change=True)
            msg = ch and Msg.search([("cc_channel_id", "=", ch.id), ("cc_connection_id", "=", link.id),
                              ("cc_external_id", "=", ref), ("cc_direction", "=", direction)], limit=1)
            if not msg and action == "revoke":
                return self._remember(keys[0], direction, {ref: "revoked"})
            if not msg or msg.cc_revoked or msg.cc_expired:
                return
            if action == "revoke":
                self._revoke(msg)
            elif action == "edit" and stamp and (not msg.cc_edited_at or stamp > msg.cc_edited_at):
                msg.write(dict(body=escape(item["text"]), cc_edited_at=stamp))
            else:
                return
            box._notify_agents()
            return msg

        media = item.get("media")
        name = (item.get("name") or "")[:128] if direction == "in" else ""
        participant = False
        if grouped:
            address = jid(peers[0])
            policy = box._admit_group(keys[0], _("Grupo %s") % address[:-5], stamp)
            if not policy:
                return
            if direction == "in":
                participant = self._speaker(policy, item["author"], name)
            name = policy.name
        msg = box._receive(keys[0], name or peers[0].split(":")[1], item["text"], ref,
                           aliases=keys[1:], direction=direction, occurred_at=stamp, connection=link,
                           group=grouped, participant=participant,
                           generation=self.generation, media_kind=media and media["kind"] or False,
                           external_source="unknown" if direction == "out" else False)
        if msg.cc_connection_id != link or msg.cc_expired or msg.cc_revoked:
            return
        if direction == "out":
            msg._cc_progress("accepted")
        if not grouped:
            self._early(msg, keys)
        if msg.cc_revoked:
            return msg
        if media and msg.cc_media_kind and not msg.cc_sender_id:
            # A commercial PDF can return in an echo before the API returns its ID.
            # Do not create an unprotected copy, even if the POST times out.
            if direction == "out" and not self._reserve_id and media["kind"] in ("file", "pdf") and Msg.search_count([
                ("cc_channel_id", "=", msg.cc_channel_id.id), ("cc_connection_id", "=", link.id),
                ("cc_snapshot_id", "!=", False), ("cc_state", "=", "uncertain"),
                ("cc_external_id", "=", False),
            ]):
                msg.cc_media_state = "unavailable"
            else:
                self._receive_media(msg, media)
        quote = item.get("quote")
        if quote and not grouped and not msg.cc_quote_id and not msg.cc_sender_id:
            parents = Msg.search([("cc_channel_id", "=", msg.cc_channel_id.id),
                                  ("cc_connection_id", "=", link.id), ("cc_external_id", "=", quote)], limit=2)
            msg.write(dict(cc_quote_ref=quote, cc_quote_id=parents.id if len(parents) == 1 and parents != msg else False))
        return msg
