# License AGPL-3.0-or-later
import base64
import gzip
import json
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from ..events import _store
from ..waha import _clean, _details, _snapshot


@tagged("post_install", "-at_install")
class TestDebug(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.users = []
        for name, groups in [
            ("admin", "base.group_system,contact_center_debug.group_debug"),
            ("agent", "contact_center_debug.group_debug"),
            ("plain", "base.group_system"),
            ("outside", "base.group_system,contact_center_debug.group_debug"),
        ]:
            cls.users.append(
                new_test_user(
                    cls.env,
                    login="dbg_" + name,
                    groups="contact_center.group_agent,contact_center_waha.group_waha," + groups,
                )
            )
        cls.admin, cls.agent, cls.plain, cls.outside = cls.users
        cls.box = (
            cls.env["cc.inbox"]
            .sudo()
            .create({"name": "Box", "user_ids": [(4, u.id) for u in cls.users[:3]]})
        )
        cls.events = cls.env["cc.debug.event"].sudo()
        server = (
            cls.env["cc.waha.server"]
            .sudo()
            .create({"name": "Test", "url": "https://example.invalid"})
        )
        cls.route = (
            cls.env["cc.waha.connection"]
            .sudo()
            .create(
                {
                    "box_id": cls.box.id,
                    "server_id": server.id,
                    "session": "demo",
                    "owner": "990000000001@c.us",
                    "enabled": True,
                }
            )
        )
        cls.sample = dict(
            box_id=cls.box.id,
            provider="WAHA",
            session="demo",
            event="message.any",
            result="ignored",
        )

    def event(self):
        peer = "990000000002@c.us"
        return dict(
            id="test",
            event="message.any",
            engine="GOWS",
            session="demo",
            me={"id": self.route.owner},
            payload={
                "from": peer,
                "fromMe": False,
                "timestamp": 1700000000,
                "hasMedia": True,
                "media": {
                    "data": "QUJDRA==",
                    "mediaKey": "PRIVATE",
                    "url": "https://example.invalid/PRIVATE",
                },
                "_data": {
                    "Info": {
                        "IsGroup": False,
                        "Chat": peer,
                        "PushName": "Visitor",
                        "Sender": peer,
                        "ID": "K",
                    },
                    "Message": {"messageContextInfo": {"messageSecret": "PRIVATE"}},
                },
            },
        )

    def test_debug_menus_remain_restricted(self):
        root = self.env.ref("contact_center.menu_technical")
        events = self.env.ref("contact_center_debug.menu_events")
        self.assertEqual(events.parent_id, root)
        for user, can_debug in ((self.admin, True), (self.plain, False), (self.agent, False)):
            menu = self.env["ir.ui.menu"].with_user(user).load_menus(True)
            self.assertEqual(events.id in menu.get(root.id, {}).get("children", []), can_debug)
            if user == self.agent:
                self.assertNotIn(root.id, menu)

    def test_debug_is_opt_in_and_scoped(self):
        self.assertEqual(self.route.debug_level, "off")
        self.route.with_user(self.admin).write({"debug_level": "full"})
        for user in (self.agent, self.plain, self.outside):
            with self.assertRaises(AccessError), self.env.cr.savepoint():
                self.route.with_user(user).write({"debug_level": "basic"})
            with self.assertRaises(AccessError), self.env.cr.savepoint():
                self.route.with_user(user).write({"debug_level": "off"})
        row = self.events.create(self.sample)
        self.assertTrue(row.with_user(self.admin).read(["event"]))
        for user in (self.agent, self.plain, self.outside):
            with self.assertRaises(AccessError):
                row.with_user(user).read(["archive"])
        with self.assertRaises(AccessError):
            row.with_user(self.admin).unlink()
        self.box.write({"user_ids": [(3, self.admin.id)]})
        with self.assertRaises(AccessError):
            row.with_user(self.admin).read(["payload"])

    def test_sanitized_archive_and_inline_data(self):
        event = self.event()
        event.update(headers={"X-Webhook-Hmac": "PRIVATE"}, metadata={"secret": "PRIVATE"})
        event["payload"]["nested"] = [
            {
                "API_KEY": "PRIVATE",
                "QrCode": "PRIVATE",
                "authorization": "PRIVATE",
                "AccessToken": "PRIVATE",
                "other": "Bearer PRIVATE",
            }
        ]
        row = self.events.create(
            dict(self.sample, **_details(self.route, event, {"native_id": "K", "name": "Visitor"}))
        )
        data = gzip.decompress(base64.b64decode(row.archive))
        self.assertNotIn(b"PRIVATE", data)
        self.assertIn(b"QUJDRA==", data)
        self.assertEqual(json.loads(row.normalized)["name"], "Visitor")
        self.assertEqual(json.loads(row.payload)["payload"]["media"]["data"], "QUJDRA==")
        self.assertFalse(
            self.env["ir.attachment"]
            .sudo()
            .search_count([("res_model", "=", row._name), ("res_id", "=", row.id)])
        )

    def test_no_group_content_or_temporary_content(self):
        event = self.event()
        payload = event["payload"]
        payload["from"] = "12077701@g.us"
        payload["_data"]["Info"].update(IsGroup=True, Chat=payload["from"])
        self.assertFalse(_details(self.route, event, {}))
        for flag in ("IsViewOnce", "IsEphemeral", "viewOnceMessageV2", "expiration"):
            with self.assertRaises(ValueError):
                _clean({"nested": [{flag: True}]})
        self.assertFalse(_details(self.route, dict(event, event="session.status"), {}))

    def test_basic_no_body_and_error_does_not_trigger_http(self):
        trace = dict(
            level="basic",
            connection=self.route,
            raw=json.dumps(self.event()).encode(),
            error="KeyError",
        )
        with patch.object(type(self.events), "_schedule") as schedule:
            _snapshot(trace, 400, 11.2)
            values, level = schedule.call_args.args
            self.assertEqual((values["result"], level), ("error", "basic"))
            self.assertNotIn("archive", values)
            self.assertNotIn("push_name", values)
            self.assertEqual(values["reason"], "KeyError")

    def test_storage_failure_cannot_escape(self):
        with patch.object(
            type(self.env.registry), "cursor", side_effect=RuntimeError("unavailable")
        ) as opening:
            _store(self.env.registry, self.sample, "errors")
            opening.assert_not_called()
            _store(self.env.registry, self.sample, "full")
            opening.assert_called_once()
            _store(self.env.registry, self.sample, "errors", rollback=True)
            self.assertEqual(opening.call_count, 2)

    def test_expire_only_debug_by_insertion_time(self):
        msg = self.box._receive("direct:1", "Demo", "Original", "one")
        old, new = self.events.create([dict(self.sample, message_ref=msg.id), self.sample])
        self.env.cr.execute(
            "UPDATE cc_debug_event SET create_date=%s WHERE id=%s",
            [fields.Datetime.now() - timedelta(days=31), old.id],
        )
        self.events._purge()
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.assertTrue(msg.exists())
        self.assertIn("Original", msg.body)
        self.assertEqual(self.events._purge(), 0)
        cron = self.env.ref("contact_center_debug.cron_cleanup")
        self.assertEqual((cron.interval_type, cron.interval_number), ("days", 1))
