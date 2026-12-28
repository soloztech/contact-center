# License AGPL-3.0-or-later
"""Apply only authoritative event changes; never retry an uncertain mutation."""

import hashlib
import logging
import os
import re
from datetime import timedelta

from psycopg2.errors import SerializationFailure

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .gows import native, peer_prefix

_logger = logging.getLogger(__name__)
WAIT = timedelta(minutes=2)
EMOJIS = ("", "👍", "❤️", "😂", "😮", "😢", "🙏", "👏", "🎉", "🔥", "👎", "😍", "✅")


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _enabled(conn, ch, peers, uid):
    box = ch.cc_box_id
    return bool(
        conn
        and box.active
        and conn.box_id == box
        and ch.cc_episode_id
        and peers
        and os.getenv("CC_WAHA_ACTIONS_" + conn.route_id.upper()) == "1"
        and conn._can_send()
        and not conn._disputed(peers)
        and uid in ch._cc_active(box._eligible()).ids
        and (not ch.cc_is_group or conn._group_for_channel(ch).mode == "reply")
    )


def _controls(msg, conn, uid, enabled, now):
    valid = bool(
        enabled
        and msg.cc_connection_id == conn.connection_id
        and msg.cc_external_id
        and not msg.cc_revoked
        and msg.cc_direction in ("in", "out")
        and msg.cc_state in ("received", "accepted", "sent", "delivered", "read", "played")
    )
    own = bool(
        valid
        and msg.cc_direction == "out"
        and msg.cc_sender_id.id == uid
        and msg.cc_sender_id.partner_id == msg.author_id
        and msg.cc_generation == conn.generation
        and msg.cc_episode_id == msg.cc_channel_id.cc_episode_id
        and msg.date <= now
    )
    return dict(
        can_react=valid,
        can_edit=own and not msg.cc_interactive and not msg.cc_media_kind and now - msg.date < timedelta(minutes=15),
        can_delete=own and now - msg.date < timedelta(days=2),
    )


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _action_controls(self, rows, messages, conn, peers):
        uid = self.env.uid
        enabled = _enabled(conn, messages.cc_channel_id, peers, uid)
        now = fields.Datetime.now()
        latest = {}
        for item in (
            self.env["cc.waha.action"]
            .sudo()
            .search(
                [
                    ("message_id", "in", messages.ids),
                    ("user_id", "=", uid),
                ],
                order="id desc",
            )
        ):
            latest.setdefault(item.message_id.id, item._status(now))
        for row, msg in zip(rows, messages):
            row.update(_controls(msg, conn, uid, enabled, now), action_status=latest.get(msg.id))

    def _waha_message_action(self, channel_id, message_id, action, value, key, expected=None):
        self = self.with_context({}, allowed_company_ids=self.env.companies.ids)
        if (
            type(message_id) is not int
            or not isinstance(key, str)
            or not re.fullmatch("[0-9a-f]{32}", key)
            or not isinstance(value, str)
            or action not in ("react", "edit", "delete")
            or (action == "react" and value not in EMOJIS)
            or (action == "delete" and value)
        ):
            raise ValidationError(_("Ação inválida."))
        if action == "edit":
            self._validate_text(value)
        ch = self._checked(channel_id).sudo()
        ch._cc_lock(change=True)
        msg = (
            self.env["mail.message"]
            .sudo()
            .search([("id", "=", message_id), ("cc_channel_id", "=", ch.id)], limit=1)
        )
        conn = ch.cc_box_id._connections()
        peers = conn and conn._addresses(ch)
        uid, now = self.env.uid, fields.Datetime.now()
        if not msg or not _enabled(conn, ch, peers, uid):
            raise AccessError(_("Entre na conversa e confira a permissão de envio."))
        Action = self.env["cc.waha.action"].sudo()
        existing = Action.search([("user_id", "=", uid), ("request_key", "=", key)], limit=1)
        if existing:
            if (
                existing.message_id != msg
                or existing.kind != action
                or existing.digest != _digest(value)
            ):
                raise ValidationError(_("Identificador de ação já utilizado."))
            return existing._status(now) or "confirmed"
        if not _controls(msg, conn, uid, True, now)["can_" + action]:
            raise AccessError(_("Ação indisponível para esta mensagem."))
        if action != "react" and expected != msg._cc_text():
            raise ValidationError(_("A mensagem mudou. Confira o conteúdo antes de continuar."))
        # Opening the menu twice issues different request keys. Serialize
        # competing intents under the same channel lock, also across operators.
        if Action.search_count(
            [
                ("message_id", "=", msg.id),
                ("kind", "in", ["react"] if action == "react" else ["edit", "delete"]),
                ("state", "in", ["pending", "unknown", "accepted"]),
                ("create_date", ">=", now - WAIT),
            ]
        ):
            raise ValidationError(
                _("Alteração em andamento. Confira a confirmação antes de repetir.")
            )
        if action == "edit" and value == msg._plain():
            raise ValidationError(_("Altere o texto antes de enviar."))
        if ch.cc_is_group and not msg._group_quote():
            raise ValidationError(_("Não foi possível confirmar a autoria no grupo."))
        item = Action.create(
            dict(
                message_id=msg.id,
                user_id=uid,
                connection_id=conn.id,
                episode_id=ch.cc_episode_id.id,
                generation=conn.generation,
                destination=peers[0],
                request_key=key,
                kind=action,
                digest=_digest(value),
                original=_digest(msg._plain()),
            )
        )
        item._schedule(value)
        return "pending"


