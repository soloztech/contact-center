# License AGPL-3.0-or-later
"""Apply signed GOWS updates in the webhook transaction, not in a second inbox."""

import logging
import re

from markupsafe import escape
from odoo import _, fields, models

from .gows import peer_prefix

_logger = logging.getLogger(__name__)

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
    peer = fields.Char(required=True, index=True)
    alternate = fields.Char(index="btree_not_null")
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
            for a in self.env["cc.alias"].search([("channel_id", "=", ch.id)], order="id")
            if a.key.startswith(prefix)
        ]

    def _disputed(self, addresses):
        held = self.env["cc.address.review"]._blocked_keys(self.box_id)
        return any((self.box_id.id, key) in held for key in addresses)

    def _updates(self, keys, ref=None, direction=None, paired=False):
        domain = [
            ("connection_id", "=", self.id),
            "|",
            ("peer", "in", sorted(keys)),
            ("alternate", "in", sorted(keys)),
        ]
        if ref:
            domain += [("ref", "=", ref), ("direction", "=", direction)]
        if paired:
            domain.append(("alternate", "!=", False))
        return self.env["cc.waha.delta"].search(domain, order="id")

    def _unbound(self, keys):
        # No channel to lock yet. An earlier technical event may already
        # prove a pair without ever having created a guest or a channel.
        self.env.cr.execute("UPDATE cc_waha_connection SET enabled=enabled WHERE id=%s", [self.id])
        paired = self._updates(keys, paired=True)
        return set(paired.mapped("peer")) | set(paired.mapped("alternate"))

    def _possible_echo(self, ref, keys):
        # Neither the native ID alone nor the text proves the recipient.
        # Hold only a receipt when an address from a different namespace
        # could belong to an intent. An unrelated PN is a different fact.
        candidates = self.env["mail.message"].search(
            [
                ("cc_waha_id", "=", self.id),
                ("cc_channel_id.cc_is_group", "=", False),
                ("cc_direction", "=", "out"),
                ("cc_external_id", "=", ref),
                ("cc_sender_id", "!=", False),
            ]
        )
        for candidate in candidates:
            known = self._addresses(candidate.cc_channel_id)
            if not {k.rpartition(":")[0] for k in known}.intersection(
                k.rpartition(":")[0] for k in keys
            ):
                return True
        return False

    def _apply_event(self, values, *, origin="live"):
        action = values.pop("action")
        state = values.pop("state", False)
        quote = values.pop("quote", False)
        ref, direction = values["native_id"], values["direction"]
        group_jid = values.pop("group_jid", None)
        speakers = values.pop("speakers", [])
        media = values.pop("media", None)
        group = self._group(group_jid) if group_jid else None
        if group_jid:
            if not group or group.mode == "off" or values["occurred_at"] < group.since:
                return False
            # Serialize admission with revocation, before binding any author.
            self.env.cr.execute("SELECT id FROM cc_waha_group WHERE id=%s FOR SHARE", [group.id])
            values["group"] = True
        ch, keys, learned = self.box_id._resolve(
            {values["remote"], *values.get("aliases", [])}, self._unbound
        )
        channel_keys = keys
        guest = False
        if group and speakers:
            # Updates are scoped to the speaker, not merely to the group JID.
            keys = {values["remote"] + "/" + actor for actor in speakers}
            person, learned = group._speaker(keys)
            guest = person.guest_id
        if learned:
            updates = self._updates(keys)
            pending = updates.filtered(lambda d: d.ref == ref and d.direction == direction)
        else:
            pending = self._updates(keys, ref, direction)
        revoked = action == "message.revoked" or any(pending.mapped("revoked"))
        edited = values["occurred_at"] if action == "message.edited" else False
        replacement = values.get("text") if edited else False
        for d in pending:
            state = advance(d.state, state)
            if d.edited_at and (not edited or d.edited_at >= edited):
                edited, replacement = d.edited_at, d.replacement
        is_message = action == "message.any" and not revoked
        if group:
            if speakers and is_message:
                for delta in pending:
                    keys.add(delta.peer)
                    if delta.alternate:
                        keys.add(delta.alternate)
                if not guest or pending:
                    person, added = group._speaker(keys, values["name"])
                    guest = person.guest_id
                    if added:
                        learned = True
                        updates = self._updates(keys)
                values["participant"] = guest
            values["name"] = group.name
        msg = False
        if is_message and not (
            not group and direction == "out" and len(keys) == 1 and self._possible_echo(ref, keys)
        ):
            if edited:
                values["text"] = replacement
            if (
                values.get("external_source") == "external_device"
                and self.technical_author_id
                and self.technical_author_since
                and values["occurred_at"] >= self.technical_author_since
            ):
                values["technical_author"] = self.technical_author_id
            previous = ch.cc_latest_id if ch else False
            msg = self.box_id._receive(
                **values,
                resolved=(ch, channel_keys, learned),
                origin=origin,
                media_kind=media["kind"] if media else False,
            )
            if (
                ch
                and not group
                and origin == "live"
                and direction == "in"
                and msg != previous
                and msg == ch.cc_latest_id
            ):
                self._learn_name(ch, values["name"])
            ch = msg.cc_channel_id
        elif ch and (not speakers or guest):
            msg = self.env["mail.message"].search(
                [
                    ("cc_channel_id", "=", ch.id),
                    ("cc_direction", "=", direction),
                    ("cc_external_id", "=", ref),
                    *([("author_guest_id", "=", guest.id)] if guest else []),
                ],
                limit=1,
            )
        if msg:
            self._update_message(msg, revoked, edited, replacement, state)
            if media and msg.cc_media_kind and not msg.cc_media_state and not msg.cc_revoked:
                self._schedule_media(msg, media)
            pending.unlink()
        else:
            # A tombstone before its original must not open a conversation.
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
                self.env["cc.waha.delta"].create(
                    dict(
                        delta,
                        connection_id=self.id,
                        peer=sorted(keys)[0],
                        alternate=next(iter(keys - {sorted(keys)[0]}), False),
                        direction=direction,
                        ref=ref,
                    )
                )
        if ch and learned and (not speakers or guest):
            self._reconcile(ch, updates - pending, guest)
        if ch and (learned or (msg and action in ("message.any", "message.revoked"))):
            self._quotes(ch, msg, quote, keys, learned)
        return msg

    def _learn_name(self, ch, name):
        # Only replace a generated label belonging to this channel. Never rename
        # a partner, change the delivery address, or infer a commercial link.
        if not name or re.fullmatch(r"WhatsApp [0-9]{4}", name):
            return
        if not re.fullmatch(r"WhatsApp [0-9]{4}|\+[1-9][0-9]{7,14}", ch.name or ""):
            return
        if not ch.cc_guest_id or ch.cc_guest_id.name != ch.name:
            return
        placeholders = set()
        for key in self._addresses(ch):
            kind, number = key.split(":")[-2:]
            placeholders.add("WhatsApp " + number[-4:])
            if kind == "pn":
                placeholders.add("+" + number)
        if ch.name in placeholders:
            ch.name = name
            ch.cc_guest_id.name = name

    def _quotes(self, ch, msg, quote, keys, learned):
        # Indexed lookup by target ID. Only new proof can resolve a previously
        # unknown author for a different ID. Never use the quoted body.
        Msg = self.env["mail.message"]
        scope = [("cc_channel_id", "=", ch.id)]
        domain = [("cc_quote_ref", "=", msg.cc_external_id if msg else "!")]
        if learned:
            domain = [
                "|",
                "&",
                ("cc_quote_id", "=", False),
                ("cc_quote_author", "in", list(keys)),
            ] + domain
        refs = Msg.search(scope + domain)
        if msg and quote and not msg.cc_revoked and not msg.cc_sender_id:
            ref, author = quote
            if not msg.cc_quote_ref or (
                msg.cc_quote_ref == ref and author and not msg.cc_quote_author
            ):
                msg.write({"cc_quote_ref": ref, "cc_quote_author": author})
                refs |= msg
        if not refs:
            return
        targets = Msg.search(scope + [("cc_external_id", "in", refs.mapped("cc_quote_ref"))])
        by_id = {}
        for target in targets:
            by_id.setdefault(target.cc_external_id, []).append(target)
        changed = False
        speakers = {}
        if ch.cc_is_group:
            group = self._group_for_channel(ch)
            people = self.env["cc.waha.speaker"].search(
                [("group_id", "=", group.id), ("guest_id", "in", targets.author_guest_id.ids)]
            )
            speakers = {key: p.guest_id.id for p in people for key in (p.pn, p.lid) if key}
        for row in refs:
            author = row.cc_quote_author
            direction = "in" if author in keys else author
            if ch.cc_is_group:
                direction = "out" if author == "out" else "in"
            matches = [
                t
                for t in by_id.get(row.cc_quote_ref, ())
                if t != row
                and (not direction or t.cc_direction == direction)
                and (
                    not ch.cc_is_group
                    or direction == "out"
                    or t.author_guest_id.id == speakers.get(author)
                )
            ]
            # Count revoked candidates too: never substitute the opposite author.
            target = matches[0].id if len(matches) == 1 and not matches[0].cc_revoked else False
            if target != row.cc_quote_id.id:
                row.cc_quote_id = target
                changed = True
        if changed:
            self.box_id._notify_agents()

    def _reconcile(self, ch, updates, guest=False):
        if not updates:
            return
        targets = self.env["mail.message"].search(
            [
                ("cc_channel_id", "=", ch.id),
                ("cc_external_id", "in", updates.mapped("ref")),
                *([("author_guest_id", "=", guest.id)] if guest else []),
            ]
        )
        lookup = {(m.cc_external_id, m.cc_direction): m for m in targets}
        applied = self.env["cc.waha.delta"]
        for row in updates:
            target = lookup.get((row.ref, row.direction))
            if target:
                self._update_message(target, row.revoked, row.edited_at, row.replacement, row.state)
                applied |= row
        applied.unlink()

    def _update_message(self, msg, revoked, edited, replacement, state):
        if msg.cc_revoked:
            return
        change = {}
        if revoked:
            if msg.cc_media_kind:
                msg._cc_revoke_file()
            change.update(
                cc_revoked=True,
                body=_("Mensagem apagada"),
                cc_quote_id=False,
                cc_quote_ref=False,
                cc_quote_author=False,
                cc_edited_at=False,
            )
        elif edited and (not msg.cc_edited_at or edited > msg.cc_edited_at):
            change.update(cc_edited_at=edited, body=escape(replacement))
        elif edited and edited == msg.cc_edited_at and replacement != msg._plain():
            # An action ID identifies an edit, not an ordering within the second.
            _logger.info("Ambiguous edit order; retained local message %s", msg.id)
        if change:
            msg.write(change)
            if revoked:
                # A local reply not yet reserved can no longer quote this message.
                # Never cancel an attempt that may already have reached the provider.
                self.env["mail.message"].search(
                    [
                        ("cc_channel_id", "=", msg.cc_channel_id.id),
                        ("cc_quote_id", "=", msg.id),
                        ("cc_sender_id", "!=", False),
                        ("cc_state", "=", "pending"),
                        ("cc_external_id", "=", False),
                    ]
                ).write({"cc_state": "failed"})
                msg._cc_reassess()
            self.box_id._notify_agents()
        if state and not revoked:
            msg._cc_progress(state)


