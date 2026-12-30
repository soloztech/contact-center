# License AGPL-3.0-or-later
import json
import os
import time
from unittest.mock import patch

from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from odoo.addons.contact_center_whatsapp.evolution.protocol import Invalid


@tagged("post_install", "-at_install")
class TestEvolutionInbox(TransactionCase):
    def test_direct_inbound(self):
        agent = new_test_user(self.env, login="evolution_fixture", groups="contact_center.group_agent")
        box = self.env["cc.inbox"].sudo().create(dict(name="Evolution", user_ids=[(4, agent.id)]))
        server = self.env["cc.server"].sudo().create(
            dict(provider="evolution", name="Lab", url="https://example.invalid")
        )
        conn = self.env["cc.evolution.connection"].sudo().create(dict(
            box_id=box.id, server_id=server.id, session="lab", owner="990000000001",
            instance_id="c0240a87-6b38-47f3-9e88-02dd6aeac1a9", enabled=True, allow_send=True,
        ))
        panel = box.with_user(agent)
        secret = "s" * 32
        headers = {"X-CC-Webhook-Token": secret}
        key = dict(remoteJid="990000000002@s.whatsapp.net", fromMe=False, id="MSG0001")
        now = int(time.time())
        first = dict(instanceId=conn.instance_id, key=key, message=dict(conversation="Hello"), messageTimestamp=now - 1)
        second = dict(first, key=dict(key, id="MSG0002"), message=dict(conversation="Second"),
                      messageTimestamp=now, contextInfo=dict(stanzaId=key["id"]))

        def packet(rows, event="messages.upsert"):
            return json.dumps(dict(event=event, instance=conn.session,
                                   sender=conn.owner + "@s.whatsapp.net", data=rows)).encode()

        with patch.dict(os.environ, {"CC_EVOLUTION_SECRET_" + conn.route_id.upper(): secret}), \
                patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected HTTP")) as http:
            with self.assertRaises(Invalid):
                conn._ingest(packet([first, dict(second, instanceId="wrong")]), headers)
            self.assertFalse(panel.get_panel(filters={})["conversations"])
            for _ in range(2):
                conn._ingest(packet([first, second]), headers)
            data = panel.get_panel(filters={})
            self.assertEqual(data["boxes"][0]["provider"], "evolution")
            row, = data["conversations"]
            messages = panel.get_messages(row["id"])
            self.assertEqual([m["body"] for m in messages], ["Hello", "Second"])
            self.assertEqual(messages[1]["quote"], "Hello")
            self.assertEqual(self.env["mail.message"].sudo().browse(row["latest_id"]).cc_connection_id,
                             conn.connection_id)
            # Edits carry a Baileys protocolMessage; deletion can be a flat key.
            edit = dict(type=14, key=key, timestampMs=now * 1000, editedMessage=dict(conversation="Updated"))
            conn._ingest(packet(edit, "messages.edited"), headers)
            self.assertEqual(panel.get_messages(row["id"])[0]["body"], "Updated")
            conn._ingest(packet(dict(key, status="DELETED"), "messages.delete"), headers)
            self.assertTrue(self.env["mail.message"].sudo().browse(messages[0]["id"]).cc_revoked)
            http.assert_not_called()
