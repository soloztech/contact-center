# License AGPL-3.0-or-later
"""Shared poll and direct reaction mechanics for the optional WhatsApp transports."""
import re
from datetime import timedelta

from psycopg2.errors import SerializationFailure

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.addons.contact_center.media import DOWNLOAD_MIME, MAX_SEND
from odoo.exceptions import AccessError, ValidationError

from .delivery import TRANSPORT_ERRORS
from .wire import Invalid, ref


EMOJIS = ("", "👍", "❤️", "😂", "😮", "😢", "🙏", "👏", "🎉", "🔥", "👎", "😍", "✅")
WAIT = timedelta(minutes=2)


def reaction_message(item, reaction, target, own):
    emoji = reaction.get("text")
    stamp = reaction.get("senderTimestampMs", reaction.get("senderTimestampMS"))
    if isinstance(stamp, dict):
        high, low = stamp.get("high"), stamp.get("low")
        if type(high) is not int or type(low) is not int or not -(1 << 31) <= low < (1 << 31):
            raise Invalid()
        stamp = (high << 32) | (low & 0xffffffff)
    if isinstance(stamp, str) and stamp.isascii() and stamp.isdigit() and len(stamp) <= 14:
        stamp = int(stamp)
    if (type(own) is not bool or type(stamp) is not int or not 0 < stamp < 10**13
            or not isinstance(emoji, str) or len(emoji) > 16 or "\x00" in emoji):
        return
    return dict(item, action="react", ref=ref(target), target="out" if own else "in",
                emoji=emoji, stamp=stamp)


def _valid_poll(title, options, limit):
    def valid(s, maximum):
        return isinstance(s, str) and s.strip() and len(s) <= maximum and "\x00" not in s
    return (valid(title, 255) and isinstance(options, list) and 2 <= len(options) <= limit
            and all(valid(s, 100) for s in options)
            and len({s.strip().casefold() for s in options}) == len(options))


def poll_message(message, item):
    card = message.get("pollCreationMessageV3") or message.get("pollCreationMessage")
    if not card:
        return
    title = card.get("name")
    options = [option.get("optionName") for option in card.get("options", [])]
    if not _valid_poll(title, options, 12):
        return
    multiple = card.get("selectableOptionsCount", 1 if "pollCreationMessageV3" in message else 0) != 1
    poll = dict(kind="poll", title=title, options=options, multiple=multiple)
    return dict(item, action="message", text=title, poll=poll, media=False, quote=False)


def _usable(msg, link):
    return bool(msg and msg.cc_connection_id == link and msg.cc_external_id
                and not msg.cc_revoked and not msg.cc_expired and msg.cc_direction in ("in", "out")
                and msg.cc_state in ("received", "accepted", "sent", "delivered", "read", "played"))


