# License AGPL-3.0-or-later
from odoo import _, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from .gows import group_key, peer_prefix
from .transport import Unconfirmed


class Group(models.Model):
    """Explicit activation only. An absent row denies group intake."""

    _name = "cc.waha.group"
    _description = "WhatsApp group policy"

    connection_id = fields.Many2one("cc.waha.connection", required=True, ondelete="cascade")
    jid = fields.Char(required=True)
    name = fields.Char(required=True)
    mode = fields.Selection(
        [("off", "Disabled"), ("receive", "Receive"), ("reply", "Receive and reply")],
        default="off",
        required=True,
    )
    since = fields.Datetime()

    _sql_constraints = [("scope", "unique(connection_id,jid)", "Group already configured.")]

    def _speaker(self, keys, name=None):
        """Match only participant addresses proven in this group; never merge two guests."""
        self.ensure_one()
        fields_by_key = {k.split("/")[-1].split(":")[0]: k for k in keys}
        if len(fields_by_key) != len(keys) or not set(fields_by_key) <= {"pn", "lid"}:
            raise ValidationError(_("Conflicting participant addresses."))
        Member = self.env["cc.waha.speaker"]
        person = Member.search(
            [("group_id", "=", self.id), "|", ("pn", "in", list(keys)), ("lid", "in", list(keys))]
        )
        if len(person) > 1 or any(
            person[field] and person[field] != key for field, key in fields_by_key.items() if person
        ):
            raise ValidationError(_("Conflicting participant addresses."))
        learned = False
        if person:
            extra = {field: key for field, key in fields_by_key.items() if not person[field]}
            if extra:
                person.write(extra)
                learned = True
            keys.update(k for k in (person.pn, person.lid) if k)
        elif name:
            guest = self.env["mail.guest"].create(
                {"name": name, "cc_box_id": self.connection_id.box_id.id}
            )
            person = Member.create(dict(fields_by_key, group_id=self.id, guest_id=guest.id))
            learned = True
        return person, learned


class Speaker(models.Model):
    _name = "cc.waha.speaker"
    _description = "Observed WhatsApp group author"
    _rec_name = "guest_id"

    group_id = fields.Many2one("cc.waha.group", required=True, ondelete="cascade")
    guest_id = fields.Many2one("mail.guest", required=True, ondelete="restrict", index=True)
    pn = fields.Char()
    lid = fields.Char()
    _sql_constraints = [
        ("address", "CHECK (pn IS NOT NULL OR lid IS NOT NULL)", "Missing participant."),
        ("phone", "unique(group_id,pn)", "Phone already linked."),
        ("lid", "unique(group_id,lid)", "LID already linked."),
    ]


class Connection(models.Model):
    _inherit = "cc.waha.connection"

    def _group_admin(self):
        self.ensure_one()
        if (
            not self.env.user.has_group("contact_center_waha.group_waha")
            or self.company_id != self.env.company
            or not self.box_id.active
            or self.box_id not in self.env["cc.inbox"]._authorized()
            or self.env.user not in self.box_id._eligible()
        ):
            raise AccessError(_("Group configuration requires access to this inbox."))

    def action_groups(self):
        self._group_admin()
        return {
            "type": "ir.actions.client",
            "name": _("Grupos do WhatsApp"),
            "tag": "contact_center_waha.groups",
            "params": {"connection_id": self.id},
        }

    def _group(self, jid):
        self.ensure_one()
        return (
            self.env["cc.waha.group"]
            .sudo()
            .search([("connection_id", "=", self.id), ("jid", "=", jid)], limit=1)
        )

    def _group_for_channel(self, ch):
        if not ch.cc_is_group or ch.cc_box_id != self.box_id:
            return self.env["cc.waha.group"]
        keys = self._addresses(ch)
        prefix = peer_prefix(self.owner) + "group:"
        if len(keys) != 1 or not keys[0].startswith(prefix):
            return self.env["cc.waha.group"]
        return self._group(keys[0][len(prefix) :] + "@g.us")

    def _group_page(self, offset):
        if not self.enabled or type(offset) != int or not 0 <= offset <= 100000 or offset % 100:
            raise UserError(_("Invalid session or page."))
        try:
            client = self.sudo()._client()
            client.verify()
            rows = client.request(
                "/api/"
                + self.session
                + "/groups?exclude=participants&sortBy=id&sortOrder=asc&limit=100&offset="
                + str(offset),
                expected=list,
            )
            self._check_lookup_access()
            if len(rows) > 100:
                raise Unconfirmed()
            page = {}
            for row in rows:
                key = row["JID"]
                group_key(key)
                if not (row.get("IsEphemeral") or row.get("IsParent") or row.get("Suspended")):
                    page[key] = (row.get("Name") or key)[:160]
            return page, len(rows) == 100
        except (KeyError, TypeError, ValueError, AttributeError, Unconfirmed):
            raise UserError(_("Não foi possível validar os grupos desta conexão.")) from None

    def group_options(self, offset=-1):
        self._group_admin()
        policies = (
            self.env["cc.waha.group"]
            .sudo()
            .search([("connection_id", "=", self.id)], order="name,id")
        )
        configured = {p.jid: p.mode for p in policies}
        page, more = (
            ({p.jid: p.name for p in policies}, False) if offset == -1 else self._group_page(offset)
        )
        return {
            "session": self.session,
            "box": self.box_id.name,
            "more": more,
            "rows": [dict(jid=k, name=n, mode=configured.get(k, "off")) for k, n in page.items()],
        }

    def set_group_mode(self, jid, mode, offset=-1):
        self = self.with_context({}, allowed_company_ids=self.env.companies.ids)
        self._group_admin()
        if not isinstance(jid, str) or mode not in ("off", "receive", "reply"):
            raise ValidationError(_("Invalid group policy."))
        if mode == "reply" and not self._can_send():
            raise AccessError(_("Sending is disabled on this connection."))
        group = self._group(jid)
        if not group or (mode != "off" and (group.mode == "off" or offset != -1)):
            page, _more = self._group_page(offset)
            if jid not in page:
                raise UserError(_("Group not found in the verified list."))
            name = page[jid]
        else:
            name = group.name
        key = peer_prefix(self.owner) + group_key(jid)
        vals = {"name": name, "mode": mode}
        if mode != "off" and (not group or group.mode == "off"):
            vals["since"] = fields.Datetime.now()
        if group:
            group.write(vals)
        elif mode != "off":
            self.env["cc.waha.group"].sudo().create(dict(vals, jid=jid, connection_id=self.id))
        ch = (
            self.env["cc.alias"]
            .sudo()
            .search([("box_id", "=", self.box_id.id), ("key", "=", key)])
            .channel_id
        )
        if ch:
            ch._cc_lock(change=True)
            if name != ch.name:
                ch.name = name
            if mode != "reply":
                self.env["mail.message"].sudo().search(
                    [
                        ("cc_channel_id", "=", ch.id),
                        ("cc_state", "=", "pending"),
                        ("cc_waha_id", "=", self.id),
                    ]
                ).write({"cc_state": "failed"})
            self.box_id._notify_agents()
        return dict(jid=jid, name=name, mode=mode)
