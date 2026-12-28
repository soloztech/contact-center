# License AGPL-3.0-or-later
import base64
import hashlib
import json
import logging
from functools import partial
from urllib.parse import urlencode

from odoo import SUPERUSER_ID, _, api, models
from odoo.addons.contact_center_whatsapp.events import _attach
from odoo.addons.contact_center_whatsapp.groups import jid as to_jid
from odoo.addons.contact_center_whatsapp.recovery import LIMIT, MAX_BYTES
from odoo.addons.contact_center_whatsapp.wire import Invalid
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class Connection(models.Model):
    _inherit = "cc.wuzapi.connection"

    def _history(self, call, peer, start, stop):
        jid = to_jid(peer)
        packet = call("GET", "/chat/history?" + urlencode(dict(chat_jid=jid, limit=LIMIT + 1)))
        rows = packet["data"]
        # An empty alias in 1.0.9 returns JSON null, even if the other alias has messages.
        if rows is None and packet.get("success") is True and packet.get("code") == 200:
            return []
        if packet.get("success") is not True or not isinstance(rows, list):
            raise Invalid()
        # Database timestamps indicate insertion time. Only Info.Timestamp proves the actual event time.
        if len(rows) > LIMIT and self._protocol._stamp(rows[-1]["timestamp"]) >= start:
            raise UserError(_("O histórico recente excede o limite. Escolha um início mais recente."))
        excluded = set()
        candidates = []
        for row in rows:
            if row["user_id"] != self.instance_id or row["chat_jid"] != jid:
                raise Invalid()
            if row["message_type"] in ("delete", "edit"):
                target = row["text_content"] if row["message_type"] == "delete" else row["quoted_message_id"]
                if not target:
                    raise Invalid()
                excluded.add(target)
                continue
            if not row.get("data_json") or row["sender_jid"] == "me":
                continue
            event = json.loads(row["data_json"])
            info = event["Info"]
            if (info["ID"] != row["message_id"] or info["Chat"] != jid or info["Sender"] != row["sender_jid"]):
                raise Invalid()
            stamp = self._protocol._stamp(info["Timestamp"])
            if not start <= stamp <= stop:
                continue
            parsed = self._protocol.decode(dict(type="Message", event=event, userID=self.instance_id,
                                                instanceName=self.session), self.session, self.owner,
                                           instance_id=self.instance_id)
            for item in parsed:
                if item["action"] in ("edit", "revoke"):
                    excluded.add(item["ref"])
                    continue
                if item["action"] != "message":
                    continue
                if item.get("media"):
                    if not item["media"].get("locator") or item["media"]["size"] > MAX_BYTES:
                        continue
                candidates.append(item)
        return [i for i in candidates if i["ref"] not in excluded]

    def _recover_media(self, call, item):
        media = item["media"]
        result = call("POST", "/chat/download" + media["format"], media["locator"])
        if result.get("success") is not True:
            raise Invalid()
        prefix, sep, encoded = result["data"]["Data"].partition(",")
        if not sep or not prefix.startswith("data:") or not prefix.endswith(";base64"):
            raise Invalid()
        return encoded


    def _receive_media(self, msg, media):
        super()._receive_media(msg, media)
        if (media.get("locator") and msg.cc_media_state == "unavailable" and not msg.cc_media_expired
                and msg.cc_media_kind == media["kind"] and not msg.attachment_ids):
            self.env.cr.postcommit.add(partial(
                _capture, self.env.registry, self.id, self.generation, msg.id, msg.cc_external_id, media,
            ))

    def _eligible_media(self, msg, generation, ref, kind, lock=False):
        if not (self and self.enabled and self.generation == generation and self.box_id.active
                and msg and msg.cc_connection_id == self.connection_id and msg.cc_channel_id.cc_box_id == self.box_id
                and msg.cc_external_id == ref and not msg.cc_sender_id and not msg.cc_expired and not msg.cc_revoked
                and not msg.cc_media_expired and msg.cc_media_state == "unavailable"
                and msg.cc_media_kind == kind and not msg.attachment_ids):
            return False
        if lock:
            msg.cc_channel_id._cc_lock(change=True)
            self.env.cr.execute("SELECT id FROM cc_wuzapi_connection WHERE id=%s FOR SHARE", [self.id])
            self.env.cr.execute("SELECT id FROM cc_inbox WHERE id=%s FOR SHARE", [self.box_id.id])
        if not msg.cc_channel_id.cc_is_group:
            return True
        policy = self._group_policy(self._addresses(msg.cc_channel_id), lock=lock)
        return bool(policy and msg.date >= policy.since)


def _capture(registry, cid, generation, mid, ref, media):
    """Run outside the webhook transaction. Never persist the temporary media key."""
    def records(cr):
        env = api.Environment(cr, SUPERUSER_ID, {})
        return env["cc.wuzapi.connection"].browse(cid).exists(), env["mail.message"].browse(mid).exists()

    try:
        with registry.cursor() as cr:
            conn, msg = records(cr)
            if not conn._eligible_media(msg, generation, ref, media["kind"]):
                return
            encoded = conn._recover_media(conn._client(), {"media": media})
        raw = base64.b64decode(encoded, validate=True)
        del encoded
        if len(raw) != media["size"] or hashlib.sha256(raw).hexdigest() != media["sha256"]:
            raise Invalid()
        with registry.cursor() as cr:
            conn, msg = records(cr)
            if not conn._eligible_media(msg, generation, ref, media["kind"], lock=True):
                return
            _attach(msg, media, raw=raw)
            conn.box_id._notify_agents()
    except Exception:
        _logger.warning("WuzAPI media unavailable for message %s", mid)
