# License AGPL-3.0-or-later
from urllib.parse import quote

from odoo import _, api, fields, models
from odoo.addons.contact_center.groups import group_mode
from odoo.exceptions import AccessError, UserError, ValidationError

from .gows import group_key, peer_prefix
from .transport import Unconfirmed


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _group_sources(self):
        sources = super()._group_sources()
        sources.update({conn.box_id.id: conn for conn in self.sudo().waha_connection_ids})
        return sources


class Access(models.Model):
    _inherit = "cc.group"

    def write(self, vals):
        result = super().write(vals)
        if {"since", "mode"} & vals.keys():
            # The cache and roster lookup share this lock even when the cache is empty.
            self.env["cc.waha.group"].sudo().search([
                ("policy_id", "in", self.ids),
            ]).write({"participant_cache": False})
        return result


class Group(models.Model):
    """Transport identity. Speakers and receipt evidence keep their original IDs."""

    _name = "cc.waha.group"
    _description = "WhatsApp group identity"

    connection_id = fields.Many2one("cc.waha.connection", required=True, ondelete="cascade")
    jid = fields.Char(required=True)
    policy_id = fields.Many2one("cc.group", required=True, ondelete="restrict")
    name = fields.Char(related="policy_id.name", readonly=False)
    mode = fields.Selection(related="policy_id.mode", readonly=False)
    since = fields.Datetime(related="policy_id.since", readonly=False)

    _sql_constraints = [
        ("scope", "unique(connection_id,jid)", "Group already configured."),
        ("policy", "unique(policy_id)", "Group already linked."),
    ]

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            conn = self.env["cc.waha.connection"].browse(vals["connection_id"])
            key = peer_prefix(conn.owner) + group_key(vals["jid"])
            if not vals.get("policy_id"):
                data = {k: vals.pop(k) for k in ("name", "mode", "since") if k in vals}
                vals["policy_id"] = self.env["cc.group"].create(
                    dict(data, box_id=conn.box_id.id, key=key)
                ).id
            policy = self.env["cc.group"].browse(vals["policy_id"])
            if policy.box_id != conn.box_id or policy.key != key:
                raise ValidationError(_("O grupo não corresponde à caixa."))
        return super().create(vals_list)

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

    def _group(self, jid, *, configured=False):
        self.ensure_one()
        groups = self.env["cc.waha.group"].sudo()
        policy = self.box_id.group_policy
        if not configured and policy == "none":
            return groups
        group = groups.search([("connection_id", "=", self.id), ("jid", "=", jid)], limit=1)
        if group and not configured and group_mode(policy, group.mode) == "off":
            return groups
        return group

    def _admit_group(self, jid, occurred_at):
        if self.box_id.group_policy == "none":
            return False
        group = self._group(jid, configured=True)
        key = peer_prefix(self.owner) + group_key(jid)
        policy = self.box_id._admit_group(
            key, _("Grupo %s") % jid.split("@")[0], occurred_at, group.policy_id,
        )
        if not policy:
            return False
        return group or self._cc_bind_group(policy)

    def _group_jid(self, key):
        prefix = peer_prefix(self.owner) + "group:"
        if not key.startswith(prefix):
            raise AccessError(_("Grupo fora desta conexão."))
        jid = key[len(prefix):] + "@g.us"
        group_key(jid)
        return jid

    def _cc_bind_group(self, group):
        return self.env["cc.waha.group"].sudo().create({
            "connection_id": self.id, "jid": self._group_jid(group.key), "policy_id": group.id,
        })

    def _cc_cancel_groups(self, group=None, channel=None):
        """Cancel only unreserved operations, for one group or a paused inbox."""
        pending = [("connection_id", "=", self.id), ("state", "=", "pending")]
        changes = pending + ([("target", "=", self._group_jid(group.key))] if group else [])
        self.env["cc.waha.group.change"].sudo().search(changes).write({"state": "failed"})
        if group and not channel:
            return
        channel_field = "cc_channel_id" if group else "cc_channel_id.cc_is_group"
        target = channel.id if group else True
        self.env["mail.message"].sudo().search([
            ("cc_waha_id", "=", self.id), ("cc_state", "=", "pending"),
            (channel_field, "=", target),
        ]).write({"cc_state": "failed"})
        self.env["cc.waha.action"].sudo().search(
            pending + [("message_id." + channel_field, "=", target)]
        ).write({"state": "failed"})

    def _group_for_channel(self, ch, *, history=False):
        if not ch.cc_is_group or ch.cc_box_id != self.box_id:
            return self.env["cc.waha.group"]
        keys = self._addresses(ch)
        prefix = peer_prefix(self.owner) + "group:"
        if len(keys) != 1 or not keys[0].startswith(prefix):
            return self.env["cc.waha.group"]
        return self._group(keys[0][len(prefix) :] + "@g.us", configured=history)

    def _group_page(self, offset):
        if self.box_id.group_policy == "none":
            raise UserError(_("A recepção de grupos está desativada nesta caixa."))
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

    def _cc_group_page(self, offset):
        page, more = self._group_page(offset)
        prefix = peer_prefix(self.owner)
        return {prefix + group_key(jid): name for jid, name in page.items()}, more

    def _cc_group_name(self, key):
        """Verify the precise group without scanning the session's directory."""
        jid = self._group_jid(key)
        if not self.enabled:
            raise UserError(_("Conexão indisponível."))
        try:
            client = self.sudo()._client()
            client.verify()
            row = client.request(f"/api/{self.session}/groups/{quote(jid, safe='')}")
            self._check_lookup_access()
            if row["JID"] != jid or any(row.get(k) for k in ("IsEphemeral", "IsParent", "Suspended")):
                raise Unconfirmed()
            return (row.get("Name") or jid)[:160]
        except (KeyError, TypeError, ValueError, AttributeError, Unconfirmed):
            raise UserError(_("Não foi possível confirmar este grupo.")) from None

    def group_options(self, offset=-1):
        self._group_admin()
        policy = self.box_id.group_policy
        domain = [("connection_id", "=", self.id)]
        more = False
        if offset != -1:
            page, more = self._group_page(offset)
            domain.append(("jid", "in", list(page)))
        groups = self.env["cc.waha.group"].sudo().search(domain, order="id")
        configured = {g.jid: g.mode for g in groups}
        if offset == -1:
            page = {g.jid: g.name for g in groups}
        return {
            "session": self.session,
            "box": self.box_id.name,
            "receive_groups": policy != "none",
            "group_policy": policy,
            "more": more,
            "rows": [
                dict(jid=jid, name=name, configured=configured.get(jid, "auto"),
                     mode=group_mode(policy, configured.get(jid, "auto")))
                for jid, name in page.items()
            ],
        }

    def set_group_mode(self, jid, mode, offset=-1, expected_policy=None):
        """Compatibility with callers of the previous technical action."""
        self = self.with_context({}, allowed_company_ids=[self.env.company.id])
        self._group_admin()
        self.box_id._require_group_manager()
        if not isinstance(jid, str):
            raise ValidationError(_("Invalid group policy."))
        key = peer_prefix(self.owner) + group_key(jid)
        current = self.box_id._group_record(key)
        row = self.box_id._set_group(
            self.sudo(), key, mode, expected_policy or self.box_id.group_policy,
            current.mode if current else "auto", offset, False,
        )
        return dict(jid=jid, name=row["name"], mode=row["mode"], configured=row["configured"])
