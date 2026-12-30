# License AGPL-3.0-or-later
"""Persist intent, verify the account, commit a single reservation, then call the API."""
import base64
import hashlib
import logging
import re
import secrets
from html import unescape

from psycopg2.errors import SerializationFailure, UniqueViolation

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.addons.contact_center.inbox import CHANNEL
from odoo.addons.contact_center.media import prepare_file
from odoo.exceptions import AccessError, UserError, ValidationError

from .wire import Invalid

_logger = logging.getLogger(__name__)
TRANSPORT_ERRORS = (ValueError, KeyError, TypeError, OSError, AttributeError)


def _dispatch(registry, model, cid, mid):
    def load(cr):
        env = api.Environment(cr, SUPERUSER_ID, {})
        return env[model].browse(cid).exists(), env["mail.message"].browse(mid).exists()

    try:
        with registry.cursor() as cr:
            conn, msg = load(cr)
            if not conn or not msg or msg.cc_state != "pending":
                return
            if not conn._eligible_message(msg):
                conn._fail(msg)
                return
            call, protocol = conn._client(), conn._protocol
            session, owner, instance = conn.session, conn.owner, conn.instance_id
            selected = msg.cc_channel_id.cc_is_group and msg.cc_wa_mention_keys
        protocol.verify(call, session, owner, instance_id=instance)
        mentions = []
        if selected:
            with registry.cursor() as cr:
                conn, msg = load(cr)
                wire_text, mentions = conn._mention_targets(call, msg, msg._plain())
    except TRANSPORT_ERRORS:
        with registry.cursor() as cr:
            conn, msg = load(cr)
            if conn and msg:
                conn._fail(msg)
        return

    # Re-read permissions and generation after the network lookup, on a fresh snapshot.
    for attempt in range(3):
        try:
            with registry.cursor() as cr:
                conn, msg = load(cr)
                args = conn and msg and conn._reserve(msg)
                if not args:
                    return
                preview = msg.cc_wa_link_preview
            break
        except SerializationFailure:
            if attempt == 2:
                with registry.cursor() as cr:
                    conn, msg = load(cr)
                    if conn and msg:
                        conn._fail(msg)
                return

    try:
        if mentions:
            args = (args[0], wire_text, *args[2:])
        options = {"link_preview": True} if preview else {}
        native = protocol.send(call, session, *args, instance_id=instance, mentions=mentions, **options)
    except TRANSPORT_ERRORS:
        # Never retry a POST. A lost response is not proof of a failed send.
        _logger.warning("Unconfirmed outbound delivery for message %s", mid)
        return

    # An echo may have committed concurrently. Only repeat the local confirmation.
    for attempt in range(2):
        try:
            with registry.cursor() as cr:
                conn, msg = load(cr)
                if conn and msg:
                    conn._confirm(msg, native, wire_text if mentions else None)
            return
        except (SerializationFailure, UniqueViolation):
            if attempt:
                _logger.warning("Pending delivery reconciliation for message %s", mid)


class Message(models.Model):
    _inherit = "mail.message"

    # Only this choice is needed after commit. Never persist the site image.
    cc_wa_link_preview = fields.Boolean(copy=False, groups="base.group_system")

    def _plain(self):
        body = str(self.body or "")
        return unescape(body[3:-4] if body.startswith("<p>") and body.endswith("</p>") else body)

    def _cancel_whatsapp_pending(self, domain):
        # Never cancel a reservation, an external echo or a different network's request.
        registry = self.env["cc.connection"]._provider_models()
        providers = [key for key, name in registry.items() if getattr(self.env[name], "_cc_whatsapp", False)]
        self.sudo().search([
            ("cc_connection_id.provider", "in", providers),
            ("cc_sender_id", "!=", False), ("cc_state", "=", "pending"),
            ("cc_external_id", "=", False), *domain,
        ]).write({"cc_state": "failed"})


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def write(self, vals):
        result = super().write(vals)
        if {"user_ids", "active"} & vals.keys():
            for box in self.sudo():
                self.env["mail.message"]._cancel_whatsapp_pending([
                    ("cc_channel_id.cc_box_id", "=", box.id),
                    ("cc_sender_id", "not in", box.user_ids.ids if box.active else []),
                ])
        return result


class Channel(models.Model):
    _inherit = CHANNEL

    def write(self, vals):
        if "cc_episode_id" in vals and not vals["cc_episode_id"] and self.env.su:
            self.env["mail.message"]._cancel_whatsapp_pending([("cc_channel_id", "in", self.ids)])
        return super().write(vals)

    def _cc_leave(self, uid):
        super()._cc_leave(uid)
        self.env["mail.message"]._cancel_whatsapp_pending([
            ("cc_channel_id", "=", self.id), ("cc_sender_id", "=", uid),
        ])


