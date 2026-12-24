# License AGPL-3.0-or-later
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user


@tagged("post_install", "-at_install")
class TestPersonal(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.a, cls.b, cls.other = [
            new_test_user(cls.env, login="personal_" + name, groups="contact_center.group_agent")
            for name in ("a", "b", "other")
        ]
        cls.box = cls.env["cc.inbox"].sudo().create({
            "name": "Blue", "user_ids": [(6, 0, (cls.a | cls.b).ids)],
        })
        cls.ch = cls.box._receive("first", "Alpha", "Question", "initial").cc_channel_id
        cls.second = cls.box._receive("second", "Beta", "Next", "another").cc_channel_id
        cls.panel = cls.box.with_user(cls.a)
        cls.panel.perform(cls.ch.id, "join")
        cls.args = (cls.ch.id, cls.ch.cc_episode_id.id)

    def test_pin_before_pagination_and_private(self):
        for i in range(50):
            self.box._receive("person%d" % i, "Visitor", "New", "evt%d" % i)
        page = self.panel.get_panel(filters={})
        self.assertNotIn(self.ch.id, [c["id"] for c in page["conversations"]])
        for _ in range(2):
            self.panel.perform(self.ch.id, "pin")
        data = self.panel.get_panel(filters={})
        self.assertEqual(data["total"], 52)
        self.assertEqual(data["views"], page["views"])
        self.assertEqual(data["conversations"][0]["id"], self.ch.id)
        self.assertTrue(data["conversations"][0]["pinned"])
        b = self.box.with_user(self.b)
        self.assertFalse(b.get_panel(self.ch.id, {})["focus"]["pinned"])
        self.assertFalse(self.panel.get_panel(self.ch.id, {"query": "Beta"})["focus"]["has_draft"])
        self.panel.perform(self.ch.id, "archive")
        self.assertEqual(self.panel.get_panel(filters={})["total"], 51)
        self.assertTrue(self.panel.get_panel(filters={"view": "archived"})["conversations"][0]["pinned"])
        self.panel.perform(self.ch.id, "unpin")
        self.assertFalse(self.panel.get_panel(filters={"view": "archived"})["conversations"][0]["pinned"])
        with self.assertRaises(AccessError):
            self.box.with_user(self.other).perform(self.ch.id, "pin")

    def test_draft_and_reminder_filters_are_personal(self):
        later = fields.Datetime.to_string(fields.Datetime.now() + timedelta(hours=3))
        self.panel.save_draft(*self.args, 0, "Only in my editor", True, "simulation")
        self.panel.set_reminder(*self.args, self.ch.cc_latest_id.id, later)
        both = {"drafts": True, "reminders": True}
        data = self.panel.get_panel(filters=both)
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["views"]["mine"], 1)
        self.assertTrue(data["conversations"][0]["has_reminder"])
        self.assertTrue(data["conversations"][0]["has_draft"])
        self.assertNotIn("Only in my editor", str(data))
        self.assertFalse(self.panel.get_panel(filters={"query": "Only in my editor"})["total"])
        for key in both:
            self.assertEqual(self.box.with_user(self.b).get_panel(filters={key: True})["total"], 0)
            with self.assertRaises(ValidationError):
                self.panel.get_panel(filters={key: 1})
        self.panel.save_draft(*self.args, 1, "", True, "simulation")
        self.assertEqual(self.panel.get_panel(filters=both)["total"], 0)
        self.assertEqual(self.panel.get_panel(filters={"reminders": True})["total"], 1)
        self.box._receive("first", "", "Back", "new")
        self.assertEqual(self.panel.get_panel(filters={"reminders": True})["total"], 0)

    def test_private_filters_require_current_membership_with_and_without_search(self):
        self.panel.perform(self.second.id, "join")
        self.box.with_user(self.b).perform(self.ch.id, "join")
        later = fields.Datetime.to_string(fields.Datetime.now() + timedelta(hours=2))
        for ch in (self.ch, self.second):
            args = (ch.id, ch.cc_episode_id.id)
            self.panel.save_draft(*args, 0, "Private", True, "simulation")
            self.panel.set_reminder(*args, ch.cc_latest_id.id, later)
        both = dict(drafts=True, reminders=True)
        self.assertEqual(self.panel.get_panel(filters=both)["total"], 2)
        found = self.panel.get_panel(filters=dict(both, query="Alpha"))
        self.assertEqual([row["id"] for row in found["conversations"]], self.ch.ids)
        # Leave the old preferences in place to exercise both membership checks.
        self.ch._cc_leave(self.a.id)
        for filters in (dict(drafts=True), dict(reminders=True), both):
            data = self.panel.get_panel(filters=filters)
            self.assertEqual(data["views"], {"all": 1, "mine": 1})
            self.assertEqual([row["id"] for row in data["conversations"]], self.second.ids)
            self.assertFalse(self.panel.get_panel(filters=dict(filters, query="Alpha"))["total"])

    def test_no_stale_personal_flag_after_transfer(self):
        self.panel.save_draft(*self.args, 0, "Private", False, "simulation")
        self.panel.perform(self.ch.id, "transfer", self.b.id)
        self.assertFalse(self.panel.get_panel(filters={"drafts": True})["total"])
        self.assertFalse(self.box.with_user(self.b).get_panel(filters={"drafts": True})["total"])

    def test_saved_criteria_backwards_compatible(self):
        base = dict(view="all", box=0, tags=[], kind="", start="", end="", unread=False, due=False)
        self.panel.save_filter("Old", base)
        criteria = dict(base, reminders=True, drafts=True)
        self.panel.save_filter("Both", criteria)
        self.assertEqual([r["criteria"] for r in self.panel.list_filters()], [criteria, base])
        with self.assertRaises(ValidationError):
            self.panel.save_filter("Unsafe", dict(base, drafts="yes"))

    def test_append_and_late_hint(self):
        with patch.object(type(self.box), "_notify_agents") as notify:
            self.box._receive("first", "", "Message", "new")
            notify.assert_called_once_with(list_only=True)
            notify.reset_mock()
            self.box._receive("first", "", "Late", "late",
                              occurred_at=self.ch.cc_latest_id.date - timedelta(seconds=5))
            notify.assert_called_once_with(list_only=False)
