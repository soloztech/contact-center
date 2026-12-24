# License AGPL-3.0-or-later
"""Explicit lookups, group mentions and administrator-only remote changes."""

import base64
import logging
import os
import re
from collections import Counter
from datetime import timedelta
from io import BytesIO
from urllib.parse import quote, urlencode, urlsplit

import requests
from PIL import Image
from urllib3.exceptions import HTTPError

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.addons.contact_center.inbox import CHANNEL
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools.image import image_process
from odoo.tools.misc import hmac

from .gows import group_key, peer_prefix
from .transport import Unconfirmed

_logger = logging.getLogger(__name__)
TAG = re.compile(r"(?<!\S)@[\w-]+")
PHONE = re.compile(r"[1-9]\d{7,14}", re.ASCII)
LOOKUP_ERRORS = (Unconfirmed, KeyError, TypeError, ValueError, AttributeError)


def _enabled(conn, feature):
    return bool(conn and conn.enabled and os.getenv("CC_WAHA_" + feature + "_" + conn.route_id.upper()) == "1")


def _people(group, photo=False):
    """Only names and opaque choices leave the server. Never use a LID as a phone."""
    people = [r for r in group._participant_directory() if not r["own"]
              and (photo or PHONE.fullmatch(r["phone"]))]
    names = [re.sub(r"[^\w-]+", "_", r["name"]).strip("_")[:36] or "Contato" for r in people]
    count = Counter(names)
    result = {}
    generation = group.connection_id.generation
    secret = group.env["ir.config_parameter"].get_param("database.secret")
    for entry, name in zip(people, names):
        key = hmac(group.env, "cc.group.member", (generation, group.id, entry["address"], entry["phone"]),
                   secret=secret)
        label = "@" + name + ("_" + key[:6] if count[name] > 1 else "")
        result[key] = dict(entry, tag=label)
    return result


PICTURE_LIMIT = 1024 * 1024


