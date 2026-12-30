# License AGPL-3.0-or-later
"""Capture after commit without holding the conversation lock during HTTP."""

import hashlib
import logging
import threading
from datetime import timezone
from functools import partial

from odoo import SUPERUSER_ID, _, api
from odoo.addons.contact_center.media import MAX_RECEIVE, prepare_received
from odoo.exceptions import AccessError, UserError, ValidationError
from psycopg2.errors import SerializationFailure

from .transport import MediaError, TemporaryLookup, TemporaryMediaError

_logger = logging.getLogger(__name__)


class Connection:
    __slots__ = ()

    def _schedule_media(self, msg, media):
        if msg.cc_revoked or msg.cc_media_expired:
            return
        if media.get("error"):
            msg.cc_media_state = media["error"]
            return
        msg.cc_media_state = "pending"
        if self._defer("capture", msg.id, media):
            return
        # Keep a private reference across a crash between commit and the GET.
        # A replacement gets a new ID so a late callback cannot overwrite it.
        ticket = self._capture_ticket(msg, media)
        self.env.cr.postcommit.add(
            partial(
                _capture,
                self.env.registry,
                self.id,
                self.generation,
                msg.id,
                msg.cc_external_id,
                media,
                ticket.id,
            )
        )

    def _capture_ticket(self, msg, media):
        # The final manual attempt keeps only a marker, never another retry.
        return self.env["cc.waha.work"].sudo().create({
            "operation": "capture_retry", "connection_id": self.id,
            "target_id": msg.id, "generation": self.generation, "actor_id": SUPERUSER_ID,
            "params": False if media.get("retry_actor") else dict(media, ref=msg.cc_external_id),
        })

    def _restore_scope(self, msg):
        ch = msg.cc_channel_id
        if (msg.cc_generation != self.generation or msg.cc_edited_at or msg.attachment_ids
                or not msg.cc_external_id or not msg.cc_media_kind):
            return False
        keys = self._addresses(ch)
        if not keys or self._blocked(keys):
            return False
        speakers = []
        if ch.cc_is_group:
            group = self._group_for_channel(ch)
            if not group or msg.date < group.since or not msg.author_guest_id:
                return False
            person = self.env["cc.waha.speaker"].sudo().search([
                ("group_id", "=", group.id), ("guest_id", "=", msg.author_guest_id.id),
            ], limit=2)
            if len(person) != 1:
                return False
            prefix = group.policy_id.key + "/"
            speakers = [k[len(prefix):] for k in (person.pn, person.lid) if k and k.startswith(prefix)]
            if not speakers:
                return False
        return dict(keys=keys, speakers=speakers, kind=msg.cc_media_kind, ref=msg.cc_external_id,
                    timestamp=int(msg.date.replace(tzinfo=timezone.utc).timestamp()))

    def _can_capture(self, msg, generation, *, state="pending", actor=None, history_actor=None,
                     restore=None):
        if not (
            self
            and self.enabled
            and self.generation == generation
            and self.box_id.active
            and msg
            and msg.cc_connection_id == self.connection_id
            and msg.cc_channel_id.cc_box_id == self.box_id
            and not msg.cc_revoked
            and not msg.cc_media_expired
            and msg.cc_media_state == state
            and (not actor or msg._cc_can_retry(actor))
        ):
            return False
        if restore is not None and (not restore or not actor or actor != history_actor):
            return False
        if history_actor:
            group = msg.cc_channel_id.cc_is_group
            if (msg.cc_direction != "in" or msg.cc_expired or (group and not restore)
                    or not self._history_media_allowed(msg.date, group=group)):
                return False
            reader = self.with_user(history_actor).with_context(
                {}, allowed_company_ids=[self.company_id.id],
            )
            try:
                reader._require_recovery()
            except (AccessError, UserError):
                return False
            if restore:
                return restore == self._restore_scope(msg)
        if not msg.cc_channel_id.cc_is_group:
            return True
        group = self._group_for_channel(msg.cc_channel_id)
        return bool(group and msg.date >= group.since)