class Message(models.Model):
    _inherit = "mail.message"

    cc_wa_poll = fields.Json(copy=False, groups="base.group_system", prefetch=False)
    cc_wa_reactions = fields.Json(copy=False, groups="base.group_system", prefetch=False)

    def _cc_expire_content(self, media_only=False):
        targets = super()._cc_expire_content(media_only=media_only)
        if targets and not media_only:
            targets._wa_clear_actions()
        return targets

    def _wa_clear_actions(self):
        self.read(["cc_wa_poll", "cc_wa_reactions", "cc_wa_mention_keys"])
        data = self.filtered(lambda msg: msg.cc_wa_poll or msg.cc_wa_reactions or msg.cc_wa_mention_keys)
        if data:
            data.write(dict(cc_wa_poll=False, cc_wa_reactions=False, cc_wa_mention_keys=False))
        self.env["cc.whatsapp.reaction"].search([("message_id", "in", self.ids)]).unlink()

    def _wa_react(self, actor, stamp, emoji):
        # Only two authors in a direct conversation. Keep a timestamp for removals too.
        reactions = self.cc_wa_reactions or {}
        previous, value = reactions.get(actor, (0, ""))
        if stamp < previous or (stamp == previous and (not value or emoji)):
            return
        self.cc_wa_reactions = {**reactions, actor: [stamp, emoji]}
        self.cc_channel_id.cc_box_id._notify_agents()


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _wa_action_rows(self, rows):
        messages = self.env["mail.message"].sudo().browse([row["id"] for row in rows])
        registry = self.env["cc.connection"]._provider_models()
        providers = {key for key, model in registry.items() if getattr(self.env[model], "_cc_whatsapp", False)}
        links = messages.cc_connection_id.filtered(lambda link: link.provider in providers)
        if not links:
            return
        owned = messages.filtered(lambda msg: msg.cc_connection_id in links)
        owned.read(["cc_wa_poll", "cc_wa_reactions", "cc_snapshot_id"], load=None)
        active = links.filtered("outbound")
        conn = active and active.box_id._live_adapter()
        latest = {}
        now = fields.Datetime.now()
        for intent in self.env["cc.whatsapp.reaction"].sudo().search([
            ("message_id", "in", owned.ids), ("user_id", "=", self.env.uid),
        ], order="id desc"):
            latest.setdefault(intent.message_id.id, intent._status(now))
        ch = owned.cc_channel_id
        enabled = bool(conn and conn.connection_id == active and conn._destination(ch))
        caps = conn._cc_capabilities() if enabled else ()
        for msg, row in zip(messages, rows):
            if msg.cc_connection_id not in links or msg.cc_revoked or msg.cc_expired:
                continue
            if msg.cc_wa_poll:
                poll = msg.cc_wa_poll
                row["quotable"] = False
                row["poll"] = dict(options=[dict(name=n, votes="") for n in poll["options"]],
                                   multiple=poll["multiple"], selected=[], can_vote=False, untracked=True)
            if enabled and _usable(msg, active):
                row["forwardable"] = "forward" in caps and conn._can_copy(msg, ch)
                row["can_react"] = not ch.cc_is_group and "react" in caps
                row["quotable"] = ("reply" in caps and not ch.cc_is_group
                                  and not msg.cc_wa_poll and not msg.cc_media_kind)
            row["action_status"] = latest.get(msg.id)
            reactions = {}
            for author, (_stamp, emoji) in (msg.cc_wa_reactions or {}).items():
                if emoji:
                    entry = reactions.setdefault(emoji, dict(emoji=emoji, authors=[], mine=False))
                    entry["mine"] |= author == "out"
                    entry["authors"].append(_("Esta conta") if author == "out" else ch.cc_guest_id.name)
            row["reactions"] = list(reactions.values())