def _picture(result, field):
    """Validate relay bytes and direct CDN responses identically. No remote markup."""
    try:
        if "cc_photo" in result:
            encoded = result["cc_photo"]
            if not encoded:
                return False
            if not isinstance(encoded, str) or len(encoded) > 4 * ((PICTURE_LIMIT + 2) // 3):
                raise Unconfirmed()
            raw = base64.b64decode(encoded, validate=True)
        else:
            url = result.get(field)
            if not url:
                return False
            parsed = urlsplit(url)
            if parsed.scheme != "https" or parsed.netloc != "pps.whatsapp.net":
                raise Unconfirmed()
            with requests.get(url, stream=True, timeout=(3, 5), allow_redirects=False,
                              headers={"Accept-Encoding": "identity"}) as response:
                if (response.status_code != 200
                        or response.headers.get("Content-Encoding", "identity") != "identity"):
                    raise Unconfirmed()
                raw = response.raw.read(PICTURE_LIMIT + 1)
        if len(raw) > PICTURE_LIMIT:
            raise Unconfirmed()
        with Image.open(BytesIO(raw), formats=["JPEG", "PNG"]) as image:
            if image.width * image.height > 4_000_000:
                raise Unconfirmed()
            image.thumbnail((384, 384))
            out = BytesIO()
            image.convert("RGB").save(out, format="JPEG", quality=85)
        return base64.b64encode(out.getvalue()).decode()
    except (requests.RequestException, HTTPError, OSError, ValueError, Image.DecompressionBombError):
        raise Unconfirmed() from None


class Avatar(models.Model):
    """Short-lived channel thumbnail. Members' personal photos are never stored."""
    _name = "cc.waha.avatar"
    _description = "Private WAHA conversation thumbnail"

    channel_id = fields.Many2one(CHANNEL, required=True, ondelete="cascade")
    generation = fields.Char(required=True)
    image = fields.Binary(attachment=False, required=True)

    _sql_constraints = [("channel_unique", "unique(channel_id)", "One thumbnail per conversation.")]

    @api.model
    def _visible(self, ids):
        return self.sudo().search([
            ("channel_id", "in", ids), ("channel_id.cc_partner_id", "=", False),
            ("create_date", ">", fields.Datetime.now() - timedelta(days=1)),
        ])

    @api.autovacuum
    def _expire_avatars(self):
        self.sudo().search([("create_date", "<=", fields.Datetime.now() - timedelta(days=1))]).unlink()


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _group_tools(self, rows, routes):
        photos = {bid for bid, route in routes.items() if _enabled(route, "PHOTOS")}
        mentions = {bid for bid, route in routes.items() if _enabled(route, "MENTIONS")}
        if not photos and not mentions:
            return
        for row in rows.values():
            if row.get("blocked") or row.get("group_mode") == "off":
                continue
            if row["box_id"] in photos:
                row["can_photo"] = True
            if (row["box_id"] in mentions and row.get("group_mode") == "reply"
                    and not row.get("read_only") and self.env.uid in row["member_ids"]):
                row["mentions"] = True

        ids = [row["id"] for row in rows.values() if row.get("can_photo") and not row.get("contact")]
        if ids:
            for thumb in self.env["cc.waha.avatar"]._visible(ids):
                row = rows[thumb.channel_id.id]
                if thumb.generation == routes[row["box_id"]].generation:
                    row["avatar"] = f"/contact-center/avatar/{row['id']}/w{thumb.id}"

    def _avatar_bytes(self, channel_id, version):
        if not version.startswith("w"):
            return super()._avatar_bytes(channel_id, version)
        ch, conn, _group, _peers = self._tools_scope(channel_id, "PHOTOS")
        thumb = self.env["cc.waha.avatar"]._visible(ch.ids)
        if thumb and version == f"w{thumb.id}" and thumb.generation == conn.generation:
            return thumb.image
        return False

    def _tools_scope(self, channel_id, feature):
        if type(channel_id) is not int or channel_id <= 0:
            raise AccessError(_("Conversa indisponível."))
        ch = self._checked(channel_id)
        box = ch.cc_box_id
        conn = box._connections()
        peers = conn and conn._addresses(ch)
        if (not _enabled(conn, feature) or not peers or conn._disputed(peers)
                or self.env.user not in box._eligible()):
            raise AccessError(_("Operação indisponível nesta caixa."))
        group = self._participant_group(channel_id) if ch.cc_is_group else None
        if feature == "MENTIONS" and not (
            group and group.mode == "reply" and conn._can_send() and self.env.user in ch._cc_active(box._eligible())
        ):
            raise AccessError(_("Entre no atendimento de um grupo habilitado para responder."))
        return ch, conn, group, peers

    def _finish_lookup(self, ch, conn, group, feature):
        conn._check_lookup_access()
        if group:
            self.env.cr.execute("SELECT id FROM cc_waha_group WHERE id = %s FOR SHARE", [group.id])
        ch._cc_lock()
        if self._tools_scope(ch.id, feature)[1:3] != (conn, group):
            raise AccessError(_("A autorização mudou."))

    @api.model
    def group_people(self, channel_id, photo=False):
        self = self.with_context({}, allowed_company_ids=[self.env.company.id])
        ch, conn, group, _peers = self._tools_scope(channel_id, "PHOTOS" if photo else "MENTIONS")
        if not group:
            raise AccessError(_("Escolha um grupo."))
        try:
            people = _people(group, photo)
        except LOOKUP_ERRORS:
            raise UserError(_("Não foi possível confirmar os participantes.")) from None
        self._finish_lookup(ch, conn, group, "PHOTOS" if photo else "MENTIONS")
        return [dict(key=key, name=r["name"], tag=r["tag"]) for key, r in people.items()]

    @api.model
    def profile_photo(self, channel_id, member=False):
        self = self.with_context({}, allowed_company_ids=[self.env.company.id])
        ch, conn, group, peers = self._tools_scope(channel_id, "PHOTOS")
        if member and (not group or not isinstance(member, str) or not re.fullmatch("[a-f0-9]{64}", member)):
            raise AccessError(_("Participante indisponível."))
        # Only overlapping requests for the same photo compete. Never lock the channel during HTTP.
        self.env.cr.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))",
            [f"cc.photo:{ch.id}:{member or ''}"],
        )
        if not self.env.cr.fetchone()[0]:
            raise UserError(_("A foto já está sendo consultada."))
        try:
            client = conn._client()
            if member:
                address = _people(group, photo=True)[member]["address"]
            else:
                client.verify()
                address = peers[0][len(peer_prefix(conn.owner)):]
            if group and not member:
                result = client.request(
                    f"/api/{conn.session}/groups/{quote(group.jid, safe='')}/picture"
                )
                image = _picture(result, "url")
            else:
                kind, digits = address.split(":")
                contact = digits + {"pn": "@c.us", "lid": "@lid"}[kind]
                result = client.request("/api/contacts/profile-picture?" + urlencode({
                    "contactId": contact, "session": conn.session,
                }))
                image = _picture(result, "profilePictureURL")
        except LOOKUP_ERRORS:
            raise UserError(_("A foto não está disponível.")) from None
        self._finish_lookup(ch, conn, group, "PHOTOS")
        if not member:
            # The post-lookup lock already protects the channel. Replacing the
            # row invalidates the old URL, including an explicit empty result.
            Avatar = self.env["cc.waha.avatar"].sudo()
            Avatar.search([("channel_id", "=", ch.id)]).unlink()
            if image and not ch.sudo().cc_partner_id:
                raw = image_process(base64.b64decode(image), size=(96, 96))
                Avatar.create(dict(channel_id=ch.id, generation=conn.generation, image=base64.b64encode(raw)))
        return image

    def _mention_selection(self, ch, value):
        choices = value.get("mentions", [])
        if choices == []:
            return False
        if (not isinstance(choices, list) or not 1 <= len(choices) <= 32
                or any(not isinstance(k, str) or not re.fullmatch("[a-f0-9]{64}", k) for k in choices)
                or len(set(choices)) != len(choices) or value.get("upload") is not None
                or not isinstance(value.get("text"), str) or not TAG.search(value["text"])):
            raise ValidationError(_("Selecione os participantes de uma mensagem de texto."))
        if not ch.cc_is_group or not _enabled(self._connections(), "MENTIONS"):
            raise AccessError(_("Esta conversa não aceita menções."))
        return choices


