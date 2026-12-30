# License AGPL-3.0-or-later
"""Local Odoo HTTP only. No calls to provider instances."""
import hmac
import json
import os
from unittest.mock import patch

from odoo.tests import tagged
from odoo.tests.common import HttpCase
from odoo.tools import mute_logger


SECRET = "test-only-" + "f" * 32
CONTACT = "990000000099@s.whatsapp.net"


@tagged("post_install", "-at_install")
class TestAdapterHooks(HttpCase):
    @mute_logger("werkzeug")
    def _exercise(self, provider, instance_id, event, **invalid):
        box = self.env["cc.inbox"].sudo().create({"name": "Webhook test"})
        server = self.env["cc.server"].sudo().create(
            {"provider": provider, "name": "Test", "url": "https://example.invalid"}
        )
        route = self.env["cc.%s.connection" % provider].sudo().create(dict(
            box_id=box.id, server_id=server.id, owner="990000000001", session="trial",
            instance_id=instance_id, enabled=True,
        ))
        self.env.flush_all()
        path = "/contact-center/%s/%s" % (provider, route.route_id)
        prefix = "CC_" + provider.upper()
        suffix = "_" + route.route_id.upper()
        source = prefix + "_SOURCE" + suffix
        secret = prefix + "_SECRET" + suffix
        raw = json.dumps(event).encode()

        def post(code, body=raw, *, suffix="", signed=True, tamper=False):
            headers = {"Content-Type": "application/json"}
            if signed:
                if provider == "wuzapi":
                    headers["X-Hmac-Signature"] = hmac.digest(SECRET.encode(), body, "sha256").hex()
                else:
                    headers["X-CC-Webhook-Token"] = SECRET
            response = self.url_open(path + suffix, data=body + (b" " if tamper else b""),
                                     headers=headers, allow_redirects=False)
            self.assertEqual(response.status_code, code)
            self.assertNotIn(SECRET.encode(), response.content)

        messages = self.env["mail.message"].sudo()
        domain = [("cc_connection_id", "=", route.connection_id.id)]
        with patch.dict(os.environ, {source: "192.0.2.8", secret: SECRET}):
            post(403)
            os.environ[source] = "127.0.0.1"
            post(403, signed=False)
            if provider == "wuzapi":
                post(403, tamper=True)
            post(400, suffix="?extra=1")
            post(400, json.dumps(dict(event, **invalid)).encode())
            self.assertFalse(messages.search_count(domain))
            post(204)
            post(204)
            self.assertEqual(messages.search(domain).ensure_one()._cc_text(), "Hello")
            route.enabled = False
            self.env.flush_all()
            post(403)

    def test_wuzapi_signed_body_and_identity(self):
        info = dict(ID="MSG1", Chat=CONTACT, Sender=CONTACT, IsFromMe=False, IsGroup=False,
                    PushName="Guest", Timestamp="2026-12-24T18:00:00-03:00")
        data = dict(type="Message", instanceName="trial", userID="1",
                    event=dict(Info=info, Message=dict(conversation="Hello")))
        self._exercise("wuzapi", "1", data, userID="2")

    def test_evolution_source_token_and_owner(self):
        instance_id = "c0240a87-6b38-47f3-9e88-02dd6aeac1a9"
        row = dict(instanceId=instance_id, key=dict(fromMe=False, remoteJid=CONTACT, id="ABCD1234"),
                   message=dict(conversation="Hello"), pushName="Guest", messageTimestamp=1798146000)
        data = dict(event="messages.upsert", instance="trial", sender="990000000001@s.whatsapp.net", data=row)
        self._exercise("evolution", instance_id, data, sender="990000000088@s.whatsapp.net")

    @mute_logger("werkzeug")
    def test_waha_native_bot_is_not_a_phone(self):
        box = self.env["cc.inbox"].sudo().create({"name": "Native bot"})
        server = self.env["cc.server"].sudo().create(
            dict(provider="waha", name="Fixture", url="https://example.invalid")
        )
        route = self.env["cc.waha.connection"].sudo().create(dict(
            box_id=box.id, server_id=server.id, owner="990000000001@c.us", session="bot-test", enabled=True,
        ))
        self.env.flush_all()
        phone, bot = "990000000099@c.us", "990000000099@bot"
        info = dict(Chat=bot, Sender=bot, IsGroup=False, IsFromMe=False, ID="NATIVE")
        payload = {"from": phone, "fromMe": False, "_data": {"Info": info}, "body": "Test", "timestamp": 1700000000}
        receipt = {"from": phone, "fromMe": True, "ack": 3, "id": "true_" + phone + "_ACK",
                   "_data": dict(Chat=bot, IsGroup=False, IsFromMe=False, MessageIDs=["ACK"])}

        def post(action, data, expected, tamper=False):
            raw = json.dumps(dict(event=action, payload=data, session=route.session, engine="GOWS",
                                  timestamp=1700000000000, me=dict(id=route.owner))).encode()
            headers = {"Content-Type": "application/json", "X-Webhook-Hmac-Algorithm": "sha512",
                       "X-Webhook-Hmac": hmac.digest(SECRET.encode(), raw, "sha512").hex()}
            response = self.url_open(route.webhook_path, data=raw + (b" " if tamper else b""), headers=headers)
            self.assertEqual(response.status_code, expected)

        messages = self.env["mail.message"].sudo()
        domain = [("cc_connection_id", "=", route.connection_id.id)]
        with patch.dict(os.environ, {route.secret_ref: SECRET}):
            post("message.any", payload, 403, tamper=True)
            for _attempt in range(2):
                post("message.any", payload, 204)
                post("message.ack", receipt, 204)
            self.assertFalse(messages.search_count(domain))
            self.assertFalse(self.env["cc.alias"].sudo().search_count([("box_id", "=", box.id)]))
            self.assertFalse(self.env["cc.waha.delta"].sudo().search_count([("connection_id", "=", route.id)]))
            info["Chat"] = "invalid@bot"
            post("message.any", payload, 400)
            info.update(Chat=phone, Sender=phone)
            post("message.any", payload, 204)
            post("message.any", payload, 204)
            self.assertEqual(messages.search_count(domain), 1)
