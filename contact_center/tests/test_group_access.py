# License AGPL-3.0-or-later
from unittest.mock import Mock, patch

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user


@tagged("post_install", "-at_install")
class TestGroupAccess(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.manager = new_test_user(
            cls.env, login="directory_manager",
            groups="contact_center.group_agent,contact_center.group_manage_groups",
        )
        cls.box = cls.env["cc.inbox"].sudo().create({
            "name": "Team", "user_ids": [(4, cls.manager.id)],
        })
        cls.panel = cls.box.with_user(cls.manager)

    def test_standalone_directory_and_local_block(self):
        key = "fixture:room:42"
        source = Mock()
        source._cc_group_page.return_value = ({key: "Room"}, False)
        source._can_send.return_value = False
        with patch.object(type(self.box), "_group_sources", return_value={self.box.id: source}):
            self.assertTrue(self.panel.get_panel()["boxes"][0]["can_manage_groups"])
            source._cc_group_page.assert_not_called()
            page = self.panel.group_directory(self.box.id)
            self.assertFalse(page["can_reply"])
            self.assertEqual(page["rows"][0]["key"], key)
            with self.assertRaises(AccessError):
                self.panel.set_group_access(self.box.id, key, "reply", "selected", "auto")
            self.assertFalse(self.box._group_record(key))
            self.panel.set_group_access(self.box.id, key, "receive", "selected", "auto")
            source._cc_bind_group.assert_called_once()
            self.assertFalse(self.panel.get_panel()["conversations"])
            policy = self.box._admit_group(key, "Room", fields.Datetime.now())
            self.assertEqual(policy.mode, "receive")
            guest = self.env["mail.guest"].sudo().create({"name": "Guest", "cc_box_id": self.box.id})
            msg = self.box._receive(key, "Room", "Hello", "m1", group=True, participant=guest)
            channel = msg.cc_channel_id
            source.reset_mock()
            self.panel.set_group_access(self.box.id, key, "off", "selected", "receive",
                                        channel_id=channel.id)
            self.assertEqual(policy.mode, "off")
            self.assertFalse(self.box._admit_group(key, "Room", fields.Datetime.now()))
            self.assertEqual(self.panel.get_messages(channel.id)[0]["body"], "Hello")
            source._cc_group_page.assert_not_called()
            source._cc_group_name.assert_not_called()
            source._cc_cancel_groups.assert_called_once()

    def test_missing_source_invalid_window_and_private_records(self):
        self.assertFalse(self.panel.get_panel()["boxes"][0]["can_manage_groups"])
        with self.assertRaises(AccessError):
            self.panel.group_directory(self.box.id)
        for bad in (-1, True, 1, 100001):
            with self.assertRaises(ValidationError):
                self.panel.group_directory(self.box.id, bad)
        with self.assertRaises(AccessError):
            self.env["cc.group"].with_user(self.manager).search([])
        with self.assertRaises(AccessError):
            self.panel.write({"group_policy": "all"})

    def test_isolation_and_stale_policy(self):
        other = self.box.create({"name": "Another", "group_policy": "all"})
        key = "fixture:room:1"
        group = other._admit_group(key, "Other", fields.Datetime.now())
        self.assertEqual(group.mode, "auto")
        self.assertFalse(self.box._group_record(key))
        source = Mock()
        with patch.object(type(self.box), "_group_sources", return_value={self.box.id: source}):
            with self.assertRaises(UserError):
                self.panel.set_group_access(self.box.id, key, "receive", "all", "auto")
            source._cc_group_page.assert_not_called()
        self.assertFalse(self.box._group_record(key))
