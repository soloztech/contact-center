# License AGPL-3.0-or-later
"""Receive once after commit. Never hold the conversation lock during HTTP."""

import hashlib
import logging
from functools import partial

from odoo import SUPERUSER_ID, api, models
from odoo.addons.contact_center.media import MAX_RECEIVE, prepare_file
from odoo.exceptions import ValidationError
from psycopg2.errors import SerializationFailure

from .transport import MediaError

_logger = logging.getLogger(__name__)


class Connection(models.Model):
    _inherit = "cc.waha.connection"

    def _schedule_media(self, msg, media):
        if media.get("error"):
            msg.cc_media_state = media["error"]
            return
        msg.cc_media_state = "pending"
        self.env.cr.postcommit.add(
            partial(
                _capture,
                self.env.registry,
                self.id,
                self.generation,
                msg.id,
                msg.cc_external_id,
                media,
            )
        )

    def _can_capture(self, msg, generation):
        if not (
            self
            and self.enabled
            and self.generation == generation
            and self.box_id.active
            and msg
            and msg.cc_channel_id.cc_box_id == self.box_id
            and not msg.cc_revoked
            and msg.cc_media_state == "pending"
        ):
            return False
        if not msg.cc_channel_id.cc_is_group:
            return True
        group = self._group_for_channel(msg.cc_channel_id)
        return bool(group and group.mode != "off" and msg.date >= group.since)


def _capture(registry, connection_id, generation, mid, ref, media):
    def records(cr):
        env = api.Environment(cr, SUPERUSER_ID, {})
        return env["cc.waha.connection"].browse(connection_id).exists(), env["mail.message"].browse(
            mid
        ).exists()

    content = None
    state = "failed"
    try:
        with registry.cursor() as cr:
            conn, msg = records(cr)
            client = conn._client() if conn._can_capture(msg, generation) else None
        if client:
            raw = client.download(ref, media["ext"], MAX_RECEIVE)
            if (media["size"] and len(raw) != media["size"]) or hashlib.sha256(
                raw
            ).hexdigest() != media["digest"]:
                raise MediaError("failed")
            content = prepare_file(
                raw, media["name"], expected=media["mime"], voice=media["kind"] == "voice"
            )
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
                if content and conn._can_capture(msg, generation) and client == conn._client():
                    try:
                        with cr.savepoint():
                            msg._cc_attach(content)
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