class Receipt(models.Model):
    _inherit = "mail.message"

    cc_quote_author = fields.Char(copy=False, groups="base.group_system")

    def _cc_progress(self, state):
        self.ensure_one()
        if not self.env.su or self.cc_revoked or self.cc_direction != "out":
            return
        new = advance(self.cc_state, state)
        if new == self.cc_state:
            return
        changed = (self.cc_state in PROGRESS[1:]) != (new in PROGRESS[1:])
        self.cc_state = new
        if changed:
            self._cc_reassess()
        self.cc_channel_id.cc_box_id._notify_agents()

    def _cc_reassess(self):
        ch = self.cc_channel_id
        if not self.cc_episode_id:
            return
        if self.cc_episode_id == ch.cc_episode_id:
            ch._cc_refresh_due()
        if self.cc_sender_id:
            last = self.search(
                [
                    ("cc_channel_id", "=", ch.id),
                    ("cc_episode_id", "=", self.cc_episode_id.id),
                    ("cc_sender_id", "!=", False),
                    ("cc_revoked", "=", False),
                    ("cc_state", "in", PROGRESS[1:]),
                ],
                order="date desc,id desc",
                limit=1,
            )
            self.cc_episode_id.last_agent_id = last.cc_sender_id


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _retention_exceptions(self):
        lines = super()._retention_exceptions()
        if self.env.user.has_group("base.group_system") and self.env.user.has_group(
            "contact_center_waha.group_waha"
        ):
            count = self.env["cc.waha.delta"].search_count(
                [("connection_id.box_id", "=", self.id), ("replacement", "!=", False)]
            )
            if count:
                lines.append(_("Edições WAHA sem mensagem original, fora da simulação: %s") % count)
        return lines
