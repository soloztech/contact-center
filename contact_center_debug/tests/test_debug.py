# License AGPL-3.0-or-later
from datetime import timedelta
from unittest.mock import Mock, patch

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from ..events import _store
from ..monitor import _TRACE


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
        cls.sample = dict(box_id=cls.box.id, provider="Test", session="lab", event="webhook", result="ignored")

    def test_debug_menus_remain_restricted(self):
        root = self.env.ref("contact_center.menu_technical")
        events = self.env.ref("contact_center_debug.menu_events")
        self.assertEqual(events.parent_id, root)
        for user, can_debug in ((self.admin, True), (self.plain, False), (self.agent, False)):
            menu = self.env["ir.ui.menu"].with_user(user).load_menus(True)
            self.assertEqual(events.id in menu.get(root.id, {}).get("children", []), can_debug)
            if user == self.agent:
                self.assertNotIn(root.id, menu)

    def test_debug_is_scoped(self):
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

    def test_shared_menus_and_cleanup(self):
        for menu in ("menu_events_inbound", "menu_events_receipts", "menu_events_media"):
            self.assertEqual(self.env.ref("contact_center_debug." + menu).parent_id,
                             self.env.ref("contact_center.menu_records"))
        self.events._purge()
        with self.assertRaises(PermissionError):
            self.events.with_user(self.admin)._purge()

    def test_generic_webhook_and_privacy(self):
        link = self.env["cc.connection"].sudo().create(dict(
            box_id=self.box.id, provider="fixture", network="test", account="local",
        ))
        adapter = self.env["cc.adapter"].sudo().browse(1)
        request = Mock(headers={"token": "PRIVATE"})
        request.get_data.return_value = b"PRIVATE"
        model = type(adapter)
        receive = Mock(return_value=None)
        with patch.multiple(
            model, create=True, id=1, _provider="fixture", _cc_provider_label="Test",
            box_id=self.box, connection_id=link, enabled=True, session="demo",
            _receive_webhook=receive,
        ), patch.object(type(self.events), "_schedule") as schedule:
            self.assertEqual(adapter._handle_webhook(request), 204)
            schedule.assert_not_called()
            link.debug_level = "full"
            adapter.invalidate_recordset(["debug_level"])
            for error, status in [(None, 204), (PermissionError(), 403), (ValueError("PRIVATE"), 400)]:
                schedule.reset_mock()
                receive.side_effect = error
                self.assertEqual(adapter._handle_webhook(request), status)
                self.assertIsNone(_TRACE.get())
                if status == 403:
                    schedule.assert_not_called()
                    continue
                schedule.assert_called_once()
                values, level = schedule.call_args.args
                self.assertEqual(level, "full")
                self.assertEqual(values["result"], "accepted" if not error else "error")
                self.assertNotIn("archive", values)
                self.assertNotIn("PRIVATE", str(values))
            receive.side_effect = None
            schedule.side_effect = RuntimeError()
            self.assertEqual(adapter._handle_webhook(request), 204)
            self.assertEqual(receive.call_count, 5)