class Adapter(models.AbstractModel):
    _inherit = "cc.whatsapp.adapter"

    def _revoke(self, msg):
        super()._revoke(msg)
        msg._wa_clear_actions()

    def _event(self, item):
        if item["action"] != "react":
            msg = super()._event(item)
            if (msg and item.get("poll") and not msg.cc_wa_poll and not msg.cc_revoked
                    and not msg.cc_expired and not msg.cc_sender_id and msg.cc_connection_id == self.connection_id):
                msg.cc_wa_poll = item["poll"]
            return msg
        if not self.env.su or not self.enabled or not self.box_id.active:
            raise PermissionError()
        if item["peer"].startswith("group:"):
            return
        keys = [self._prefix() + key for key in [item["peer"], *item.get("aliases", ())]]
        ch = self.env["cc.alias"].search([("box_id", "=", self.box_id.id), ("key", "in", keys)]).channel_id
        if len(ch) != 1 or ch.cc_is_group or self._blocked(keys):
            return
        ch._cc_lock(change=True)
        msg = self.env["mail.message"].search([
            ("cc_channel_id", "=", ch.id), ("cc_connection_id", "=", self.connection_id.id),
            ("cc_external_id", "=", item["ref"]), ("cc_direction", "=", item["target"]),
        ], limit=2)
        if len(msg) == 1 and _usable(msg, self.connection_id):
            msg._wa_react(item["direction"], item["stamp"], item["emoji"])

    def _cc_forwardable(self, msg, source):
        return bool(self._destination(source) and self._can_copy(msg.sudo(), source))

    def _can_copy(self, msg, source):
        if (not _usable(msg, self.connection_id) or msg.cc_channel_id != source
                or msg.cc_snapshot_id or msg.cc_wa_poll):
            return False
        if not msg.cc_media_kind:
            return True
        file = msg._cc_file() if msg.cc_media_state == "ready" else False
        kind = "file" if msg.cc_media_kind == "pdf" else msg.cc_media_kind
        if not file or file.file_size > MAX_SEND or file.mimetype == DOWNLOAD_MIME or kind not in self._protocol.CAPS:
            return False
        try:
            self._protocol.validate(msg._cc_text(), None, msg.cc_media_kind)
        except Invalid:
            return False
        return True

    def _cc_send_interactive(self, panel, channel_id, destination, key, data):
        ch = panel._checked(channel_id).sudo()
        ch._cc_lock(change=True)
        title, options, multiple = data.get("title"), data.get("options"), data.get("multiple", False)
        caps = self._cc_capabilities()
        if (not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key)
                or data.get("kind") != "poll" or "poll" not in caps or ("poll_group" in caps and not ch.cc_is_group)
                or data.keys() - {"kind", "title", "options", "description", "multiple"} or data.get("description")
                or not _valid_poll(title, options, 10) or type(multiple) is not bool
                or (multiple and "poll_multiple" not in caps)):
            raise ValidationError(_("Confira a pergunta e informe de 2 a 10 opções distintas."))
        if ch.cc_box_id != self.box_id or not destination or destination != self._destination(ch):
            raise AccessError(_("Confira a conexão e o destino da enquete."))
        poll = dict(kind="poll", title=title, options=options, multiple=multiple)
        prior = self.env["mail.message"].sudo().search([
            ("cc_sender_id", "=", panel.env.uid), ("cc_send_key", "=", key),
        ], limit=1)
        if prior and prior.cc_wa_poll != poll:
            raise ValidationError(_("Identificador de envio já utilizado."))
        panel.perform(ch.id, "send", dict(text=title, key=key, destination=destination, provider=self._provider))
        if prior:
            return prior.cc_state
        msg = ch.cc_latest_id
        if msg.cc_send_key != key or msg.cc_connection_id != self.connection_id:
            raise ValidationError(_("Não foi possível reservar a enquete."))
        msg.cc_wa_poll = poll
        return "pending"

    def _reserve(self, msg):
        args = super()._reserve(msg)
        if args and msg.cc_wa_poll:
            destination, text, _quote, _file, reserved = args
            return destination, text, None, msg.cc_wa_poll, reserved
        return args

    def _cc_message_action(self, panel, channel_id, message_id, action, value, key, expected):
        if (action != "react" or value not in EMOJIS or not isinstance(key, str)
                or not re.fullmatch("[0-9a-f]{32}", key) or type(message_id) is not int):
            raise ValidationError(_("Reação inválida."))
        ch = panel._checked(channel_id).sudo()
        ch._cc_lock(change=True)
        msg = self.env["mail.message"].sudo().search([
            ("id", "=", message_id), ("cc_channel_id", "=", ch.id),
        ], limit=1)
        uid, now = panel.env.uid, fields.Datetime.now()
        destination = self._reaction_destination(msg, uid)
        if not destination:
            raise AccessError(_("Reação indisponível para esta conversa."))
        Intent = self.env["cc.whatsapp.reaction"].sudo()
        prior = Intent.search([("user_id", "=", uid), ("request_key", "=", key)], limit=1)
        if prior:
            if prior.message_id != msg or (prior.emoji or "") != value or prior.generation != self.generation:
                raise ValidationError(_("Identificador de reação já utilizado."))
            return prior._status(now) or "confirmed"
        if Intent.search_count([("message_id", "=", msg.id), ("state", "in", ("pending", "unknown")),
                                ("create_date", ">=", now - WAIT)]):
            raise ValidationError(_("Confira a reação em andamento antes de repetir."))
        item = Intent.create(dict(message_id=msg.id, user_id=uid, request_key=key, emoji=value,
                                  generation=self.generation, destination=destination, episode_id=ch.cc_episode_id.id))
        item._schedule()
        return "pending"

    def _reaction_destination(self, msg, uid):
        if not _usable(msg, self.connection_id) or "react" not in self._cc_capabilities():
            return False
        ch = msg.cc_channel_id
        return (not ch.cc_is_group and ch.cc_box_id == self.box_id and self.box_id.active
                and ch.cc_episode_id and uid in ch._cc_active(self.box_id._eligible()).ids
                and self._destination(ch))