class WhatsApp(models.AbstractModel):
    _inherit = "cc.whatsapp.base"
    _mention_field = "cc_wa_mention_keys"

    def _cc_send(self, box, ch, value, *, link_preview=False):
        if not self._can_send() or self.box_id != box or ch.cc_box_id != box:
            raise AccessError(_("Confira a conexão da caixa."))
        key, text = value.get("key"), value.get("text")
        if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key):
            raise ValidationError(_("Identificador de envio inválido."))
        if value.keys() - {"key", "destination", "text", "reply_to", "upload", "mentions"}:
            raise ValidationError(_("Parâmetros de envio inválidos."))
        content = None
        upload = value.get("upload")
        if upload is None:
            box._validate_text(text)
        else:
            if (not isinstance(upload, dict) or upload.keys() - {"raw", "name", "voice", "note"}
                    or not isinstance(upload.get("raw"), bytes) or not isinstance(upload.get("name"), str)
                    or not isinstance(text, str) or len(text) > 1024 or "\x00" in text):
                raise ValidationError(_("Anexo ou legenda inválidos."))
            content = prepare_file(upload["raw"], upload["name"], voice=upload.get("voice") is True,
                                   note=upload.get("note") is True)
            kind = content["kind"]
            if ("file" if kind == "pdf" else kind) not in self._cc_capabilities():
                raise ValidationError(_("Formato indisponível nesta conexão."))
            if text and kind in ("voice", "ptv", "sticker"):
                raise ValidationError(_("Voz, figurinha e nota de vídeo não admitem legenda."))

        Msg = self.env["mail.message"].sudo()
        parent = Msg
        if value.get("reply_to"):
            if type(value["reply_to"]) is not int or not (parent := Msg.browse(value["reply_to"]).exists()):
                raise ValidationError(_("Citação inválida."))
        mentions = self._mention_selection(ch, value)
        dest = self._prepare_delivery(ch, value, parent, content)
        prior = Msg.search([("cc_sender_id", "=", box.env.uid), ("cc_send_key", "=", key)], limit=1)
        if prior:
            file = prior._cc_file() if content and prior.cc_connection_id == self.connection_id else None
            if (prior.cc_connection_id != self.connection_id or prior.cc_generation != self.generation
                    or prior.cc_channel_id != ch or prior.cc_destination != dest or prior.cc_quote_id != parent
                    or prior.cc_snapshot_id or prior.cc_revoked or prior.cc_expired or prior._plain() != text
                    or prior.cc_wa_link_preview != link_preview or prior[self._mention_field] != mentions
                    or prior.cc_media_kind != (content["kind"] if content else False)
                    or (content and (not file or file.name != content["name"]
                                     or file.checksum != hashlib.sha1(content["raw"]).hexdigest()))):
                raise ValidationError(_("Esta chave de envio já foi utilizada."))
            return
        self._check_action_key(box.env.uid, key)
        msg = ch.sudo()._cc_add(text, "out", box.env.user.partner_id.id,
                               connection=self.connection_id, generation=self.generation)
        if msg._plain() != text:
            raise ValidationError(_("Confira a formatação do texto."))
        msg.write({
            "cc_send_key": key, "cc_sender_id": box.env.uid, "cc_destination": dest,
            "cc_wa_link_preview": link_preview,
            "cc_quote_id": parent.id or False, "cc_state": "pending", self._mention_field: mentions,
        })
        if content:
            msg._cc_attach(content)
        ch.sudo().cc_latest_id = msg
        self._schedule(msg)

    def _check_action_key(self, uid, key):
        """Adapters sharing their request namespace with other actions check it here."""