class Message:
    __slots__ = ()

    def _cc_can_retry(self, actor):
        box = self.cc_channel_id.cc_box_id
        user = self.env["res.users"].browse(actor)
        if user not in box._eligible() or self.env.ref("base.group_system") not in user.groups_id:
            return False
        reader = self.with_user(user).with_context({}, allowed_company_ids=[box.company_id.id])
        return bool(reader.search([("id", "=", self.id)], limit=1))

    def _cc_missing_media(self):
        return (self.cc_media_state in ("unsupported", "unavailable")
                and self.cc_direction == "in" and not self.cc_edited_at and not self.cc_revoked
                and not self.cc_expired and not self.cc_media_expired)

    def action_cc_retry_capture(self):
        """Consume a temporary GET reference or look up one missing original."""
        self.ensure_one()
        msg = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        if not msg.env.user.has_group("base.group_system"):
            raise AccessError(_("Apenas administradores podem recuperar a mídia."))
        boxes = msg.env["cc.inbox"]._authorized()
        if not msg.search([("id", "=", msg.id), ("cc_channel_id.cc_box_id", "in", boxes.ids)]):
            raise AccessError(_("Mensagem indisponível."))
        msg = msg.sudo()
        msg.cc_channel_id._cc_lock(change=True)
        work = msg.env["cc.waha.work"]
        conn = msg._waha_connection()
        ticket = work._capture_retries(msg).get(msg.id)
        params = {}
        if (ticket and ticket.connection_id == conn and ticket.generation == conn.generation
                and ticket.params["ref"] == msg.cc_external_id):
            params = ticket.params
        elif conn and msg._cc_missing_media():
            scope = conn._restore_scope(msg)
            if scope:
                params = dict(history_actor=self.env.uid, restore=scope)
        if (
            not params
            or not conn._can_capture(
                msg, conn.generation, state=msg.cc_media_state, actor=self.env.uid,
                history_actor=params.get("history_actor"), restore=params.get("restore"),
            )
            or work.search_count([("operation", "=", "capture"), ("target_id", "=", msg.id)])
        ):
            raise UserError(_("Captura indisponível, já agendada ou expirada."))
        conn._schedule_media(msg, dict(params, retry_actor=self.env.uid))
        if ticket:
            ticket.unlink()
        return {"type": "ir.actions.client", "tag": "reload"}

    def _cc_revoke_file(self):
        if self.cc_media_state in ("pending", "failed"):
            self.env["cc.waha.work"].sudo().search([
                ("operation", "=", "capture_retry"), ("target_id", "=", self.id),
            ]).unlink()
        return super()._cc_revoke_file()


# Serialize large downloads in threaded deployments. No cursor is held while waiting.
_download = threading.BoundedSemaphore(1)


def _capture(registry, connection_id, generation, mid, ref, media, ticket_id=None):
    with _download:
        _capture_one(registry, connection_id, generation, mid, ref, media, ticket_id)


def _capture_one(registry, connection_id, generation, mid, ref, media, ticket_id=None):
    def records(cr):
        env = api.Environment(cr, SUPERUSER_ID, {})
        if ticket_id and not env["cc.waha.work"]._capture_active(ticket_id, mid):
            return False, False  # Revoked, expired or superseded while waiting.
        return env["cc.waha.connection"].browse(connection_id).exists(), env["mail.message"].browse(
            mid
        ).exists()

    actor = media.get("retry_actor")
    history_actor = media.get("history_actor")
    restore = media.get("restore")
    checks = dict(actor=actor, history_actor=history_actor, restore=restore)
    retryable = False
    content = client = None
    state = "failed"
    try:
        with registry.cursor() as cr:
            conn, msg = records(cr)
            if not msg:
                return
            allowed = conn._can_capture(msg, generation, **checks)
            client = conn._client() if allowed and ref == msg.cc_external_id else None
        if client:
            if restore:
                media = client.missing_media(ref, restore)
            elif actor and not history_actor:
                client.verify()
            ext = client.history_extension(ref, media) if history_actor else media["ext"]
            raw = client.download(ref, ext, MAX_RECEIVE)
            if (media["size"] and len(raw) != media["size"]) or hashlib.sha256(
                raw
            ).hexdigest() != media["digest"]:
                raise MediaError("failed")
            content = prepare_received(
                raw, media["name"], media["mime"], media["kind"], download_only=media.get("download_only"),
            )
            if media["kind"] == "gif" and content["kind"] == "video":
                content["kind"] = "gif"
    except (TemporaryLookup, TemporaryMediaError):
        if restore:
            state = "unavailable"
        else:
            retryable = not actor
    except MediaError as exc:
        state = exc.args[0]
    except ValidationError:
        state = "unsupported"
    except Exception:
        _logger.warning("Contact Center: could not capture media for message %s", mid)
    # Only the short DB section may retry on a concurrent receipt or revocation.
    for attempt in range(3):
        try:
            with registry.cursor() as cr:
                conn, msg = records(cr)
                if not msg or msg.cc_revoked or msg.cc_media_state != "pending":
                    return
                msg.cc_channel_id._cc_lock(change=True)
                allowed = (
                    (content or retryable) and client and ref == msg.cc_external_id
                    and conn._can_capture(msg, generation, **checks)
                    and client == conn._client()
                )
                if allowed and retryable:
                    if not ticket_id:  # Deferred captures already had a queue job.
                        conn._capture_ticket(msg, media)
                elif ticket_id:
                    msg.env["cc.waha.work"].browse(ticket_id).unlink()
                if allowed and content:
                    try:
                        with cr.savepoint():
                            msg._cc_attach(content)
                    except SerializationFailure:
                        raise
                    except Exception:
                        msg.cc_media_state = "failed"
                else:
                    msg.cc_media_state = state
                msg.cc_channel_id.cc_box_id._notify_agents()
            return
        except SerializationFailure:
            if attempt < 2:
                continue
        except Exception:
            pass
        _logger.warning("Contact Center: could not finalize media for message %s", mid)
        return
