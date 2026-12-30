# License AGPL-3.0-or-later
"""Group policy lives on cc.group. Roster and pictures are explicit, read-only lookups."""
import re

from odoo import _, fields, models
from odoo.addons.contact_center.avatar import picture
from odoo.addons.contact_center.groups import group_mode
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools.misc import hmac

from .wire import Invalid, peer


LOOKUP_ERRORS = (AttributeError, KeyError, OSError, TypeError, ValueError)
TAG = re.compile(r"(?<!\S)@[\w-]+")


def group(jid):
    if not isinstance(jid, str) or not re.fullmatch(r"[0-9]{1,32}(?:-[0-9]{1,20})?@g\.us", jid):
        raise Invalid()
    return "group:" + jid[:-5]


def jid(address):
    kind, _, number = address.partition(":")
    suffix = {"group": "@g.us", "pn": "@s.whatsapp.net", "lid": "@lid"}.get(kind)
    if not suffix or (group if kind == "group" else peer)(number + suffix) != address:
        raise Invalid()
    return number + suffix


def member(primary, alternate=None):
    """Use a phone only when explicitly supplied. Never reinterpret a LID."""
    key = peer(primary)
    if alternate:
        other = peer(alternate)
        if key != other and key.startswith("pn:") == other.startswith("pn:"):
            raise Invalid()
        if other.startswith("pn:"):
            key = other
    return key


class Group(models.Model):
    _inherit = "cc.group"

    def _participant_guests(self, keys):
        return super()._participant_guests(keys) | self.env["mail.guest"].search([
            ("cc_box_id", "=", self.box_id.id), ("cc_wa_person", "in", keys),
        ])


class Guest(models.Model):
    _inherit = "mail.guest"

    cc_wa_person = fields.Char(copy=False, groups="base.group_system")
    _sql_constraints = [
        ("cc_wa_person", "unique(cc_box_id,cc_wa_person)", "Repeated WhatsApp participant."),
    ]


class Message(models.Model):
    _inherit = "mail.message"

    cc_wa_mention_keys = fields.Json(copy=False, prefetch=False, groups="base.group_system")


class WhatsApp(models.AbstractModel):
    _inherit = "cc.whatsapp.base"

    def _cc_cancel_groups(self, group=None, channel=None):
        if group and not channel:
            return
        domain = ("cc_channel_id", "=", channel.id) if channel else ("cc_channel_id.cc_is_group", "=", True)
        self.env["mail.message"]._cancel_whatsapp_pending([
            ("cc_connection_id", "=", self.connection_id.id), domain,
        ])

    def _mention_selection(self, ch, value):
        keys = value.get("mentions", [])
        if keys == []:
            return False
        if (not ch.cc_is_group or value.get("upload") is not None or not isinstance(keys, list)
                or not 1 <= len(keys) <= 32 or not isinstance(value.get("text"), str) or not TAG.search(value["text"])
                or any(not isinstance(k, str) or not re.fullmatch("[a-f0-9]{64}", k) for k in keys)
                or len(set(keys)) != len(keys)):
            raise ValidationError(_("Selecione participantes de uma mensagem de grupo."))
        if "mentions" not in self._cc_capabilities():
            raise AccessError(_("Menções indisponíveis nesta conexão."))
        return keys