class Action(models.Model):
    """Durable idempotency receipt. Never keep a second copy of a message."""

    _name = "cc.waha.action"
    _description = "WhatsApp message action"
    _rec_name = "kind"

    message_id = fields.Many2one("mail.message", required=True, index=True, ondelete="cascade")
    connection_id = fields.Many2one("cc.waha.connection", required=True, ondelete="cascade")
    episode_id = fields.Many2one("cc.episode", required=True, ondelete="cascade")
    user_id = fields.Many2one("res.users", required=True, ondelete="cascade")
    generation = fields.Char(required=True)
    destination = fields.Char(required=True)
    request_key = fields.Char(required=True)
    kind = fields.Char(required=True)
    digest = fields.Char(required=True)
    original = fields.Char(required=True)
    state = fields.Selection(
        [(s, s) for s in ("pending", "unknown", "accepted", "confirmed", "failed")],
        required=True,
        default="pending",
    )
    reserved_at = fields.Datetime()
    _sql_constraints = [("request", "unique(user_id,request_key)", "Duplicate action.")]

    def _schedule(self, value):
        if not self.connection_id._defer("action", self.id, {"value": value}, self.user_id.id):
            registry, item_id = self.env.registry, self.id
            self.env.cr.postcommit.add(lambda: _dispatch(registry, item_id, value))

    def _status(self, now):
        if self.state == "confirmed":
            return False
        if self.state in ("pending", "accepted") and now - self.create_date > WAIT:
            return "unknown"
        return self.state

    def _confirm(self, msg, kind, value, stamp):
        # An echo may arrive before the HTTP response. Only a corresponding
        # change from this account can resolve an outstanding attempt.
        candidates = self.search(
            [
                ("message_id", "=", msg.id),
                ("kind", "=", kind),
                ("state", "in", ("unknown", "accepted")),
                ("digest", "=", _digest(value)),
                ("reserved_at", "<=", stamp),
            ],
            order="id desc",
            limit=1,
        )
        if candidates:
            candidates.state = "confirmed"

    def _reserve(self, client, value):
        self.ensure_one()
        msg, conn = self.message_id, self.connection_id
        ch = msg.cc_channel_id
        ch._cc_lock(change=True)
        if self.state != "pending":
            return
        now, uid = fields.Datetime.now(), self.user_id.id
        peers = conn._addresses(ch)
        if not (
            now - self.create_date <= WAIT
            and conn.generation == self.generation
            and ch.cc_episode_id == self.episode_id
            and self.destination in peers
            and _enabled(conn, ch, peers, uid)
            and _controls(msg, conn, uid, True, now)["can_" + self.kind]
            and self.original == _digest(msg._plain())
            and self.digest == _digest(value)
            and conn._client() == client
        ):
            return
        kind, number = self.destination[len(peer_prefix(conn.owner)) :].split(":")
        chat = number + {"pn": "@c.us", "lid": "@lid", "group": "@g.us"}[kind]
        target = "{}_{}_{}".format(
            str(msg.cc_direction == "out").lower(), chat, native(msg.cc_external_id)
        )
        if ch.cc_is_group:
            participant = msg._group_quote()
            if not participant:
                return
            target += "_" + participant
        self.write({"state": "unknown", "reserved_at": now})
        return self.kind, chat, target, value


def _dispatch(registry, item_id, value):
    def record(cr):
        return api.Environment(cr, SUPERUSER_ID, {})["cc.waha.action"].browse(item_id).exists()

    state = "failed"
    try:
        with registry.cursor() as cr:
            item = record(cr)
            if not item or item.state != "pending":
                return
            if item.generation != item.connection_id.generation:
                return
            client = item.connection_id._client()
        client.verify()
        with registry.cursor() as cr:
            item = record(cr)
            packet = item and item._reserve(client, value)
        if not packet:
            return
        state = "unknown"
        result = client.message_action(*packet)
        state = "confirmed" if packet[0] in ("list", "event", "link") else "accepted"
    except Exception as error:
        _logger.warning("Message action %s interrupted (%s)", item_id, type(error).__name__)
    finally:
        # An echo or ACK may have changed the channel during the HTTP call.
        # Retry only this local transaction, never the provider operation.
        for attempt in range(3):
            try:
                with registry.cursor() as cr:
                    item = record(cr)
                    if item and (item.state, state) in (
                        ("pending", "failed"), ("unknown", "accepted"), ("unknown", "confirmed")
                    ):
                        if state == "confirmed" and (
                            item.connection_id._client() != client
                            or not item._record_outgoing(result, value)
                        ):
                            break
                        item.state = state
                        item.connection_id.box_id._notify_agents()
                break
            except Exception as error:
                if isinstance(error, SerializationFailure) and attempt < 2:
                    continue
                _logger.warning("Action %s status unavailable (%s)", item_id, type(error).__name__)
                break