class Message(models.Model):
    _inherit = "mail.message"

    cc_group_mentions = fields.Json(groups="base.group_system", copy=False, prefetch=False)

    def _reserve(self, client, ref, check):
        if check or not self.cc_group_mentions:
            return super()._reserve(client, ref, check)
        if not self._allowed(False) or self.cc_waha_id._client() != client:
            return
        # Re-read the live roster before taking the channel lock. Never derive a
        # recipient from display text, a phone supplied by the browser or a LID.
        conn = self.cc_waha_id
        group = conn._group_for_channel(self.cc_channel_id)
        try:
            if not group or not _enabled(conn, "MENTIONS") or self.cc_media_kind:
                raise Unconfirmed()
            people = _people(group)
            selected = [people[k] for k in self.cc_group_mentions]
            tags = {r["tag"]: "@" + r["phone"] for r in selected}
            if len(tags) != len(selected) or not tags.keys() <= set(TAG.findall(self._plain())):
                raise Unconfirmed()
            text = TAG.sub(lambda m: tags.get(m[0], m[0]), self._plain())
            if len(text) > 8000:
                raise Unconfirmed()
        except LOOKUP_ERRORS:
            self.cc_channel_id._cc_lock(change=True)
            if self.cc_state == "pending":
                self.cc_state = "failed"
                self.cc_channel_id.cc_box_id._notify_agents()
            return
        reserved = super()._reserve(client, ref, check)
        if reserved:
            reserved[0].update(text=text, mentions=[r["phone"] + "@c.us" for r in selected])
        return reserved