class Adapter(models.AbstractModel):
    _inherit = "cc.whatsapp.adapter"

    def _cc_capabilities(self):
        caps = super()._cc_capabilities()
        if self.enabled and self.box_id.active:
            if "participants" not in caps:
                caps.append("participants")
            if self._setting("PHOTOS") == "1":
                caps.append("photo")
        return caps

    def _speaker(self, policy, author, name):
        if jid(author).endswith("@g.us") or author == "pn:" + self.owner:
            raise Invalid()
        if policy.box_id != self.box_id or not policy.key.startswith(self._prefix() + "group:"):
            raise Invalid()
        key = policy.key + "/" + author
        guest = policy._participant_guest([key])
        if guest:
            if not guest.cc_wa_person:
                guest.cc_wa_person = key
            return guest
        return self.env["mail.guest"].create(dict(
            name=name or _("Participante ••••%s") % author[-4:], cc_box_id=self.box_id.id, cc_wa_person=key,
        ))

    def _group_policy(self, keys, reply=False, lock=False):
        if len(keys) != 1 or not keys[0].startswith(self._prefix() + "group:"):
            return False
        policy = self.box_id._group_record(keys[0])
        if not policy or group_mode(self.box_id.group_policy, policy.mode) == "off":
            return False
        if reply and policy.mode != "reply":
            return False
        if lock:
            self.env.cr.execute("SELECT 1 FROM cc_group WHERE id=%s FOR SHARE", [policy.id])
            if not self.env.cr.fetchone():
                return False
        return policy

    def _cc_bind_group(self, policy):
        # This adapter uses the existing cc.group row directly.
        if policy.box_id != self.box_id or not policy.key.startswith(self._prefix() + "group:"):
            raise AccessError(_("Grupo fora desta conexão."))

    def _lookup(self):
        if not self.enabled or not self.box_id.active:
            raise AccessError(_("Conexão desativada."))
        call = self._client()
        self._verify(call)
        return call

    def _finish_lookup(self, ch=None):
        # Check the operator again after HTTP, including a concurrent policy or route change.
        self.box_id.sudo(False)._lock_team_access()
        self.env.cr.execute("SELECT 1 FROM " + self._table + " WHERE id=%s AND enabled FOR SHARE", [self.id])
        if not self.env.cr.fetchone() or self.box_id._routes().get(self.box_id.id, (False,))[0] != self:
            raise AccessError(_("A conexão mudou."))
        if ch:
            if ch.cc_is_group and not self._group_policy(self._addresses(ch), lock=True):
                raise AccessError(_("Grupo desativado."))
            ch._cc_lock()

    def _cc_group_page(self, offset):
        if self.box_id.group_policy == "none":
            raise AccessError(_("Recepção de grupos desativada."))
        try:
            rows = self._protocol.groups.directory(self._lookup(), self.session)
            page = {self._prefix() + group(gid): (name or gid)[:160] for gid, name in rows}
        except LOOKUP_ERRORS:
            raise UserError(_("Não foi possível consultar os grupos desta conexão.")) from None
        self._finish_lookup()
        return {k: page[k] for k in sorted(page)[offset:offset + 100]}, len(page) > offset + 100

    def _cc_group_name(self, key):
        if not key.startswith(self._prefix() + "group:"):
            raise AccessError(_("Grupo fora desta conexão."))
        try:
            address = jid(key[len(self._prefix()):])
            name, _people = self._protocol.groups.info(self._lookup(), self.session, address)
        except LOOKUP_ERRORS:
            raise UserError(_("Não foi possível conferir o grupo.")) from None
        self._finish_lookup()
        return (name or address)[:160]

    def _scope(self, panel, channel_id, photo=False, mention=False):
        ch = panel._checked(channel_id)
        box = ch.cc_box_id
        keys = self._addresses(ch)
        if (self.box_id != box or not keys or self._blocked(keys) or panel.env.user not in box._eligible()
                or (photo and self._setting("PHOTOS") != "1")
                or (not ch.cc_is_group and not photo)
                or (ch.cc_is_group and not self._group_policy(keys, reply=mention))
                or (mention and (not self._can_send() or panel.env.user not in ch._cc_active(box._eligible())))):
            raise AccessError(_("Operação indisponível nesta conversa."))
        return ch, keys[0][len(self._prefix()):]

    def _roster(self, call, destination):
        _name, entries = self._protocol.groups.info(call, self.session, jid(destination))
        if not isinstance(entries, list) or len(entries) > 4096:
            raise Invalid()
        prefix = self._prefix() + destination + "/"
        names = {g.cc_wa_person: g.name for g in self.env["mail.guest"].search([
            ("cc_box_id", "=", self.box_id.id), ("cc_wa_person", "in", [prefix + k for k, _role in entries]),
        ])}
        secret = self.env["ir.config_parameter"].get_param("database.secret")
        seen, result = set(), {}
        for address, role in entries:
            if address in seen or role not in ("participant", "admin", "superadmin"):
                raise Invalid()
            seen.add(address)
            own = address == "pn:" + self.owner
            name = names.get(prefix + address)
            if not name or "@" in name or re.search(r"\d{7,}", name):
                name = _("Participante ••••%s") % address[-4:]
            key = hmac(self.env, "cc.whatsapp.participant", (self.generation, destination, address), secret=secret)
            label = re.sub(r"[^\w-]+", "_", name).strip("_")[:32] or "Contato"
            result[key] = dict(name=_("Esta conta") if own else name, role=role, address=address,
                               own=own, tag=f"@{label}_{key[:6]}")
        return result

    def _cc_group_participants(self, panel, channel_id):
        ch, dest = self._scope(panel, channel_id)
        try:
            rows = self._roster(self._lookup(), dest)
        except LOOKUP_ERRORS:
            raise UserError(_("Não foi possível consultar os participantes.")) from None
        self._finish_lookup(ch)
        return dict(as_of=fields.Datetime.to_string(fields.Datetime.now()), error=False,
                    items=[dict(name=r["name"], role=r["role"]) for r in rows.values()])

    def _cc_group_people(self, panel, channel_id, photo=False):
        ch, dest = self._scope(panel, channel_id, photo=photo, mention=not photo)
        if not ch.cc_is_group:
            raise AccessError(_("Escolha um grupo."))
        try:
            rows = self._roster(self._lookup(), dest)
        except LOOKUP_ERRORS:
            raise UserError(_("Não foi possível conferir os participantes.")) from None
        self._finish_lookup(ch)
        return [dict(key=k, name=r["name"], tag=r["tag"]) for k, r in rows.items()
                if not r["own"] and (photo or r["address"].startswith("pn:"))]

    def _cc_profile_photo(self, panel, channel_id, member=False):
        ch, dest = self._scope(panel, channel_id, photo=True)
        if member and (not ch.cc_is_group or not isinstance(member, str)):
            raise AccessError(_("Participante indisponível."))
        try:
            call = self._lookup()
            if member:
                row = self._roster(call, dest)[member]
                if row["own"]:
                    raise Invalid()
                dest = row["address"]
            url = self._protocol.groups.avatar(call, self.session, jid(dest))
            result = picture({"url": url}, "url", "pps.whatsapp.net")
        except LOOKUP_ERRORS:
            raise UserError(_("Foto indisponível.")) from None
        self._finish_lookup(ch)
        return result

    def _mention_targets(self, call, msg, text):
        choices = msg.cc_wa_mention_keys
        if not choices:
            return text, []
        if not msg.cc_channel_id.cc_is_group or msg.cc_media_kind:
            raise Invalid()
        people = self._roster(call, msg.cc_destination)
        tags = {}
        for key in choices:
            row = people[key]
            if row["own"] or not row["address"].startswith("pn:"):
                raise Invalid()
            tags[row["tag"]] = "@" + row["address"][3:]
        if len(tags) != len(choices) or not tags.keys() <= set(TAG.findall(text)):
            raise Invalid()
        body = TAG.sub(lambda m: tags.get(m[0], m[0]), text)
        if len(body) > 8000:
            raise Invalid()
        return body, [jid(people[k]["address"]) for k in choices]
