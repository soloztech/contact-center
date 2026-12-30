# License AGPL-3.0-or-later
import base64
import gzip
import hmac
import json
import os
from contextlib import nullcontext
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from .. import events
from ..events import _store
from ..waha import _TRACE, _clean, _details, _snapshot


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
                    groups="contact_center.group_agent,contact_center.group_manager," + groups,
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
            cls.env["cc.server"]
            .sudo()
            .create({"provider": "waha", "name": "Test", "url": "https://example.invalid"})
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

    def test_bot_message_and_receipt_only_record_the_reason(self):
        for event in (self.event(), self.receipt()):
            raw = event["payload"]["_data"]
            raw.get("Info", raw)["Chat"] = "990000000099@bot"
            trace = dict(level="full", connection=self.route, raw=json.dumps(event).encode())
            with patch.object(type(self.events), "_schedule") as schedule:
                _snapshot(trace, 204, 2.0)
            values, _level = schedule.call_args.args
            self.assertEqual(values["result"], "ignored")
            self.assertIn("bot", values["reason"])
            self.assertFalse({"archive", "external_ref", "event_ref", "chat", "sender"} & values.keys())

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

    def test_redaction_and_wrong_session(self):
        self.assertEqual(
            _clean({"texto": "Olá\x00 HTTPs://example.invalid/a Basic AbCd==", "A_pI-Key": "x"}),
            {"texto": "Olá [URL] [AUTH]"},
        )
        event = dict(self.receipt(), session="wrong")
        trace = dict(level="full", connection=self.route, raw=json.dumps(event).encode())
        with patch.object(type(self.events), "_schedule") as schedule:
            _snapshot(trace, 204, 2.0)
            schedule.assert_not_called()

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

    def test_paused_box_excludes_authorized_group_from_full_debug(self):
        event = self.event()
        payload = event["payload"]
        payload["from"] = "12077701@g.us"
        payload["_data"]["Info"].update(IsGroup=True, Chat=payload["from"])
        policy = self.env["cc.group"].sudo().create(dict(
            box_id=self.box.id, name="Team", key="whatsapp:pn:990000000001:group:12077701",
            mode="receive", since="2020-01-01 00:00:00",
        ))
        self.route._cc_bind_group(policy)
        self.assertIn("archive", _details(self.route, event, {}))
        self.box.group_policy = "none"
        self.assertFalse(_details(self.route, event, {}))
        self.assertIn("archive", _details(self.route, self.event(), {}))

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

    def test_errors_only_receipt_needs_no_message_for_rollback(self):
        trace = dict(
            level="errors", connection=self.route, raw=json.dumps(self.receipt()).encode(),
            event={"action": "message.ack"}, message=object(),
        )
        with patch.object(type(self.events), "_schedule") as schedule:
            _snapshot(trace, 204, 3.0)
        values, level = schedule.call_args.args
        self.assertEqual((values["event"], level), ("message.ack", "errors"))
        self.assertFalse({"archive", "state", "message_ref", "channel_ref"} & values.keys())

    def rejected(self, event, *, signature_ok=True, level="full"):
        # A signed but malformed body must never leak via full debug.
        self.route.with_user(self.admin).write({"debug_level": level})
        raw = json.dumps(event).encode()
        signature = hmac.digest(b"fixture", raw, "sha512").hex()
        headers = {"X-Webhook-Hmac": signature, "X-Webhook-Hmac-Algorithm": "sha512"}
        trace = {}
        token = _TRACE.set(trace)
        try:
            with patch.dict(os.environ, {self.route.secret_ref: "fixture"}):
                with self.assertRaises(ValueError if signature_ok else PermissionError):
                    self.route._ingest(raw if signature_ok else raw + b" ", headers)
        finally:
            _TRACE.reset(token)
        if not signature_ok:
            self.assertNotIn("error_ref", trace)
            return
        with patch.object(type(self.events), "_schedule") as schedule:
            _snapshot(trace, 400, 2.0)
            values, captured = schedule.call_args.args
        self.assertEqual((values["result"], captured), ("error", level))
        self.assertRegex(values["event_ref"], r"^retry-[0-9a-f]{32}$")
        self.assertFalse({"archive", "external_ref", "chat", "push_name", "sender"} & values.keys())
        for secret in ("PRIVATE", "@c.us", signature):
            self.assertNotIn(secret, str(values))
        return values

    def test_rejected_receipt_only_links_identical_authenticated_bodies(self):
        event = dict(self.receipt(), id="PRIVATE")
        receipt = event["payload"]["_data"]
        receipt["MessageIDs"] = ["other"]
        first = self.rejected(event)
        self.assertEqual(first["event"], "message.ack")
        self.assertIn("Receipt ID mismatch", first["reason"])
        self.assertEqual(self.rejected(event, level="errors")["event_ref"], first["event_ref"])
        self.rejected(event, signature_ok=False)
        receipt["IsFromMe"] = True
        second = self.rejected(event)
        self.assertIn("Receipt direction mismatch", second["reason"])
        self.assertNotEqual(first["event_ref"], second["event_ref"])
        event["payload"]["id"] = "true_990000000003@c.us_K"
        self.assertIn("Receipt peer mismatch", self.rejected(event)["reason"])

    def test_rejection_does_not_log_conversion_input_or_bad_address(self):
        event = self.event()
        event["timestamp"] = 1700000000000
        data = event["payload"]
        data["_data"]["Info"]["IsFromMe"] = False
        data["timestamp"] = "PRIVATE"
        self.assertEqual(self.rejected(event)["reason"], "ValueError")
        data["from"] = "PRIVATE"
        self.assertIn("Invalid direct address", self.rejected(event)["reason"])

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

    def receipt(self):
        event = self.event()
        event["event"] = "message.ack"
        peer = "990000000002@c.us"
        event["payload"] = {
            "from": peer, "fromMe": True, "ack": 3, "id": f"true_{peer}_K",
            "_data": dict(Chat=peer, IsGroup=False, IsFromMe=False, MessageIDs=["K"]),
        }
        return event

    def test_repeated_receipts_storage_and_limits(self):
        event = self.receipt()
        values = dict(self.sample, event="message.ack", message_ref=123, result="update")
        values.update(_details(self.route, event, {"native_id": "K", "direction": "out"}))
        # Use the test transaction so no trace or timeout survives this test.
        with patch.object(type(self.env.registry), "cursor", return_value=nullcontext(self.env.cr)):
            for _ in range(2):
                _store(self.env.registry, values, "full")
            _store(self.env.registry, values, "errors", rollback=True)
            with patch.object(events, "MAX_TABLE_BYTES", 0):
                _store(self.env.registry, values, "full")
        self.env.cr.execute("SELECT current_setting('lock_timeout'), current_setting('statement_timeout')")
        self.assertEqual(self.env.cr.fetchone(), ("300ms", "2s"))
        rows = self.events.search([("box_id", "=", self.box.id)], order="id")
        self.assertEqual(rows.mapped("result"), ["update", "update", "rollback", "update"])
        for row in rows[:3]:
            self.assertEqual(json.loads(row.payload)["event"], "message.ack")
            self.assertEqual(json.loads(row.normalized)["native_id"], "K")
        self.assertFalse(rows[2].message_ref)
        self.assertFalse(rows[3].archive)
        self.assertIn("10 GiB", rows[3].detail)

    def test_direct_receipt_debug_uses_metadata_only_from_the_message(self):
        msg = self.box._receive("direct:1", "Demo", "Original", "K", direction="out")
        msg.cc_state = "read"
        channel = msg.cc_channel_id
        event = self.receipt()
        trace = dict(
            level="full", connection=self.route, raw=json.dumps(event).encode(), message=msg,
            event=dict(action="message.ack", direction="out", state="read", native_id="K"),
        )
        for expired, media_expired in ((False, False), (True, False), (False, True)):
            msg.write(dict(cc_expired=expired, cc_media_expired=media_expired))
            # Flush related fields, then start with an empty request cache.
            self.env.invalidate_all()
            self.assertFalse(self.env.cache.contains(msg, msg._fields["body"]))
            self.assertFalse(self.env.cache.contains(channel, channel._fields["cc_latest_id"]))
            with patch.object(type(self.events), "_schedule") as schedule:
                _snapshot(trace, 204, 3.0)
                values, _level = schedule.call_args.args
            self.assertFalse(self.env.cache.contains(msg, msg._fields["body"]))
            self.assertFalse(self.env.cache.contains(channel, channel._fields["cc_latest_id"]))
            self.assertEqual(values["result"], "update")
            self.assertEqual((values["channel_ref"], values["state"]), (channel.id, "read"))
            if expired or media_expired:
                self.assertNotIn("archive", values)
                self.assertNotIn("channel_name", values)
            else:
                self.assertEqual(values["channel_name"], "Demo")
                self.assertNotIn(b"Original", gzip.decompress(base64.b64decode(values["archive"])))

    def test_active_retention_restricts_debug_to_metadata(self):
        self.box.write({"retention_enabled": True, "retention_direct_days": 30})
        trace = dict(level="full", connection=self.route, raw=json.dumps(self.event()).encode())
        with patch.object(type(self.events), "_schedule") as schedule:
            _snapshot(trace, 204, 2.0)
            values, _level = schedule.call_args.args
            self.assertNotIn("archive", values)
            self.assertNotIn("push_name", values)
            self.assertIn("retenção", values["detail"])