def _validate_change(action, target, text, phone):
    if (action not in ("create", "subject", "description", "add", "remove", "promote", "demote")
            or not all(isinstance(v, str) for v in (target, text, phone))):
        raise ValidationError(_("Alteração de grupo inválida."))
    if action != "create":
        try:
            group_key(target)
        except ValueError:
            raise ValidationError(_("Grupo inválido.")) from None
    elif target:
        raise ValidationError(_("Confira a criação do grupo."))
    if action in ("create", "subject", "description"):
        if not text.strip() or not text.isprintable() or len(text) > (2048 if action == "description" else 100):
            raise ValidationError(_("Confira o texto do grupo."))
    elif text:
        raise ValidationError(_("Texto inesperado."))
    if action not in ("subject", "description"):
        if not PHONE.fullmatch(phone):
            raise ValidationError(_("Informe o telefone completo com DDI, apenas números."))
    elif phone:
        raise ValidationError(_("Telefone inesperado."))


class Connection(models.Model):
    _inherit = "cc.waha.connection"

    def _allows_admin(self):
        return self.box_id.group_policy != "none" and _enabled(self, "GROUP_ADMIN") and self._can_send()

    def _authorized_group_change(self, target):
        self._group_admin()
        if not self._allows_admin() or (target and self._group(target).mode != "reply"):
            raise AccessError(_("Confira a permissão para administrar este grupo."))

    def group_options(self, offset=-1):
        data = super().group_options(offset)
        if self._allows_admin():
            last = self.env["cc.waha.group.change"].sudo().search(
                [("connection_id", "=", self.id), ("user_id", "=", self.env.uid)],
                order="id desc", limit=1,
            )
            data.update(can_admin=True, result=last.state or "")
        return data

    def change_group(self, action, target, text, phone, key, confirmed):
        self = self.with_context({}, allowed_company_ids=[self.env.company.id])
        _validate_change(action, target, text, phone)
        if confirmed is not True or not isinstance(key, str) or not re.fullmatch("[a-f0-9]{32}", key):
            raise ValidationError(_("Confira e confirme a operação."))
        self._authorized_group_change(target)
        model = self.env["cc.waha.group.change"].sudo()
        digest = hmac(model.env, "cc.group.change", (self.id, self.generation, action, target, text, phone))
        prior = model.search([("user_id", "=", self.env.uid), ("key", "=", key)], limit=1)
        if prior:
            if prior.digest != digest:
                raise ValidationError(_("A chave de confirmação já foi utilizada."))
            return prior.state
        if model.search_count([
            ("connection_id", "=", self.id), ("digest", "=", digest),
            ("state", "in", ("pending", "unknown")),
            ("create_date", ">=", fields.Datetime.now() - timedelta(minutes=2)),
        ]):
            raise UserError(_("Aguarde a confirmação da alteração anterior."))
        item = model.create(dict(
            user_id=self.env.uid, connection_id=self.id, generation=self.generation,
            key=key, digest=digest, action=action, target=target,
        ))
        if not self._defer("group", item.id, {"text": text, "phone": phone}, self.env.uid):
            registry, item_id = self.env.registry, item.id
            self.env.cr.postcommit.add(lambda: _dispatch_group(registry, item_id, text, phone))
        return "pending"


