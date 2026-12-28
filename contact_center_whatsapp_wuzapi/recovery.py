# License AGPL-3.0-or-later
import json
import re
from urllib.parse import urlencode

from odoo import _, models
from odoo.addons.contact_center_whatsapp.groups import jid as to_jid
from odoo.addons.contact_center_whatsapp.recovery import LIMIT, media_info
from odoo.addons.contact_center_whatsapp.wire import Invalid
from odoo.exceptions import UserError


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
                    metadata = media_info(item, event["Message"])
                    if not metadata:
                        continue
                    kind, part = metadata
                    path = part.get("directPath", "")
                    if not re.fullmatch(r"/v/[A-Za-z0-9./_?%&=+~-]{1,2048}", path):
                        continue
                    # Never forward arbitrary URLs, user-supplied media links or external object URLs.
                    item["media"].update(format=kind, locator=dict(
                        Url="https://mmg.whatsapp.net" + path, DirectPath=path, Mimetype=part["mimetype"],
                        MediaKey=part["mediaKey"], FileLength=part["fileLength"],
                        FileSHA256=part["fileSHA256"], FileEncSHA256=part["fileEncSHA256"],
                    ))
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