class Reaction(models.Model):
    """Durable intent. A fresh transaction reserves the single POST after account verification."""
    _name = "cc.whatsapp.reaction"
    _description = "WhatsApp reaction request"
    _rec_name = "message_id"

    message_id = fields.Many2one("mail.message", required=True, index=True, ondelete="cascade")
    episode_id = fields.Many2one("cc.episode", required=True, ondelete="cascade")
    user_id = fields.Many2one("res.users", required=True, ondelete="cascade")
    generation = fields.Char(required=True)
    destination = fields.Char(required=True)
    request_key = fields.Char(required=True)
    emoji = fields.Char()
    state = fields.Char(required=True, default="pending")
    _sql_constraints = [("request", "unique(user_id,request_key)", "Repeated reaction request.")]

    def _status(self, now):
        if self.state == "pending" and now - self.create_date > WAIT:
            return "unknown"
        return self.state if self.state != "confirmed" else False

    def _schedule(self):
        registry, rid = self.env.registry, self.id
        self.env.cr.postcommit.add(lambda: _dispatch(registry, rid))

    def _route(self):
        msg = self.message_id
        route = msg.cc_channel_id.cc_box_id._live_adapter()
        if (route and getattr(route, "_cc_whatsapp", False) and route.generation == self.generation
                and msg.cc_channel_id.cc_episode_id == self.episode_id
                and route._reaction_destination(msg, self.user_id.id) == self.destination):
            return route

    def _reserve(self):
        if not self.env.su or self.state != "pending":
            return
        msg = self.message_id
        ch = msg.cc_channel_id
        try:
            ch.cc_box_id.with_user(self.user_id)._lock_team_access()
            ch._cc_lock(change=True)
            route = self._route()
            if route:
                # Refuse a concurrent deactivation even under REPEATABLE READ.
                route.flush_recordset(["generation", "enabled", "allow_send"])
                self.env.cr.execute("SELECT id FROM " + route._table +
                                    " WHERE id=%s AND generation=%s AND enabled AND allow_send FOR SHARE",
                                    [route.id, self.generation])
                if not self.env.cr.fetchone():
                    route = False
        except AccessError:
            route = False
        if not route or self._status(fields.Datetime.now()) != "pending":
            self.state = "failed"
            ch.cc_box_id._notify_agents()
            return
        self.state = "unknown"
        ch.cc_box_id._notify_agents()
        return (self.destination, msg.cc_external_id, msg.cc_direction == "out", self.emoji or "")


def _dispatch(registry, rid):
    def load(cr):
        return api.Environment(cr, SUPERUSER_ID, {})["cc.whatsapp.reaction"].browse(rid).exists()

    try:
        with registry.cursor() as cr:
            item = load(cr)
            if not item or item.state != "pending":
                return
            route = item._route()
            if not route:
                item.state = "failed"
                item.message_id.cc_channel_id.cc_box_id._notify_agents()
                return
            call, protocol = route._client(), route._protocol
            session, owner, instance = route.session, route.owner, route.instance_id
        protocol.verify(call, session, owner, instance_id=instance)
    except TRANSPORT_ERRORS:
        with registry.cursor() as cr:
            item = load(cr)
            if item and item.state == "pending":
                item.state = "failed"
                item.message_id.cc_channel_id.cc_box_id._notify_agents()
        return
    for attempt in range(2):
        try:
            with registry.cursor() as cr:
                item = load(cr)
                args = item and item._reserve()
                if not args:
                    return
            break
        except SerializationFailure:
            if attempt:
                return
    try:
        stamp = protocol.actions.react(call, session, *args, instance)
    except TRANSPORT_ERRORS:
        return
    # A concurrent echo can win. Only the database confirmation may repeat.
    for attempt in range(2):
        try:
            with registry.cursor() as cr:
                item = load(cr)
                if item and item.state == "unknown":
                    msg = item.message_id
                    msg.cc_channel_id._cc_lock(change=True)
                    if not msg.cc_revoked and not msg.cc_expired:
                        item.state = "confirmed"
                        msg._wa_react("out", stamp, item.emoji or "")
            return
        except SerializationFailure:
            if attempt:
                return
