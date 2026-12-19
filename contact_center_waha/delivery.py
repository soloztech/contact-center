# License AGPL-3.0-or-later
import base64
import hashlib
import logging
import re
from html import unescape

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.addons.contact_center.inbox import CHANNEL, AddressConflict
from odoo.addons.contact_center.media import MAX_SEND, prepare_file
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools import html2plaintext

from .gows import group_key, peer_prefix
from .transport import Unconfirmed

_logger = logging.getLogger(__name__)
FINAL_STATES = ("delivered", "read", "played", "failed")


class Inbox(models.Model):
    _inherit = "cc.inbox"

    waha_connection_ids = fields.One2many(
        "cc.waha.connection", "box_id", groups="contact_center_waha.group_waha"
    )

    @api.depends(
        "active",
        "waha_connection_ids.session",
        "waha_connection_ids.enabled",
        "waha_connection_ids.allow_send",
    )
    @api.depends_context("uid", "lang")
    def _compute_delivery_notice(self):
        super()._compute_delivery_notice()
        show_session = self.env.user.has_group("contact_center_waha.group_waha")
        for box in self:
            conn = box.sudo().waha_connection_ids
            if not conn or not box.active:
                continue
            # Show the configured mode, not an unverified online status.
            label = "WAHA · %s" % conn.session if show_session else "WAHA"
            if not conn.enabled:
                mode = _("Conexão desativada. Recepção e envio bloqueados.")
            elif conn._can_send():
                mode = _("Recepção e envio real habilitados. As respostas vão para o WhatsApp.")
            else:
                mode = _("Recepção habilitada. Envio bloqueado. Apenas notas internas.")
            box.delivery_notice = f"{label} — {mode}"

    def _contact_phone(self, ch):
        conn = ch.cc_box_id._connections()
        if not conn:
            return super()._contact_phone(ch)
        keys = conn._addresses(ch)
        prefix = peer_prefix(conn.owner) + "pn:"
        numbers = {key[len(prefix) :] for key in keys if key.startswith(prefix)}
        if len(numbers) == 1 and not conn._disputed(keys):
            number = numbers.pop()
            if re.fullmatch("[1-9][0-9]{7,14}", number):
                return "+" + number
        return ""

    def _connections(self):
        return self.env["cc.waha.connection"].sudo().search([("box_id", "in", self.ids)])

    def _delivery_modes(self):
        modes = super()._delivery_modes()
        for conn in self._connections():
            modes[conn.box_id.id] = "live" if conn._can_send() else "observe"
        return modes

    @api.model
    def get_panel(self, focus_id=False, filters=None, offset=0, draft_ids=None):
        data = super().get_panel(focus_id, filters, offset, draft_ids)
        rows = {r["id"]: r for r in data["conversations"]}
        if data["focus"]:
            rows[data["focus"]["id"]] = data["focus"]
        live = self.browse([b["id"] for b in data["boxes"] if b["mode"] == "live"])
        prefixes = {c.box_id.id: peer_prefix(c.owner) for c in live._connections()}
        for box in data["boxes"]:
            if box["mode"] != "simulation":
                box["service"] = "WhatsApp"
            box["can_start"] = box["id"] in prefixes
        if not rows:
            return data
        group_rows = {k: r for k, r in rows.items() if r["kind"] == "group"}
        if group_rows:
            groups = (
                self.env["cc.waha.group"]
                .sudo()
                .search(
                    [
                        (
                            "connection_id.box_id",
                            "in",
                            list({r["box_id"] for r in group_rows.values()}),
                        )
                    ]
                )
            )
            policies = {
                (
                    g.connection_id.box_id.id,
                    peer_prefix(g.connection_id.owner) + group_key(g.jid),
                ): g.mode
                for g in groups
            }
            for r in group_rows.values():
                r.update(group_mode="off", read_only=True)
            for a in self.env["cc.alias"].sudo().search([("channel_id", "in", list(group_rows))]):
                r = group_rows[a.channel_id.id]
                mode = policies.get((r["box_id"], a.key), "off")
                r.update(group_mode=mode, read_only=mode != "reply" or r["box_id"] not in prefixes)
        if not live:
            return data
        blocked = self.env["cc.address.review"]._blocked_keys(live)
        aliases = (
            self.env["cc.alias"]
            .sudo()
            .search([("channel_id", "in", list(rows)), ("box_id", "in", live.ids)], order="id")
        )
        for alias in aliases:
            bid = alias.box_id.id
            prefix = prefixes[bid]
            if alias.key.startswith(prefix):
                row = rows[alias.channel_id.id]
                peer = alias.key[len(prefix) :]
                row.setdefault("destination", peer)
                row.setdefault("destination_label", "+" + peer[3:] if peer.startswith("pn:") else peer)
                if (bid, alias.key) in blocked:
                    row["blocked"] = True
        return data

    @api.model
    def start_conversation(self, box_id, phone):
        """Open a direct thread without creating or dispatching any message."""
        self = self.with_context({}, allowed_company_ids=self.env.companies.ids)
        box = self._authorized().filtered(lambda b: b.id == box_id)
        if not box or self.env.user not in box._eligible():
            raise AccessError(_("Caixa não autorizada."))
        conn = box._connections()
        if not conn or not conn._can_send():
            raise AccessError(_("O envio não está habilitado nesta caixa."))
        if not isinstance(phone, str) or len(phone) > 40:
            raise ValidationError(_("Telefone inválido."))
        number = re.sub(r"[ ().-]", "", phone.strip()).removeprefix("+")
        if not re.fullmatch("[1-9][0-9]{7,14}", number):
            raise ValidationError(_("Informe o telefone com código do país e DDD."))
        try:
            addresses = conn._client().lookup(number)
        except (Unconfirmed, AttributeError, KeyError, TypeError, ValueError):
            raise UserError(
                _("Número não confirmado. Confira o DDI, o DDD, o número e a permissão da caixa.")
            ) from None
        conn._check_lookup_access()
        keys = {peer_prefix(conn.owner) + key for key in addresses}
        if conn._disputed(keys):
            return {"blocked": True}
        try:
            ch, keys, learned = box.sudo()._resolve(keys, conn._unbound)
        except AddressConflict:
            # Commit the restricted review, never the contradictory link.
            return {"blocked": True}
        if conn._disputed(keys):
            return {"blocked": True}
        if not ch:
            ch = box.sudo()._new_channel("+" + number, keys)
        elif learned:
            conn._reconcile(ch, conn._updates(keys))
            conn._quotes(ch, False, False, keys, True)
        if not ch.cc_episode_id:
            ch.cc_episode_id = self.env["cc.episode"].sudo().create({"channel_id": ch.id})
        ch._cc_join(self.env.uid)
        self.env["cc.preference"].sudo().search(
            [("user_id", "=", self.env.uid), ("channel_id", "=", ch.id), ("archived", "=", True)]
        ).write({"archived": False})
        box._notify_agents()
        return {"id": ch.id}

    @api.model
    def forward_message(self, channel_id, message_id, text, file_id, target, key):
        """Copy one authorized message. Never accept a file, URL or author from the caller."""
        if (
            not isinstance(target, dict)
            or not isinstance(target.get("destination"), str)
            or any(type(i) is not int or i <= 0 for i in (channel_id, message_id, target.get("id")))
        ):
            raise ValidationError(_("Seleção inválida."))
        self = self.with_context({}, allowed_company_ids=[self.env.company.id])
        source = self._checked(channel_id)
        dest = self._checked(target["id"])
        if dest == source or not target.get("destination") or dest.cc_box_id.id != target.get("box_id"):
            raise UserError(_("Confira a conversa de destino."))
        # Serialize with revocation/transfer, also for two opposite forwards.
        for ch in (source | dest).sorted("id"):
            ch._cc_lock()
        box = source.cc_box_id
        conn = box._connections()
        addresses = conn._addresses(source) if conn else []
        if (
            self.env.user not in source._cc_active(box._eligible())
            or self.env.user not in dest._cc_active(dest.cc_box_id._eligible())
            or not conn
            or not conn._can_send()
            or not addresses
            or conn._disputed(addresses)
            or (source.cc_is_group and conn._group_for_channel(source).mode != "reply")
        ):
            raise AccessError(_("Você não pode encaminhar desta conversa."))
        msg = self.env["mail.message"].search(
            [("id", "=", message_id), ("cc_channel_id", "=", source.id)], limit=1
        )
        if not msg or not msg._cc_controls().get("forwardable"):
            raise AccessError(_("Mensagem indisponível para encaminhamento."))
        content = html2plaintext(msg.body or "")
        file = msg._cc_file()
        if content != text or file.id != file_id or bool(msg.cc_media_kind) != bool(file):
            raise UserError(_("A mensagem mudou. Confira novamente antes de encaminhar."))
        partner = self._linked_contacts(dest).get(dest.id)
        if (
            target.get("group") != bool(dest.cc_is_group)
            or target.get("name") != (partner.name if partner else dest.name)
            or target.get("box") != dest.cc_box_id.name
        ):
            raise UserError(_("O destino mudou. Confira novamente."))
        value = dict(text=content, key=key, destination=target["destination"])
        if file:
            file.check("read")
            value["upload"] = dict(name=file.name, raw=file.raw, voice=msg.cc_media_kind == "voice")
        # Same participant check, address pinning, idempotency and postcommit as Send.
        return self.perform(dest.id, "send", value)

    def _send_text(self, ch, value):
        conn = self._connections()
        if not conn:
            return super()._send_text(ch, value)
        if not conn._can_send() or not isinstance(value, dict):
            raise UserError(_("Delivery mode changed or disabled. Refresh the inbox."))
        if ch.cc_is_group and conn._group_for_channel(ch).mode != "reply":
            raise AccessError(_("Este grupo não está autorizado para respostas."))
        text, key = value.get("text"), value.get("key")
        upload = value.get("upload")
        content = None
        if upload is not None:
            if (
                not isinstance(upload, dict)
                or not isinstance(upload.get("raw"), bytes)
                or not isinstance(upload.get("name"), str)
                or not isinstance(text, str)
            ):
                raise ValidationError(_("Arquivo inválido."))
            content = prepare_file(upload["raw"], upload["name"], voice=upload.get("voice") is True)
            if len(text) > 1024 or "\x00" in text or (text and content["kind"] == "voice"):
                raise ValidationError(_("Legenda de até 1.024 caracteres. Voz não admite legenda."))
        else:
            self._validate_text(text)
        if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key):
            raise ValidationError(_("Invalid request identifier."))
        Msg = self.env["mail.message"].sudo()
        previous = Msg.search(
            [("cc_sender_id", "=", self.env.uid), ("cc_send_key", "=", key)], limit=1
        )
        reply = value.get("reply_to") or False
        if previous:
            if (
                previous.cc_channel_id.id != ch.id
                or previous.cc_quote_id.id != reply
                or previous._plain() != text
                or previous.cc_media_kind != (content["kind"] if content else False)
                or (
                    content
                    and (
                        previous._cc_file().name != content["name"]
                        or previous._cc_file().checksum != hashlib.sha1(content["raw"]).hexdigest()
                    )
                )
            ):
                raise ValidationError(_("Request identifier already used."))
            return
        if reply:
            parent = Msg.search(
                [
                    ("id", "=", int(reply)),
                    ("cc_channel_id", "=", ch.id),
                    ("cc_external_id", "!=", False),
                    ("cc_revoked", "=", False),
                    ("cc_direction", "!=", "note"),
                ],
                limit=1,
            )
            if not parent or parent.cc_state in ("pending", "uncertain", "failed"):
                raise AccessError(_("This message cannot be quoted."))
            if ch.cc_is_group and not parent._group_quote():
                raise UserError(_("Não é possível confirmar o autor da citação."))
            reply = parent.id
        addresses = conn._addresses(ch)
        if not addresses or conn._disputed(addresses):
            raise UserError(_("Destination missing or under review. Only notes are available."))
        prefix = peer_prefix(conn.owner)
        destination = addresses[0]
        if value.get("destination", destination[len(prefix) :]) != destination[len(prefix) :]:
            raise UserError(_("Destination changed. Refresh the inbox."))
        msg = ch.sudo()._cc_add(text, "out", self.env.user.partner_id.id)
        msg.write(
            {
                "cc_sender_id": self.env.uid,
                "cc_state": "pending",
                "cc_waha_id": conn.id,
                "cc_destination": destination,
                "cc_send_key": key,
                "cc_generation": conn.generation,
                "cc_quote_id": reply or False,
            }
        )
        if msg._plain() != text:
            raise ValidationError(_("Cannot send modified text. Check the message formatting."))
        if content:
            msg._cc_attach(content)
        ch.sudo().cc_latest_id = msg
        msg._after_commit()

    def _delivery_action(self, ch, action, message_id):
        msg = (
            self.env["mail.message"]
            .sudo()
            .search([("cc_channel_id", "=", ch.id), ("id", "=", message_id)], limit=1)
        )
        check = action == "check"
        if not msg or msg.cc_sender_id.id != self.env.uid or not msg._allowed(check, refresh=True):
            raise AccessError(_("This operation is not available."))
        # A receipt can reach the server between rendering the button and clicking it.
        # Return to the normal local reload without scheduling a provider request.
        if check and msg.cc_state in FINAL_STATES:
            return
        msg._after_commit(check=check)

    def write(self, vals):
        result = super().write(vals)
        if {"user_ids", "active"} & vals.keys():
            for box in self.sudo():
                self.env["mail.message"].sudo().search(
                    [
                        ("cc_channel_id.cc_box_id", "=", box.id),
                        ("cc_state", "=", "pending"),
                        ("cc_sender_id", "not in", box.user_ids.ids if box.active else []),
                    ]
                ).write({"cc_state": "failed"})
        return result