class GroupChange(models.Model):
    """Private receipt for an explicit action, without a copy of participant data."""
    _name = "cc.waha.group.change"
    _description = "WhatsApp group action"
    _rec_name = "action"

    connection_id = fields.Many2one("cc.waha.connection", index=True, required=True, ondelete="cascade")
    user_id = fields.Many2one("res.users", required=True, ondelete="cascade")
    action = fields.Char(required=True)
    generation = fields.Char(required=True)
    target = fields.Char()
    digest = fields.Char(required=True)
    key = fields.Char(required=True)
    state = fields.Selection([(v, v) for v in ("pending", "unknown", "accepted", "failed")],
                             required=True, default="pending")
    _sql_constraints = [("request", "unique(user_id,key)", "Duplicate group action.")]

    def _actor(self):
        self.ensure_one()
        route = self.connection_id
        if (self.state != "pending" or not self.user_id.active or not route
                or self.generation != route.generation
                or fields.Datetime.now() - self.create_date > timedelta(minutes=2)):
            raise AccessError(_("A autorização mudou."))
        actor = route.with_user(self.user_id).with_context(allowed_company_ids=[route.company_id.id])
        actor._authorized_group_change(self.target)
        return actor

    def _prepare(self, text, phone):
        """Verify target, remote admin role and participant before reserving a mutation."""
        conn = self._actor().sudo()
        client = conn._client()
        prefix = f"/api/{conn.session}/groups"
        kind = self.action
        if kind in ("create", "add"):
            aliases = client.lookup(phone)  # Includes owner verification and rejects self.
        if kind == "create":
            return client, prefix, dict(name=text, participants=[dict(id=phone + "@c.us")]), "POST"
        prefix += "/" + quote(self.target, safe="")
        people = conn._group(self.target)._participant_directory()
        if not any(r["own"] and r["role"] in ("admin", "superadmin") for r in people):
            raise AccessError(_("O número conectado precisa administrar o grupo."))
        if kind in ("subject", "description"):
            return client, prefix + "/" + kind, {kind: text}, "PUT"
        member = next((r for r in people if r["phone"] == phone), None)
        address = phone + "@c.us"
        if kind == "add":
            if member or any(r["address"] in aliases for r in people):
                raise ValidationError(_("Este número já participa."))
        else:
            expected = "admin" if kind == "demote" else "participant"
            if not member or member["own"] or member["role"] != expected:
                raise AccessError(_("Participante ou papel não confirmado."))
            namespace, digits = member["address"].split(":")
            address = digits + ("@lid" if namespace == "lid" else "@c.us")
        section = "admin" if kind in ("promote", "demote") else "participants"
        return client, f"{prefix}/{section}/{kind}", dict(participants=[dict(id=address)]), "POST"

    def _reserve_change(self, client):
        actor = self._actor()
        actor._check_lookup_access()
        if actor.sudo()._client() != client:
            raise Unconfirmed()
        if self.target:
            group = self.connection_id._group(self.target)
            group.participant_cache = False
        self.state = "unknown"


def _dispatch_group(registry, item_id, text, phone):
    def record(cr):
        return api.Environment(cr, SUPERUSER_ID, {})["cc.waha.group.change"].browse(item_id).exists()

    # Finish reservation before the HTTP mutation. Do not retry uncertain writes.
    try:
        with registry.cursor() as cr:
            client, path, body, method = record(cr)._prepare(text, phone)
        with registry.cursor() as cr:
            record(cr)._reserve_change(client)
    except Exception:
        _logger.warning("Group action %s could not be reserved", item_id)
        with registry.cursor() as cr:
            item = record(cr)
            if item and item.state == "pending":
                item.state = "failed"
        return
    try:
        if method == "PUT":
            # GOWS returns an empty 2xx. Read back the exact group once, never repeat a PUT.
            client.request(path, body, method=method, expected=None)
            endpoint, field = path.rsplit("/", 1)
            details = client.request(endpoint)
            if (quote(details["JID"], safe="") != endpoint.rsplit("/", 1)[1]
                    or details["Name" if field == "subject" else "Topic"] != text):
                return
        elif "name" in body:
            answer = client.request(path, body)
            group_key(answer["JID"])
        else:
            answer = client.request(path, body, expected=list)
            if len(answer) != 1 or answer[0].get("Error") != 0:
                return
        with registry.cursor() as cr:
            item = record(cr)
            if item and item.state == "unknown":
                item.state = "accepted"
                conn = item.connection_id
                if item.action == "subject" and item.generation == conn.generation:
                    group = conn._group(item.target)
                    if group and group.mode == "reply":
                        group.name = text
                        remote = peer_prefix(conn.owner) + group_key(item.target)
                        channel = item.env["cc.alias"].search([
                            ("box_id", "=", conn.box_id.id), ("key", "=", remote)
                        ]).channel_id
                        if channel:
                            channel._cc_lock(change=True)
                            channel.name = text
                            conn.box_id._notify_agents()
    except Exception:
        _logger.warning("Group action %s was not confirmed", item_id)
