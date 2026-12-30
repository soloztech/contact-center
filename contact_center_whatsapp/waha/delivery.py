# License AGPL-3.0-or-later
import base64
import hashlib
import logging
import threading

from psycopg2.errors import SerializationFailure

from odoo import SUPERUSER_ID, _, api, fields
from odoo.addons.contact_center.media import DOWNLOAD_MIME, MAX_SEND
from odoo.exceptions import AccessError, UserError

from .gows import peer_prefix
from .transport import Unconfirmed

_logger = logging.getLogger(__name__)
_uploads = threading.BoundedSemaphore(1)
FINAL_STATES = ("delivered", "read", "played", "failed")


class Connection:
    __slots__ = ()

    def _supports_documents(self):
        return True

    def _lookup_addresses(self, box, number):
        try:
            addresses = self._client().lookup(number)
        except (Unconfirmed, AttributeError, KeyError, TypeError, ValueError):
            raise UserError(
                _("Número não confirmado. Confira o DDI, o DDD, o número e a permissão da caixa.")
            ) from None
        self._check_lookup_access()
        return addresses

    def _resolve_peers(self, keys):
        ch, keys, learned = self.box_id._resolve(keys, self._unbound)
        if ch and learned and not self._blocked(keys):
            self._reconcile(ch, self._updates(keys))
            self._quotes(ch, False, False, keys, True)
        return ch, keys, learned


class Inbox:
    __slots__ = ()

    def _waha_review(self):
        """Read the business state, even when there is no job or its work is complete."""
        boxes = self.with_context(active_test=True)._authorized()
        action = self._technical_list(
            self._wa_pending_view,
            [
                ("cc_channel_id.cc_box_id", "in", boxes.ids),
                ("cc_connection_id", "in", boxes.sudo().waha_connection_ids.connection_id.ids),
                ("cc_revoked", "=", False),
                "|",
                "&", ("cc_media_expired", "=", False),
                ("cc_media_state", "in", (
                    "pending", "expired", "failed", "unavailable", "too_large", "unsupported",
                )),
                "&", ("cc_direction", "=", "out"),
                "&", ("cc_sender_id", "!=", False),
                ("cc_state", "in", ("pending", "uncertain", "unknown", "failed")),
            ],
        )
        search = self.env.ref(self._wa_pending_search)
        action["search_view_id"] = [search.id, search.name]
        return action

    def _connections(self):
        """Only this adapter. A former route must not own another provider's live box."""
        self.ensure_one()
        conn = self.sudo().waha_connection_ids
        if conn and not conn.allow_send and self._live_adapter():
            return conn.browse()
        return conn

    def _delivery_action(self, ch, action, message_id):
        msg = (
            self.env["mail.message"]
            .sudo()
            .search([("cc_channel_id", "=", ch.id), ("id", "=", message_id)], limit=1)
        )
        if msg and not msg._waha_connection():
            return super()._delivery_action(ch, action, message_id)
        check = action == "check"
        if not msg or msg.cc_sender_id.id != self.env.uid or not msg._allowed(check, refresh=True):
            raise AccessError(_("This operation is not available."))
        # A receipt can reach the server between rendering the button and clicking it.
        # Return to the normal local reload without scheduling a provider request.
        if check and msg.cc_state in FINAL_STATES:
            return
        if not check and self.env["cc.waha.work"].sudo().search_count([
            ("operation", "=", "send"), ("target_id", "=", msg.id),
        ]):
            raise UserError(_("Envio já agendado. Confira a fila antes de retomar."))
        msg._after_commit(check=check)