class Channel(models.Model):
    _inherit = CHANNEL

    def write(self, vals):
        if "cc_episode_id" in vals and not vals["cc_episode_id"] and self.env.su:
            self.env["mail.message"].sudo().search(
                [
                    ("cc_channel_id", "in", self.ids),
                    ("cc_state", "=", "pending"),
                    ("cc_sender_id", "!=", False),
                ]
            ).write({"cc_state": "failed"})
        return super().write(vals)

    def _cc_leave(self, uid):
        super()._cc_leave(uid)
        self.env["mail.message"].sudo().search(
            [
                ("cc_channel_id", "=", self.id),
                ("cc_sender_id", "=", uid),
                ("cc_state", "=", "pending"),
            ]
        ).write({"cc_state": "failed"})


class Message(models.Model):
    _inherit = "mail.message"

    cc_sender_id = fields.Many2one("res.users", copy=False, groups="base.group_system")
    cc_send_key = fields.Char(copy=False, groups="base.group_system")
    cc_waha_id = fields.Many2one(
        "cc.waha.connection", copy=False, groups="base.group_system", ondelete="restrict"
    )
    cc_destination = fields.Char(copy=False, groups="base.group_system")
    cc_generation = fields.Char(copy=False, groups="base.group_system")

    def init(self):
        super().init()
        self.env.cr.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS cc_send_once "
            "ON mail_message(cc_sender_id,cc_send_key) WHERE cc_send_key IS NOT NULL"
        )

        self.env.cr.execute(
            "CREATE INDEX IF NOT EXISTS cc_reserved_echo "
            "ON mail_message(cc_waha_id,cc_external_id) WHERE cc_sender_id IS NOT NULL"
        )

    def _plain(self):
        # Only our own escaped plaintext is outbound, never arbitrary HTML from Discuss.
        body = str(self.body or "")
        return unescape(body[3:-4] if body.startswith("<p>") and body.endswith("</p>") else body)

    def _cc_controls(self):
        msg = self.sudo()
        mine = (
            msg.cc_sender_id.id == self.env.uid
            and not msg.cc_revoked
            and msg.cc_generation == msg.cc_waha_id.generation
        )
        return dict(
            forwardable=bool(
                msg.cc_external_id
                and not msg.cc_revoked
                and msg.cc_direction in ("in", "out")
                and msg.cc_state in ("received", "accepted", "sent", "delivered", "read", "played")
                and (not msg.cc_media_kind or self._forwardable_media())
            ),
            quotable=bool(
                msg.cc_external_id
                and not msg.cc_revoked
                and msg.cc_state not in ("pending", "uncertain", "failed")
            ),
            can_check=bool(mine and msg.cc_state in ("accepted", "uncertain", "unknown", "sent")),
            can_resume=bool(
                mine
                and msg.cc_channel_id.cc_episode_id == msg.cc_episode_id
                and msg.cc_state == "pending"
                and not msg.cc_external_id
                and not msg.cc_quote_id.cc_revoked
            ),
        )

    def _forwardable_media(self):
        if self.cc_media_state != "ready" or self.cc_media_kind == "video":
            return False
        file = self._cc_file()
        return (
            file and file.file_size <= MAX_SEND
            and (self.cc_media_kind == "voice" or file.mimetype != "audio/webm")
        )

    def _group_quote(self):
        """GOWS ultimately quotes by ID. Do not send an ambiguous quote."""
        self.ensure_one()
        ch = self.cc_channel_id
        if (
            self.search_count(
                [("cc_channel_id", "=", ch.id), ("cc_external_id", "=", self.cc_external_id)]
            )
            != 1
        ):
            return False
        if self.cc_direction == "out":
            return ch.cc_box_id._connections().owner
        person = self.env["cc.waha.speaker"].search(
            [("guest_id", "=", self.author_guest_id.id)], limit=1
        )
        if not person:
            return False
        key = (person.lid or person.pn).split("/")[-1]
        kind, num = key.split(":")
        return num + ("@lid" if kind == "lid" else "@c.us")

    def _allowed(self, check, *, refresh=False):
        self.ensure_one()
        if not self.env.su or self.cc_revoked or self.cc_direction != "out":
            return False
        conn = self.cc_waha_id
        ch = self.cc_channel_id
        box = ch.cc_box_id
        author = self.cc_sender_id
        if not (
            conn
            and conn._can_send()
            and conn.generation == self.cc_generation
            and box
            and box.active
            and conn.box_id == box
            and author
            and author.partner_id == self.author_id
            and author in box._eligible()
            and (
                check
                or (
                    ch.cc_episode_id
                    and ch.cc_episode_id == self.cc_episode_id
                    and author in ch._cc_active(author)
                )
            )
        ):
            return False
        if ch.cc_is_group and conn._group_for_channel(ch).mode not in (
            ("receive", "reply") if check else ("reply",)
        ):
            return False
        if check:
            return bool(
                self.cc_external_id
                and (
                    self.cc_state in ("accepted", "uncertain", "unknown", "sent")
                    or (refresh and self.cc_state in FINAL_STATES)
                )
            )
        return (
            self.cc_state == "pending"
            and self.cc_destination
            and not conn._disputed(conn._addresses(ch))
            and not self.cc_external_id
            and not self.cc_quote_id.cc_revoked
        )

    def _after_commit(self, check=False):
        # Never capture an open cursor or run the POST in a retryable ERP transaction.
        registry, mid = self.env.registry, self.id
        self.env.cr.postcommit.add(lambda: _dispatch(registry, mid, check))

    def _reserve(self, client, ref, check):
        """This transaction ends before the provider POST."""
        self.cc_channel_id._cc_lock(change=True)
        if not self._allowed(check) or self.cc_waha_id._client() != client:
            return
        conn = self.cc_waha_id
        prefix = peer_prefix(conn.owner)
        peers = [a[len(prefix) :] for a in conn._addresses(self.cc_channel_id)]
        if not self.cc_destination or not self.cc_destination.startswith(prefix):
            return
        address = self.cc_destination[len(prefix) :]
        if address not in peers:
            return
        kind, number = address.split(":")
        if (kind == "group") != self.cc_channel_id.cc_is_group:
            return
        chat = number + {"pn": "@c.us", "lid": "@lid", "group": "@g.us"}[kind]
        payload = {"session": conn.session, "chatId": chat, "id": ref}
        if not check:
            parent = self.cc_quote_id
            if parent:
                if parent.cc_channel_id != self.cc_channel_id or not parent.cc_external_id:
                    return
                payload["reply_to"] = "{}_{}_{}".format(
                    "true" if parent.cc_direction == "out" else "false", chat, parent.cc_external_id
                )
                if kind == "group":
                    participant = parent._group_quote()
                    if not participant:
                        self.write({"cc_state": "failed"})
                        self.cc_channel_id.cc_box_id._notify_agents()
                        return
                    payload["reply_to"] += "_" + participant
            if self.cc_media_kind:
                file = self._cc_file()
                raw = file.raw if file else None
                if not raw or hashlib.sha1(raw).hexdigest() != file.checksum:
                    self.write({"cc_state": "failed"})
                    self.cc_channel_id.cc_box_id._notify_agents()
                    return
                payload["file"] = {
                    "mimetype": file.mimetype,
                    "filename": file.name,
                    "data": base64.b64encode(raw).decode("ascii"),
                }
                if self.cc_media_kind == "voice":
                    payload["convert"] = file.mimetype != "audio/ogg"
                    if not payload["convert"]:
                        payload["file"]["mimetype"] = "audio/ogg; codecs=opus"
                else:
                    payload["caption"] = self._plain()
            else:
                payload.update(text=self._plain(), linkPreview=False)
            # From this point recovery can only query, never automatically resend.
            self.write({"cc_external_id": ref, "cc_state": "uncertain"})
            conn._quotes(self.cc_channel_id, self, False, {prefix + p for p in peers}, False)
            self.cc_channel_id.cc_box_id._notify_agents()
        return payload, peers


def _dispatch(registry, mid, check):
    def record(cr):
        return api.Environment(cr, SUPERUSER_ID, {})["mail.message"].browse(mid).exists()

    try:
        with registry.cursor() as cr:
            msg = record(cr)
            if not msg or not msg._allowed(check):
                return
            client = msg.cc_waha_id._client()
            ref = msg.cc_external_id
        client.verify()
        if not check:
            ref = client.new_id()
        with registry.cursor() as cr:
            msg = record(cr)
            reserved = msg and msg._reserve(client, ref, check)
        if not reserved:
            return
        payload, peers = reserved
        state = client.deliver(payload, peers, check)
        with registry.cursor() as cr:
            msg = record(cr)
            if msg and msg.cc_external_id == ref:
                msg.cc_channel_id._cc_lock(change=True)
                msg._cc_progress(state)
    except (Unconfirmed, ValueError, TypeError, AttributeError):
        _logger.warning("Delivery not confirmed for local message %s", mid)
    except Exception as error:
        # A callback failure must not roll back the original operation or leak
        # credentials, the phone, HTTP response or message body into logs.
        _logger.error("Delivery interrupted for local message %s (%s)", mid, type(error).__name__)
