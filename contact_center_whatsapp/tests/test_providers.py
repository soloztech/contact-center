# License AGPL-3.0-or-later
"""Only synthetic requests to the local Odoo HTTP server."""
import base64
import gzip
import hmac
import json
import os
import unittest
from unittest.mock import patch

from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import HttpCase, new_test_user
from odoo.tools import mute_logger

OWNER = "990000000001"
PEER = "990000000002@s.whatsapp.net"
SECRET = "PRIVATE-fixture"
TEXT = "Synthetic example"


@tagged("post_install", "-at_install")
class TestDebugProviders(HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if "cc.debug.event" not in cls.env:
            raise unittest.SkipTest("Optional diagnostic required")
        roles = "contact_center.group_agent,contact_center.group_manager,base.group_system"
        cls.admin = new_test_user(cls.env, login="dbg_priv", groups=roles + ",contact_center_debug.group_debug")
        cls.plain = new_test_user(cls.env, login="dbg_plain", groups=roles)
        cls.events = cls.env["cc.debug.event"].sudo()
        cls.routes = {}
        for provider, model in cls.env["cc.connection"]._provider_models().items():
            if provider not in ("waha", "wuzapi", "evolution"):
                continue
            box = cls.env["cc.inbox"].sudo().create(dict(
                name=provider, user_ids=[(4, cls.admin.id), (4, cls.plain.id)],
            ))
            server = cls.env["cc.server"].sudo().create(dict(
                provider=provider, name="Demo", url="https://example.invalid",
            ))
            identity = dict(owner=OWNER + "@c.us") if provider == "waha" else dict(owner=OWNER, instance_id="demo")
            cls.routes[provider] = cls.env[model].sudo().create(dict(
                box_id=box.id, server_id=server.id, session="lab", enabled=True, **identity,
            ))

    def test_configuration_on_installed_adapters(self):
        for provider, route in self.routes.items():
            with self.subTest(provider=provider):
                admin, plain = route.with_user(self.admin), route.with_user(self.plain)
                for record, allowed in ((admin, True), (plain, False)):
                    arch = record.get_view(view_type="form")["arch"]
                    self.assertEqual('name="debug_level"' in arch, allowed)
                self.assertEqual(route.debug_level, "off")
                generation = route.generation
                admin.write({"debug_level": "errors"})
                self.env.invalidate_all()
                self.assertEqual(route.debug_level, "errors")
                self.assertEqual(route.connection_id.debug_level, "errors")
                self.assertEqual(route.generation, generation)
                self.assertFalse(route.connection_id.outbound)
                with self.assertRaises(ValidationError), self.env.cr.savepoint():
                    admin.write(dict(debug_level="full", owner="990000000099"))
                with self.assertRaises(AccessError), self.env.cr.savepoint():
                    plain.write(dict(debug_level="basic"))
                route.box_id.write({"user_ids": [(3, self.admin.id)]})
                with self.assertRaises(AccessError), self.env.cr.savepoint():
                    admin.write(dict(debug_level="full"))

    @mute_logger("werkzeug")
    def post(self, route, event, code=204):
        provider = route._provider
        raw = json.dumps(event).encode()
        headers = {"Content-Type": "application/json"}
        prefix = "CC_%s_" % provider.upper()
        suffix = "_" + route.route_id.upper()
        config = {prefix + "SOURCE" + suffix: "127.0.0.1", prefix + "SECRET" + suffix: SECRET}
        if provider == "waha":
            config[route.secret_ref] = SECRET
            headers["X-Webhook-Hmac-Algorithm"] = "sha512"
            headers["X-Webhook-Hmac"] = hmac.digest(SECRET.encode(), raw, "sha512").hex()
        elif provider == "wuzapi":
            headers["X-Hmac-Signature"] = hmac.digest(SECRET.encode(), raw, "sha256").hex()
        else:
            headers["X-CC-Webhook-Token"] = SECRET
        if code == 403:
            headers = {"Content-Type": "application/json"}
        self.env.flush_all()
        with patch.dict(os.environ, config), patch.object(type(self.events), "_schedule") as schedule:
            response = self.url_open(route.webhook_path, data=raw, headers=headers)
            self.assertEqual(response.status_code, code)
        if code == 403 or route.debug_level == "off":
            schedule.assert_not_called()
            return
        schedule.assert_called_once()
        values, level = schedule.call_args.args
        self.assertEqual(level, route.debug_level)
        self.assertEqual(values["http_status"], code)
        self.assertEqual(values["box_id"], route.box_id.id)
        self.assertEqual(values["provider"], route._cc_provider_label)
        self.assertNotIn("PRIVATE", str(values))
        return values

    def exercise(self, provider, event):
        if provider not in self.routes:
            self.skipTest("Optional provider is not installed")
        route = self.routes[provider]
        self.post(route, event)
        route.debug_level = "full"
        self.post(route, event, 403)
        first = self.post(route, event)
        self.assertEqual(first["result"], "duplicate")
        self.assertEqual(first["event"], "message.any")
        self.assertEqual(first["direction"], "in")
        self.assertEqual(first["external_ref"], "MSG1")
        data = gzip.decompress(base64.b64decode(first["archive"]))
        self.assertNotIn(b"PRIVATE", data)
        self.assertEqual(json.loads(data)["normalized"]["text"], TEXT)
        route.debug_level = "basic"
        basic = self.post(route, event)
        self.assertEqual(basic["message_ref"], first["message_ref"])
        self.assertNotIn("archive", basic)
        self.assertNotIn("chat", basic)
        route.debug_level = "full"
        return route

    def check_error(self, route, event):
        route.debug_level = "errors"
        failed = self.post(route, event, 400)
        self.assertEqual(failed["result"], "error")
        self.assertNotIn("archive", failed)
        self.assertRegex(failed["event_ref"], r"^retry-[0-9a-f]{32}$")
        self.assertEqual(self.post(route, event, 400)["event_ref"], failed["event_ref"])
        self.assertNotEqual(self.post(route, dict(event, other=1), 400)["event_ref"], failed["event_ref"])

    def check_receipt(self, route, echo, receipt):
        created = self.post(route, echo)
        self.assertEqual(created["result"], "created")
        ack = self.post(route, receipt)
        self.assertEqual(ack["event"], "message.ack")
        self.assertEqual(ack["result"], "update")
        self.assertEqual(ack["state"], "read")
        self.assertEqual(ack["message_ref"], created["message_ref"])
        self.assertIn("archive", ack)

    def check_media(self, route, event):
        values = self.post(route, event)
        self.assertTrue(values["media"])
        self.assertEqual(values["event"], "message.any")
        archive = gzip.decompress(base64.b64decode(values["archive"]))
        self.assertNotIn(b"PRIVATE", archive)
        self.assertEqual(archive.count(b"QUJDRA=="), 1)

    def test_wuzapi(self):
        info = dict(ID="MSG1", Chat=PEER, Sender=PEER, IsFromMe=False, IsGroup=False, PushName="Guest")
        data = dict(Info=info, Message=dict(conversation=TEXT), token=SECRET)
        body = dict(type="Message", instanceName="lab", userID="demo", event=data)
        route = self.exercise("wuzapi", body)
        media = dict(imageMessage=dict(mimetype="image/png", mediaKey=SECRET))
        self.check_media(route, dict(body, base64="QUJDRA==", event=dict(
            Info=dict(info, ID="IMAGE"), Message=media,
        )))
        out = dict(info, ID="OUT", IsFromMe=True, Sender=OWNER + "@s.whatsapp.net")
        receipt = dict(body, type="ReadReceipt", state="Read", event=dict(info, MessageIDs=["OUT"]))
        self.check_receipt(route, dict(body, event=dict(data, Info=out)), receipt)
        receipt["event"]["MessageIDs"].append("OTHER")
        batch = self.post(route, receipt)
        self.assertEqual(batch["result"], "batch")
        self.assertNotIn("archive", batch)
        self.assertNotIn("archive", self.post(route, dict(body, event=dict(data, IsViewOnce=True))))
        self.check_error(route, dict(body, userID="mismatch"))

    def test_evolution(self):
        key = dict(fromMe=False, remoteJid=PEER, id="MSG1")
        row = dict(instanceId="demo", key=key, message=dict(conversation=TEXT), pushName="Guest")
        body = dict(event="messages.upsert", instance="lab", sender=OWNER + "@s.whatsapp.net",
                    data=row, apikey=SECRET, destination=SECRET)
        route = self.exercise("evolution", body)
        media = dict(imageMessage=dict(mimetype="image/png", mediaKey=SECRET), base64="QUJDRA==")
        self.check_media(route, dict(body, data=[dict(row, key=dict(key, id="IMAGE"), message=media)]))
        private = dict(row, key=dict(key, id="PRIVATE"), message=dict(
            extendedTextMessage=dict(text=TEXT, contextInfo=dict(expiration=10)),
        ))
        self.assertNotIn("archive", self.post(route, dict(body, data=private)))
        echo = dict(row, key=dict(key, fromMe=True, id="OUT"))
        receipt = dict(instanceId="demo", remoteJid=PEER, fromMe=True, keyId="OUT", status="READ")
        self.check_receipt(route, dict(body, data=echo), dict(body, event="messages.update", data=receipt))
        blocked = dict(row, key=dict(key, remoteJid="120000001@g.us", participant=PEER),
                       messageTimestamp=1700000000, message=dict(conversation=SECRET))
        for rows in ([row, blocked], [blocked]):
            values = self.post(route, dict(body, data=rows))
            self.assertFalse({"archive", "message_ref", "external_ref", "chat"} & values.keys())
        route.box_id.write({"retention_enabled": True, "retention_direct_days": 30})
        self.assertNotIn("archive", self.post(route, body))
        self.check_error(route, dict(body, sender="990000000099@s.whatsapp.net"))

    def test_waha(self):
        info = dict(ID="MSG1", Chat=PEER, Sender=PEER, IsFromMe=False, IsGroup=False)
        data = {"from": PEER, "fromMe": False, "_data": {"Info": info}, "body": TEXT, "timestamp": 1700000000}
        body = dict(event="message.any", session="lab", engine="GOWS", timestamp=1700000000000,
                    me=dict(id=OWNER + "@c.us"), payload=data, metadata=SECRET)
        route = self.exercise("waha", body)
        with patch.object(type(route.box_id), "_cc_uses_queue", return_value=True), \
                patch.object(type(route.box_id), "_cc_enqueue", return_value=True):
            queued = self.post(route, body)
        self.assertEqual(queued["result"], "held")
        self.assertIn("agendada", queued["reason"])
        self.assertNotIn("archive", queued)