class Adapter(models.AbstractModel):
    _inherit = "cc.whatsapp.adapter"

    def _schedule(self, msg):
        registry, model, cid, mid = self.env.registry, self._name, self.id, msg.id
        self.env.cr.postcommit.add(lambda: _dispatch(registry, model, cid, mid))

    def _destination(self, ch):
        keys = self._addresses(ch)
        if not keys or self._blocked(keys):
            return False
        if ch.cc_is_group and not self._group_policy(keys, reply=True):
            return False
        if not ch.cc_is_group and not keys[0].startswith((self._prefix() + "pn:", self._prefix() + "lid:")):
            return False
        return keys[0][len(self._prefix()):]

    def _cc_text_destination(self, ch):
        return self._destination(ch)

    def _cc_send_link(self, box, ch, value, card):
        return self._cc_send(box, ch, value, link_preview=True)

    def _quoted(self, parent, ch):
        if not parent:
            return None
        if (ch.cc_is_group or parent.cc_wa_poll or parent.cc_channel_id != ch
                or parent.cc_connection_id != self.connection_id
                or not parent.cc_external_id or parent.cc_revoked or parent.cc_expired or parent.cc_media_kind
                or parent.cc_state not in ("received", "accepted", "sent", "delivered", "read", "played")):
            raise AccessError(_("Citação indisponível nesta conexão."))
        return dict(ref=parent.cc_external_id, text=parent._plain(), direction=parent.cc_direction, owner=self.owner)

    def _prepare_delivery(self, ch, value, parent, content):
        dest = self._destination(ch)
        if not dest or dest != value.get("destination"):
            raise AccessError(_("Confira o destino e a conexão da caixa."))
        quoted = self._quoted(parent, ch)
        try:
            self._protocol.validate(value["text"], quoted, content and content["kind"], grouped=ch.cc_is_group)
        except Invalid:
            raise ValidationError(_("Combinação de mídia, citação e legenda indisponível.")) from None
        return dest

    def _eligible_message(self, msg):
        ch, sender = msg.cc_channel_id, msg.cc_sender_id
        return (msg.cc_connection_id == self.connection_id and msg.cc_generation == self.generation
                and self._can_send() and self.box_id.active and ch.cc_box_id == self.box_id
                and ch.cc_episode_id and ch.cc_episode_id == msg.cc_episode_id
                and sender and msg.author_id == sender.partner_id
                and sender in ch._cc_active(self.box_id._eligible())
                and msg.cc_direction == "out" and not msg.cc_revoked and not msg.cc_expired
                and msg.cc_destination and msg.cc_destination == self._destination(ch))

    def _fail(self, msg):
        if msg.cc_connection_id == self.connection_id and msg.cc_state == "pending" and not msg.cc_external_id:
            msg.cc_state = "failed"
            self.box_id._notify_agents()

    def _reserve(self, msg):
        if not self.env.su or msg.cc_state != "pending" or msg.cc_external_id:
            return False
        try:
            self.box_id.with_user(msg.cc_sender_id)._lock_team_access()
        except AccessError:
            self._fail(msg)
            return False
        if msg.cc_channel_id.cc_is_group and not self._group_policy(
                self._addresses(msg.cc_channel_id), reply=True, lock=True):
            self._fail(msg)
            return False
        msg.cc_channel_id._cc_lock(change=True)
        if not self._eligible_message(msg) or not msg._cc_document_valid(msg.cc_sender_id):
            self._fail(msg)
            return False
        try:
            quoted = self._quoted(msg.cc_quote_id, msg.cc_channel_id)
        except AccessError:
            self._fail(msg)
            return False
        media = None
        if msg.cc_media_kind:
            file = msg._cc_file()
            raw = file.raw if file else None
            if (not raw or msg.cc_media_expired or msg.cc_media_state != "ready"
                    or hashlib.sha1(raw).hexdigest() != file.checksum):
                self._fail(msg)
                return False
            media = dict(kind=msg.cc_media_kind, mime=file.mimetype, name=file.name,
                         base64=base64.b64encode(raw).decode("ascii"))
        reserved = "3EB0" + secrets.token_hex(9).upper() if self._reserve_id else False
        msg.write(dict(cc_state="uncertain", cc_external_id=reserved))
        self.box_id._notify_agents()
        return msg.cc_destination, msg._plain(), quoted, media, reserved

    def _confirm(self, msg, native, wire_text=None):
        if (not self.env.su or not native or msg.cc_connection_id != self.connection_id
                or msg.cc_revoked or msg.cc_expired or msg.cc_state != "uncertain"
                or (msg.cc_external_id and msg.cc_external_id != native)):
            return
        ch = msg.cc_channel_id
        ch._cc_lock(change=True)
        if not msg.cc_external_id:
            echo = self.env["mail.message"].search([
                ("cc_channel_id", "=", ch.id), ("cc_direction", "=", "out"),
                ("cc_external_id", "=", native),
            ], limit=1)
            if echo:
                # Merge only a verified native ID on the same connection. Preserve the original
                # private file and the operator's durable intent, including the client key.
                if (echo.cc_connection_id != self.connection_id or echo.cc_sender_id or echo.cc_revoked
                        or echo.cc_expired or echo.cc_edited_at or echo._plain() != (wire_text or msg._plain())
                        or echo.cc_media_kind != msg.cc_media_kind):
                    return
                if ch.cc_latest_id == echo:
                    ch.cc_latest_id = msg
                self.env["mail.message"].search([
                    ("cc_channel_id", "=", ch.id), ("cc_quote_id", "=", echo.id),
                ]).write({"cc_quote_id": msg.id})
                if echo.cc_media_kind:
                    echo._cc_revoke_file()
                msg._cc_progress(echo.cc_state)
                echo.unlink()
            msg.cc_external_id = native
        msg._cc_progress("accepted")
        if not ch.cc_is_group:
            self._early(msg, self._addresses(ch))
