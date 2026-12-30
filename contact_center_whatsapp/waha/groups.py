# License AGPL-3.0-or-later
from urllib.parse import quote

from odoo import _, api
from odoo.addons.contact_center.groups import group_mode
from odoo.exceptions import AccessError, UserError, ValidationError

from .gows import group_key, peer_prefix
from .transport import Unconfirmed


class Access:
    __slots__ = ()

    def _participant_guests(self, keys):
        return super()._participant_guests(keys) | self.env["cc.waha.speaker"].search([
            ("group_id.policy_id", "=", self.id), "|", ("pn", "in", keys), ("lid", "in", keys),
        ]).guest_id

    def write(self, vals):
        result = super().write(vals)
        if {"since", "mode"} & vals.keys():
            # The cache and roster lookup share this lock even when the cache is empty.
            self.env["cc.waha.group"].sudo().search([
                ("policy_id", "in", self.ids),
            ]).write({"participant_cache": False})
        return result


class Group:
    """Transport identity. Speakers and receipt evidence keep their original IDs."""
    __slots__ = ()

    @api.constrains("policy_id", "connection_id", "jid")
    def _check_policy(self):
        for group in self:
            conn = group.connection_id
            key = peer_prefix(conn.owner) + group_key(group.jid)
            if group.policy_id.box_id != conn.box_id or group.policy_id.key != key:
                raise ValidationError(_("O grupo não corresponde à caixa."))

    def _speaker(self, keys, name=None):
        """Match only participant addresses proven in this group; never merge two guests."""
        self.ensure_one()
        fields_by_key = {k.split("/")[-1].split(":")[0]: k for k in keys}
        if (not keys or len(fields_by_key) != len(keys) or not set(fields_by_key) <= {"pn", "lid"}
                or any(k.partition("/")[0] != self.policy_id.key for k in keys)):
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
                self.policy_id._participant_guest(keys)
                person.write(extra)
                learned = True
            keys.update(k for k in (person.pn, person.lid) if k)
        elif name:
            guest = self.policy_id._participant_guest(keys) or self.env["mail.guest"].create(
                {"name": name, "cc_box_id": self.connection_id.box_id.id}
            )
            person = Member.create(dict(fields_by_key, group_id=self.id, guest_id=guest.id))
            learned = True
        return person, learned


class Connection:
    __slots__ = ()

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
        super()._cc_cancel_groups(group, channel)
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

    def _wa_group_options(self, offset=-1):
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
            "group_policy": policy,
            "more": more,
            "rows": [
                dict(jid=jid, name=name, configured=configured.get(jid, "auto"),
                     mode=group_mode(policy, configured.get(jid, "auto")))
                for jid, name in page.items()
            ],
        }
