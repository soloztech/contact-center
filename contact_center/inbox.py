# License AGPL-3.0-or-later
from odoo import _, api, fields, models, release
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools import html2plaintext

CHANNEL = "mail.channel" if release.version_info[0] == 16 else "discuss.channel"
MEMBER = CHANNEL + ".member"
BATCH_REFRESH = object()
ANSWERS = ("accepted", "sent", "delivered", "read", "played", "simulated")


class AddressConflict(ValidationError):
    """A rejected association whose review must survive webhook admission."""


class Inbox(models.Model):
    _name = "cc.inbox"
    _description = "Contact Center inbox"
    _check_company_auto = True

    name = fields.Char(required=True)
    company_id = fields.Many2one(
        "res.company", required=True, default=lambda self: self.env.company
    )
    user_ids = fields.Many2many("res.users", string="Agents", domain=[("share", "=", False)])
    active = fields.Boolean(default=True)
    delivery_notice = fields.Char(compute="_compute_delivery_notice")

    @api.depends("active")
    @api.depends_context("lang")
    def _compute_delivery_notice(self):
        for box in self:
            box.delivery_notice = (
                _("Simulação · Sem conector. As respostas não são enviadas.")
                if box.active
                else _("Caixa arquivada · Recepção e envio desativados.")
            )

    @api.constrains("user_ids", "company_id")
    def _check_agents(self):
        for box in self:
            if any(u.share or box.company_id not in u.company_ids for u in box.user_ids):
                raise ValidationError(_("Only internal users of this company can participate."))

    def write(self, vals):
        if "company_id" in vals and any(b.company_id.id != vals["company_id"] for b in self):
            raise ValidationError(_("Create a separate inbox for another company."))
        changing = {"user_ids", "active"} & vals.keys()
        old_team = self.sudo().user_ids if changing else None
        result = super().write(vals)
        if changing:
            for box in self:
                sub = self.env[MEMBER].sudo().search([("channel_id.cc_box_id", "=", box.id)])
                authorized = box.user_ids.partner_id if box.active else self.env["res.partner"]
                sub.filtered(lambda m, team=authorized: m.partner_id not in team).unlink()
            self._notify_agents(old_team | self.sudo().user_ids)
        return result

    def _notify_agents(self, users=None):
        # A recovery window signals once after processing, not once per row.
        if self.env.context.get("cc_refresh") is BATCH_REFRESH:
            return
        # Invalidate, never deliver conversation data via bus.
        team = self.sudo().user_ids if users is None else users
        for partner in team.partner_id:
            self.env["bus.bus"].sudo()._sendone(partner, "cc.refresh", {})

    def _technical_list(self, view_ref, domain=None):
        """Read-only technical shortcuts. Never elevate the underlying records."""
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Administrator access required."))
        view = self.env.ref(view_ref)
        return {
            "type": "ir.actions.act_window",
            "name": view.name,
            "res_model": view.model,
            "views": [(view.id, view.type)],
            "domain": domain or [],
            "context": {"active_test": False, "create": False, "edit": False, "delete": False},
        }

    def _authorized(self):
        if not self.env.user.has_group("contact_center.group_agent"):
            raise AccessError(_("Agent access required."))
        return self.search(
            [("user_ids", "in", [self.env.uid]), ("company_id", "=", self.env.company.id)]
        )

    def _checked(self, channel_id):
        boxes = self._authorized()
        ch = self.env[CHANNEL].search(
            [
                ("id", "=", int(channel_id)),
                ("cc_box_id", "in", boxes.ids),
                ("active", "in", [True, False]),
            ],
            limit=1,
        )
        if not ch:
            raise AccessError(_("Conversation not available."))
        return ch

    def _eligible(self):
        self.ensure_one()
        return self.sudo().user_ids.filtered(
            lambda u: (
                u.active
                and not u.share
                and self.company_id in u.company_ids
                and self.env.ref("contact_center.group_agent") in u.groups_id
            )
        )

    def _resolve(self, keys, unbound=None):
        """Resolve once per event. Never create a channel for a technical update."""
        self.ensure_one()
        Alias = self.env["cc.alias"]

        def lookup(addresses):
            return Alias.search([("box_id", "=", self.id), ("key", "in", sorted(addresses))])

        known = lookup(keys)
        if unbound and len(known) < len(keys):
            # A newly asserted alternate can itself be part of an orphaned
            # pair. Validate it before attaching or applying any old updates.
            extra = unbound(keys.difference(known.mapped("key"))) - keys
            if extra:
                known |= lookup(extra)
                keys = keys | extra
        ch = known.channel_id
        for channel in ch.sorted("id"):
            channel._cc_lock(change=True)
        existing = set(Alias.search([("channel_id", "in", ch.ids)]).mapped("key")) if ch else set()
        addresses = existing | keys
        if len(ch) > 1 or len({k.rpartition(":")[0] for k in addresses}) != len(addresses):
            self.env["cc.address.review"]._block(self, keys)
            raise AddressConflict(_("Conflicting addresses. Outbound delivery blocked for review."))
        missing = keys - existing
        if ch and missing:
            ch._cc_bind(missing)
        return ch, addresses, bool(missing)

    def _new_channel(self, name, keys, *, group=False):
        """Only after validating the sender or a manual direct destination."""
        self.ensure_one()
        if not self.env.su or not self.active or not keys:
            raise AccessError(_("Invalid admission."))
        Channel = self.env[CHANNEL]
        guest = (
            self.env["mail.guest"]
            if group
            else self.env["mail.guest"].create({"name": name or _("Visitor"), "cc_box_id": self.id})
        )
        ch = Channel.create(
            {
                "name": name if group else guest.name,
                "cc_is_group": group,
                "channel_type": "channel",
                "group_public_id": self.env.ref("contact_center.group_agent").id,
                "cc_guest_id": guest.id,
                "cc_box_id": self.id,
            }
        )
        # Native channel creation adds the technical creator; it is not an agent.
        ch.channel_member_ids.unlink()
        ch._cc_bind(keys)
        return ch

    def _receive(
        self,
        remote,
        name,
        text,
        native_id,
        direction="in",
        aliases=(),
        occurred_at=False,
        resolved=None,
        origin="live",
        external_source=False,
        technical_author=False,
        group=False,
        participant=False,
        media_kind=False,
    ):
        """Trusted adapter only: remote and native_id are scoped, normalized keys."""
        self.ensure_one()
        if (
            not self.env.su
            or not self.active
            or not remote
            or not native_id
            or direction not in ("in", "out")
        ):
            raise AccessError(_("Invalid admission."))
        if origin not in ("live", "recovery", "import"):
            raise ValidationError(_("Invalid admission origin."))
        ch, keys, learned = resolved or self._resolve({remote, *aliases})
        if not ch:
            ch = self._new_channel(name, keys, group=group)
        if ch.cc_is_group != bool(group) or bool(participant) != bool(group and direction == "in"):
            raise AccessError(_("Invalid group participant."))
        Msg = self.env["mail.message"]
        found = Msg.search(
            [
                ("cc_channel_id", "=", ch.id),
                ("cc_external_id", "=", native_id),
                ("cc_direction", "=", direction),
                *([("author_guest_id", "=", participant.id)] if participant else []),
            ],
            limit=1,
        )
        if found:
            return found
        # Deduplication comes first: a device echo must not replace a panel
        # author, nor may a later configuration rewrite an earlier message.
        inbound = direction == "in"
        assigned = (
            not inbound
            and external_source == "external_device"
            and technical_author
            and technical_author in self._eligible()
        )
        metadata = dict(
            native_id=native_id,
            participant=participant,
            media_kind=media_kind,
            occurred_at=occurred_at,
            external_source=external_source if not inbound else False,
            partner=technical_author.partner_id.id if assigned else False,
        )
        if origin == "import":
            return ch._cc_add(text, direction, history=True, **metadata)
        ep = ch.cc_episode_id
        late = bool(occurred_at and ch.cc_latest_id and occurred_at < ch.cc_latest_id.date)
        # The webhook timestamp may predate local reception. Only a known
        # resolution or a valid answer can remove an unseen customer question.
        if not ep or (occurred_at and occurred_at < ep.opened_at):
            prev = self.env["cc.episode"].search(
                [("channel_id", "=", ch.id), ("closed_at", "!=", False)], order="id desc", limit=1
            )
            if occurred_at and prev.closed_at and occurred_at < prev.closed_at:
                return ch._cc_add(text, direction, history=True, **metadata)
        answered = False
        if late and inbound:
            answered = bool(
                Msg.search(
                    [
                        ("cc_channel_id", "=", ch.id),
                        ("cc_direction", "=", "out"),
                        ("cc_revoked", "=", False),
                        ("cc_state", "in", ANSWERS),
                        ("date", ">", occurred_at),
                    ],
                    limit=1,
                )
            )
        if inbound and not ep and not answered:
            previous = prev.last_agent_id
            ch.cc_episode_id = self.env["cc.episode"].create(
                {
                    "channel_id": ch.id,
                    "preferred_id": previous.id
                    if previous and previous in self._eligible()
                    else False,
                }
            )
        msg = ch._cc_add(text, direction, **metadata)
        if not late:
            ch.write({"cc_due": inbound, "cc_latest_id": msg.id})
        elif inbound and not answered:
            ch.cc_due = True
        elif not inbound:
            ch._cc_refresh_due()
        if inbound and not answered:
            domain = [("channel_id", "=", ch.id)]
            values = {"archived": False}
            if late:
                # Leave the newer preview intact but mark a missed question unread.
                values["read_through"] = 0
            else:
                domain.append(("archived", "=", True))
            self.env["cc.preference"].search(domain).write(values)
        self._notify_agents()
        return msg

    def _delivery_modes(self):
        return {box.id: "simulation" for box in self}

    def _send_text(self, ch, value):
        # A connector must explicitly opt into sending. A stale client cannot
        # turn a simulation into a delivery (or report a live send as simulated).
        self._validate_text(value)
        msg = ch.sudo()._cc_add(value, "out", self.env.user.partner_id.id)
        ch.cc_episode_id.sudo().last_agent_id = self.env.uid
        ch.sudo().write({"cc_latest_id": msg.id, "cc_due": False})

    @staticmethod
    def _validate_text(value):
        if not isinstance(value, str) or not value.strip() or len(value) > 8000 or "\x00" in value:
            raise ValidationError(_("Text required (max 8000 characters)."))

    def _delivery_action(self, ch, action, message_id):
        raise UserError(_("This operation requires an active connector."))

    @api.model
    def get_panel(self, focus_id=False, filters=None, offset=0, draft_ids=None):
        self = self.with_context(active_test=True)
        boxes = self._authorized()
        modes = boxes._delivery_modes()
        pool = {b.id: b._eligible() for b in boxes}
        users = (
            self.env["res.users"]
            .sudo()
            .browse(list({u.id for group in pool.values() for u in group}))
        )
        labels = self.env["cc.label"].search([("company_id", "=", self.env.company.id)])
        channels, page = self._panel_page(
            boxes, pool, labels, filters, offset, [] if draft_ids is None else draft_ids
        )
        # Never let the open chat displace a match or change a counter.
        separate = False
        if focus_id and int(focus_id) not in channels.ids:
            focus = self._checked(focus_id)
            if filters is None:  # Previous clients expect focus in their 500-row window.
                channels = focus | channels[:499]
            else:
                channels |= focus
                separate = True
        prefs = {
            p.channel_id.id: p
            for p in self.env["cc.preference"].search(
                [("user_id", "=", self.env.uid), ("channel_id", "in", channels.ids)]
            )
        }
        contacts = self._linked_contacts(channels)
        rows = []
        for ch in channels:
            partner = contacts.get(ch.id)
            ep = ch.cc_episode_id
            members = ch._cc_active(pool[ch.cc_box_id.id])
            pref = prefs.get(ch.id)
            latest = ch.cc_latest_id
            rows.append(
                dict(
                    id=ch.id,
                    box_id=ch.cc_box_id.id,
                    name=ch.name,
                    contact=self._contact_label(partner) if partner else False,
                    kind="group" if ch.cc_is_group else "direct",
                    member_ids=members.ids,
                    team=members.mapped("name"),
                    tag_ids=ch.cc_tag_ids.ids,
                    resolved=not ep,
                    preferred=bool(ep and not members and ep.preferred_id.id == self.env.uid),
                    archived=bool(pref and pref.archived),
                    due=ch.cc_due,
                    unread=bool(latest and (not pref or pref.read_through < latest.id)),
                    latest_id=latest.id or 0,
                    preview=latest._cc_preview()[:130] if latest else "",
                    date=fields.Datetime.to_string(latest.date or ch.create_date),
                )
            )
        return dict(
            me=self.env.uid,
            focus=rows.pop() if separate else False,
            **page,
            boxes=[
                dict(id=b.id, name=b.name, mode=modes[b.id], user_ids=pool[b.id].ids) for b in boxes
            ],
            agents=[dict(id=u.id, name=u.name) for u in users],
            labels=[dict(id=t.id, name=t.name, color=t.color) for t in labels],
            conversations=rows,
        )

    @api.model
    def get_messages(self, channel_id, before=False, limit=50):
        ch = self._checked(channel_id)
        domain = [("cc_channel_id", "=", ch.id)]
        if before:
            cursor = self.env["mail.message"].search(domain + [("id", "=", int(before))], limit=1)
            if not cursor:
                raise AccessError(_("Unavailable history."))
            domain.extend(
                [
                    "|",
                    ("date", "<", cursor.date),
                    "&",
                    ("date", "=", cursor.date),
                    ("id", "<", cursor.id),
                ]
            )
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValidationError(_("Invalid history window."))
        msgs = self.env["mail.message"].search(domain, order="date desc,id desc", limit=limit)
        return [
            dict(
                id=m.id,
                author=m.author_id.name or m.author_guest_id.name or "",
                # Don't merge the labels of two different authors with the same name.
                author_key=f"p{m.author_id.id}" if m.author_id else (
                    f"g{m.author_guest_id.id}" if m.author_guest_id else False
                ),
                external_source=m.cc_external_source,
                date=fields.Datetime.to_string(m.date),
                body=html2plaintext(m.body or ""),
                media=m._cc_media_info(),
                direction=m.cc_direction,
                state=m.cc_state,
                revoked=m.cc_revoked,
                edited=bool(m.cc_edited_at),
                quote=(
                    m.cc_quote_id._cc_preview()[:150]
                    if m.cc_quote_id and not m.cc_quote_id.cc_revoked
                    else _("Referência indisponível")
                    if m.cc_quote_id or m.sudo().cc_quote_ref
                    else False
                ),
                **m._cc_controls(),
            )
            for m in reversed(msgs)
        ]

    @api.model
    def perform(self, channel_id, action, value=False):
        self = self.with_context({}, allowed_company_ids=self.env.companies.ids)
        ch = self._checked(channel_id)
        box = ch.cc_box_id
        allowed = box._eligible()
        uid = self.env.uid
        if uid not in allowed.ids:
            raise AccessError(_("Not an agent of this inbox."))
        if action == "read" and value is not False and value != (ch.cc_latest_id.id or 0):
            raise UserError(
                _("Chegou uma nova mensagem. Confira a conversa antes de marcar como lida.")
            )
        if action in ("read", "unread", "archive", "unarchive"):
            Pref = self.env["cc.preference"].sudo()
            pref = Pref.search([("user_id", "=", uid), ("channel_id", "=", ch.id)], limit=1)
            if not pref:
                # Concurrent first use in two tabs: serialize before the unique
                # insert so Odoo can retry with a fresh snapshot.
                ch._cc_lock(change=True)
                pref = Pref.create({"user_id": uid, "channel_id": ch.id})
            if action in ("read", "unread"):
                pref.read_through = (ch.cc_latest_id.id or 0) if action == "read" else 0
            else:
                pref.archived = action == "archive"
            # Refresh only this operator's other tabs, never the customer's chat.
            box._notify_agents(self.env.user)
            return True
        ch._cc_lock(change=True)
        box._notify_agents(allowed.filtered(lambda u: u.id != uid))
        if action == "tag":
            tag = self.env["cc.label"].search(
                [("id", "=", int(value)), ("company_id", "=", box.company_id.id)], limit=1
            )
            if not tag:
                raise AccessError(_("Invalid label."))
            ch.sudo().write({"cc_tag_ids": [(3 if tag in ch.cc_tag_ids else 4, tag.id)]})
            return True
        if action == "check":
            box._delivery_action(ch, action, int(value))
            return True
        ep = ch.cc_episode_id
        if not ep:
            raise UserError(_("This interaction has ended."))
        if action == "join":
            ch._cc_join(uid)
            return True
        if uid not in ch._cc_active(allowed).ids:
            raise AccessError(_("Join the conversation first."))
        if action in ("invite", "transfer"):
            target = int(value)
            if target == uid or target not in allowed.ids:
                raise AccessError(_("Invalid agent for this inbox."))
            ch._cc_join(target)
        if action in ("transfer", "leave"):
            ch._cc_leave(uid)
        elif action == "resolve":
            if value is not False and value != (ch.cc_latest_id.id or 0):
                raise UserError(
                    _("Chegou uma nova mensagem. Confira a conversa antes de resolver.")
                )
            ep.sudo().closed_at = fields.Datetime.now()
            # Release the partial unique index before a same-transaction reopen.
            ep.sudo().flush_recordset(["closed_at"])
            ch.sudo().write({"cc_episode_id": False, "cc_due": False})
        elif action == "note":
            box._validate_text(value)
            ch.sudo().cc_latest_id = ch.sudo()._cc_add(value, "note", self.env.user.partner_id.id)
        elif action == "send":
            box._send_text(ch, value)
        elif action == "resume":
            box._delivery_action(ch, action, int(value))
        elif action not in ("invite", "leave", "transfer"):
            raise UserError(_("Unknown operation."))
        return True
