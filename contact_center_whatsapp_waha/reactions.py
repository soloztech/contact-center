# License AGPL-3.0-or-later
"""One current reaction (including removal) per target and WhatsApp author."""

from odoo import _, api, fields, models


def _target(msg):
    if msg.cc_channel_id.cc_is_group and msg.cc_direction == "in":
        return msg.author_guest_id.id
    return msg.cc_direction


class Reaction(models.Model):
    # Native mail.message.reaction requires a local partner/guest and an
    # existing target; neither is guaranteed for an early WhatsApp update.
    _name = "cc.waha.reaction"
    _description = "WhatsApp reaction state"
    _rec_name = "ref"

    connection_id = fields.Many2one("cc.waha.connection", required=True, ondelete="cascade")
    peer = fields.Char(required=True, index=True)
    alternate = fields.Char(index="btree_not_null")
    ref = fields.Char(required=True, index=True)
    target = fields.Char(required=True)  # in/out or group-scoped speaker address
    actor = fields.Char(required=True)  # in/out or stable group speaker ID
    speaker_id = fields.Many2one("cc.waha.speaker", ondelete="cascade")
    operation = fields.Char(required=True)
    stamp_ms = fields.Float(required=True)
    emoji = fields.Char()
    _sql_constraints = [
        ("scope", "unique(connection_id,peer,ref,target,actor)", "Repeated reaction.")
    ]

    def _expire_targets(self, messages):
        """Match the channel, direction and group author, never just a native ID."""
        channels = messages.cc_channel_id
        rows = self.search([
            ("connection_id.box_id", "in", channels.cc_box_id.ids),
            ("ref", "in", list(filter(None, messages.mapped("cc_external_id")))),
        ])
        if not rows:
            return
        targets = {(m.cc_connection_id.id, m.cc_channel_id.id, m.cc_external_id, _target(m)) for m in messages}
        aliases = self.env["cc.alias"].search([("channel_id", "in", channels.ids)])
        peers = {(a.box_id.id, a.key): a.channel_id.id for a in aliases}
        people = self.env["cc.waha.speaker"].search([
            ("guest_id", "in", messages.author_guest_id.ids),
        ])
        authors = {(p.group_id.connection_id.id, k): p.guest_id.id
                   for p in people for k in (p.pn, p.lid) if k}

        def expired(row):
            conn = row.connection_id
            author = authors.get((conn.id, row.target), row.target)
            return any((conn.connection_id.id, peers.get((conn.box_id.id, key)), row.ref, author) in targets
                       for key in (row.peer, row.alternate))

        rows.filtered(expired).unlink()

    def _rank(self):
        # Never resurrect a removal on an ambiguous same-time replay.
        return self.stamp_ms, not self.emoji, -self.id