class Message:
    __slots__ = ()

    @api.depends("create_date", "cc_state", "cc_media_state", "cc_media_expired", "cc_sender_id",
                 "cc_revoked", "cc_direction", "cc_edited_at", "cc_expired")
    @api.depends_context("lang", "uid")
    def _compute_cc_review(self):
        now = fields.Datetime.now()
        retries = self.env["cc.waha.work"]._capture_retries(self)
        for msg in self:
            msg.cc_retry_capture = msg.id in retries or (
                msg._cc_missing_media() and self.env.user.has_group("contact_center.group_manager")
            )
            seconds = (now - msg.create_date).total_seconds() if msg.create_date else 0
            msg.cc_review_minutes = max(0, int(seconds // 60))
            if msg.cc_sender_id and msg.cc_state in ("uncertain", "unknown"):
                hint = _("Conciliar pelo ID antes de qualquer novo envio")
            elif msg.cc_sender_id and msg.cc_state == "pending":
                hint = _("Conferir agendamento e autorização do autor")
            elif msg.cc_sender_id and msg.cc_state == "failed":
                hint = _("Revisar a falha de envio com o autor")
            elif msg.cc_media_expired:
                hint = False
            elif msg.cc_media_state == "pending" and msg.cc_retry_capture:
                hint = _("Captura sem conclusão. Uma nova tentativa disponível")
            elif msg.cc_media_state == "pending":
                hint = _("Conferir captura e prazo do arquivo na origem")
            elif msg.cc_retry_capture and msg.id not in retries:
                hint = _("Conferir e recuperar o arquivo original, se ainda disponível")
            elif msg.cc_retry_capture:
                hint = _("Falha temporária. Uma nova tentativa disponível")
            elif msg.cc_media_state in ("failed", "expired", "unavailable"):
                hint = _("Conferir se o arquivo ainda existe na origem")
            elif msg.cc_media_state in ("too_large", "unsupported"):
                hint = _("Conferir limite e formato do arquivo")
            else:
                hint = False
            msg.cc_review_hint = hint

    def _waha_connection(self):
        return self.sudo().cc_connection_id.waha_ids

    def _waha_controls(self, conn):
        """For a message already matched to the active connection by the caller."""
        msg = self
        mine = (
            msg.cc_sender_id.id == self.env.uid
            and not msg.cc_revoked
            and msg.cc_generation == conn.generation
        )
        return dict(
            forwardable=bool(
                msg.cc_external_id
                and not msg.cc_revoked
                and msg.cc_direction in ("in", "out")
                and msg.cc_state in ("received", "accepted", "sent", "delivered", "read", "played")
                and (not msg.cc_media_kind or msg.sudo(False)._forwardable_media())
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
        if self.cc_media_state != "ready" or self.sudo().cc_snapshot_id:
            return False
        file = self._cc_file()
        return (
            file and file.file_size <= MAX_SEND and file.mimetype != DOWNLOAD_MIME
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
            return self._waha_connection().owner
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
        conn = self._waha_connection()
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
        if ch.cc_is_group:
            group = conn._group_for_channel(ch)
            if not group or (not check and group.mode != "reply"):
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
            and not conn._blocked(conn._addresses(ch))
            and not self.cc_external_id
            and not self.cc_quote_id.cc_revoked
        )

    def _after_commit(self, check=False):
        # Never capture an open cursor or run the POST in a retryable ERP transaction.
        if not check and self._waha_connection()._defer("send", self.id, actor=self.cc_sender_id.id):
            return
        registry, mid, upload = self.env.registry, self.id, bool(self.cc_media_kind)
        if check:
            self.env.cr.postcommit.add(lambda: _dispatch(registry, mid, True))
        else:
            self.env.cr.postcommit.add(lambda: _send(registry, mid, upload))

    def _reserve(self, client, ref, check):
        """This transaction ends before the provider POST."""
        self.cc_channel_id._cc_lock(change=True)
        conn = self._waha_connection()
        if not self._allowed(check) or conn._client() != client:
            return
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
            if self.cc_snapshot_id and not self._cc_document_valid(self.cc_sender_id):
                self.write({"cc_state": "failed"})
                self.cc_channel_id.cc_box_id._notify_agents()
                return
            parent = self.cc_quote_id
            if parent:
                if (parent.cc_channel_id != self.cc_channel_id or not parent.cc_external_id
                        or parent.cc_connection_id != self.cc_connection_id):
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
                elif self.cc_media_kind != "sticker":
                    if self.cc_media_kind in ("ptv", "video", "gif"):
                        payload["asNote"] = self.cc_media_kind == "ptv"
                        payload["convert"] = file.mimetype == "image/gif"
                    payload["caption"] = self._plain()
            else:
                payload.update(text=self._plain(), linkPreview=False)
            # From this point recovery can only query, never automatically resend.
            self.write({"cc_external_id": ref, "cc_state": "uncertain"})
            conn._quotes(self.cc_channel_id, self, False, {prefix + p for p in peers}, False)
            self.cc_channel_id.cc_box_id._notify_agents()
        return payload, peers


def _send(registry, mid, upload):
    if upload:
        # Bound simultaneous base64 and JSON allocations in threaded Odoo.
        with _uploads:
            return _dispatch(registry, mid, False)
    return _dispatch(registry, mid, False)


def _dispatch(registry, mid, check):
    def record(cr):
        return api.Environment(cr, SUPERUSER_ID, {})["mail.message"].browse(mid).exists()

    def local_write(operation):
        # A competing webhook may replace our snapshot. Never repeat a provider call.
        for attempt in range(3):
            try:
                with registry.cursor() as cr:
                    msg = record(cr)
                    return operation(msg) if msg else None
            except SerializationFailure:
                if attempt == 2:
                    raise

    try:
        with registry.cursor() as cr:
            msg = record(cr)
            if not msg or not msg._allowed(check):
                return
            client = msg._waha_connection()._client()
            origin = msg.cc_connection_id.id
            ref = msg.cc_external_id
        client.verify()
        if not check:
            ref = client.new_id()
        reserved = local_write(lambda msg: msg._reserve(client, ref, check))
        if not reserved:
            return
        payload, peers = reserved
        state = client.deliver(payload, peers, check)

        def confirm(msg):
            if msg.cc_connection_id.id == origin and msg.cc_external_id == ref:
                msg.cc_channel_id._cc_lock(change=True)
                msg._cc_progress(state)

        local_write(confirm)
    except (Unconfirmed, ValueError, TypeError, AttributeError):
        _logger.warning("Delivery not confirmed for local message %s", mid)
    except Exception as error:
        # A callback failure must not roll back the original operation or leak
        # credentials, the phone, HTTP response or message body into logs.
        _logger.error("Delivery interrupted for local message %s (%s)", mid, type(error).__name__)
