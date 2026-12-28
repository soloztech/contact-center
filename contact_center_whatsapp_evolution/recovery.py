# License AGPL-3.0-or-later
from datetime import datetime, timezone
from urllib.parse import quote

from odoo import _, models
from odoo.addons.contact_center_whatsapp.groups import jid as to_jid
from odoo.addons.contact_center_whatsapp.recovery import LIMIT, media_info
from odoo.addons.contact_center_whatsapp.wire import Invalid
from odoo.exceptions import UserError


class Connection(models.Model):
    _inherit = "cc.evolution.connection"

    def _history(self, call, peer, start, stop):
        jid = to_jid(peer)
        where = dict(key=dict(remoteJid=jid), messageTimestamp={
            "gte": datetime.fromtimestamp(start, timezone.utc).isoformat(),
            "lte": datetime.fromtimestamp(stop, timezone.utc).isoformat(),
        })
        page = call("POST", "/chat/findMessages/" + quote(self.session, safe=""),
                    dict(where=where, page=1, offset=LIMIT))["messages"]
        records = page["records"]
        if (type(page["total"]) is not int or not isinstance(records, list)
                or page["total"] != len(records) or len(records) > LIMIT or page["currentPage"] != 1):
            raise UserError(_("Consulta incompleta. Reduza o intervalo e confira novamente."))
        for row in records:
            key = row["key"]
            if row["instanceId"] != self.instance_id or key["remoteJid"] != jid:
                raise Invalid()
            if (key.get("deleted") or row.get("status") == "DELETED"
                    or any(change["status"] == "DELETED" for change in row["MessageUpdate"])):
                continue
            item = self._protocol._decode_item("messages.upsert", row)
            if not item or item["action"] != "message":
                continue
            if item.get("media") and not media_info(item, row["message"]):
                continue
            yield item

    def _recover_media(self, call, item):
        # Only pass the verified ID, never a URL. The common layer compares size and SHA-256.
        path = "/chat/getBase64FromMediaMessage/" + quote(self.session, safe="")
        body = dict(message=dict(key=dict(id=item["ref"])), convertToMp4=False)
        return call("POST", path, body)["base64"]