class Connection(models.Model):
    _inherit = "cc.waha.connection"

    def _reactions(self, peers, domain):
        return self.env["cc.waha.reaction"].search(
            [
                ("connection_id", "=", self.id),
                "|",
                ("peer", "in", list(peers)),
                ("alternate", "in", list(peers)),
                *domain,
            ]
        )

    def _reaction_target(self, values, group, ch, target):
        # Never create an episode, change read state or mark a question answered.
        domain = [
            ("cc_channel_id", "=", ch.id),
            ("cc_connection_id", "=", self.connection_id.id),
            ("cc_direction", "=", values["direction"]),
            ("cc_external_id", "=", values["native_id"]),
        ]
        if group and values["target"]:
            author, _added = group._speaker({target})
            if not author:
                return False
            domain.append(("author_guest_id", "=", author.guest_id.id))
        return self.env["mail.message"].search(domain, limit=1)

    def _receive_reaction(self, values, group, ch, peers, learned, speakers):
        actor = "out" if values["reactor_out"] else "in"
        person = self.env["cc.waha.speaker"]
        target = values["direction"]
        if group:
            prefix = values["remote"] + "/"
            if speakers:
                addresses = {prefix + key for key in speakers}
                name = values["reactor_name"] or _("Participante %s") % speakers[0][-4:]
                person, added = group._speaker(addresses, name)
                actor = str(person.id)
                if ch and added:
                    self._reconcile(ch, self._updates(addresses), person.guest_id)
                    self._quotes(ch, False, False, addresses, True)
            if values["target"]:
                target = prefix + values["target"]
        elif ch and learned:
            self._reconcile(ch, self._updates(peers))
            self._quotes(ch, False, False, peers, True)
        rows = self._reactions(
            peers,
            [("ref", "=", values["native_id"]), ("target", "=", target), ("actor", "=", actor)],
        )
        current = max(rows, key=lambda r: r._rank(), default=False)
        stamp, emoji = values["stamp_ms"], values["emoji"]
        if current and (
            current.operation == values["operation"]
            or current.stamp_ms > stamp
            or (current.stamp_ms == stamp and (emoji or not current.emoji))
        ):
            return False
        msg = self._reaction_target(values, group, ch, target) if ch else False
        if msg and msg.cc_revoked:
            return False
        state = dict(operation=values["operation"], stamp_ms=stamp, emoji=emoji or False)
        if current:
            (rows - current).unlink()
            current.write(dict(state, alternate=next(iter(peers - {current.peer}), False)))
        else:
            peer = sorted(peers)[0]
            self.env["cc.waha.reaction"].create(
                dict(
                    state,
                    connection_id=self.id,
                    peer=peer,
                    alternate=next(iter(peers - {peer}), False),
                    actor=actor,
                    speaker_id=person.id,
                    target=target,
                    ref=values["native_id"],
                )
            )
        if msg:
            if values["reactor_out"]:
                self.env["cc.waha.action"]._confirm(msg, "react", emoji, values["occurred_at"])
            self.box_id._notify_agents()
        return msg

    def _reaction_summary(self, ch, messages, peers):
        # Resolve against authorized page IDs only, including late originals
        # and aliases. The only author sent to the browser is a display name.
        selected = messages.filtered(lambda m: m.cc_external_id and not m.cc_revoked)
        refs = selected.mapped("cc_external_id")
        if not refs:
            return {}
        speakers = {}
        if ch.cc_is_group:
            people = self.env["cc.waha.speaker"].search(
                [
                    ("group_id", "=", self._group_for_channel(ch, history=True).id),
                    ("guest_id", "in", selected.author_guest_id.ids),
                ]
            )
            speakers = {k: p.guest_id.id for p in people for k in (p.pn, p.lid) if k}
        targets = {(m.cc_external_id, _target(m)): m.id for m in selected}
        latest = {}
        for r in self._reactions(peers, [("ref", "in", refs)]):
            mid = targets.get((r.ref, speakers.get(r.target, r.target)))
            if mid and ((mid, r.actor) not in latest or r._rank() > latest[mid, r.actor]._rank()):
                latest[mid, r.actor] = r
        counts = {}
        for (mid, actor), row in latest.items():
            if not row.emoji:
                continue
            item = counts.setdefault(mid, {}).setdefault(
                row.emoji, dict(emoji=row.emoji, authors=[], mine=False)
            )
            if actor == "out":
                item["mine"] = True
                item["authors"].append(_("Esta conta"))
            else:
                item["authors"].append(row.speaker_id.guest_id.name or ch.cc_guest_id.name)
        return {mid: list(items.values()) for mid, items in counts.items()}


class Inbox(models.Model):
    _inherit = "cc.inbox"

    @api.model
    def get_messages(self, channel_id, before=False, limit=50):
        rows = super().get_messages(channel_id, before, limit)
        if not rows:
            return rows
        messages = self.env["mail.message"].sudo().browse([r["id"] for r in rows])
        ch = messages.cc_channel_id
        conn = ch.cc_box_id._connections()
        if conn:
            owned = messages.filtered(lambda m: m.cc_connection_id == conn.connection_id)
            if not owned:
                return rows
            page = rows
            if len(owned) != len(messages):
                ids = set(owned.ids)
                page = [row for row in rows if row["id"] in ids]
            messages = owned
            peers = conn._addresses(ch)
            reactions = conn._reaction_summary(ch, messages, peers)
            live = conn._can_send()
            for row, msg in zip(page, messages):
                if live:
                    row.update(msg._waha_controls(conn))
                row["reactions"] = reactions.get(row["id"], [])
            self._action_controls(page, messages, conn, peers)
            if ch.cc_is_group:
                totals = (
                    self.env["cc.waha.group.receipt"]
                    .sudo()
                    ._summaries(conn._group_for_channel(ch, history=True), messages)
                )
                for row, msg in zip(page, messages):
                    if (
                        msg.cc_direction == "out"
                        and not msg.cc_revoked
                        and msg.cc_external_id in totals
                    ):
                        counts = totals[msg.cc_external_id]
                        row["group_receipts"] = dict(
                            counts,
                            played=counts["played"]
                            if msg.cc_media_kind in ("voice", "audio")
                            else 0,
                        )
        return rows
