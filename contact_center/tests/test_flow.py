# License AGPL-3.0-or-later
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user


@tagged("post_install", "-at_install")
class TestFlow(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.a, cls.b, cls.outside = [
            new_test_user(cls.env, login="flow_" + name, groups="contact_center.group_agent")
            for name in ("a", "b", "outside")
        ]
        cls.box = cls.env["cc.inbox"].sudo().create({
            "name": "Flow", "user_ids": [(6, 0, (cls.a | cls.b).ids)],
        })
        cls.ch = cls.box._receive("flow", "Flow", "Question", "first").cc_channel_id
        cls.panel = cls.box.with_user(cls.a)
        cls.other = cls.box.with_user(cls.b)
        cls.panel.perform(cls.ch.id, "join")
        cls.args = (cls.ch.id, cls.ch.cc_episode_id.id)
        cls.latest = cls.ch.cc_latest_id.id
        cls.future = fields.Datetime.now() + timedelta(hours=1)
        cls.until = fields.Datetime.to_string(cls.future)

    def test_movements_without_private_text_or_duplicate_entries(self):
        p, cid = self.panel, self.ch.id
        p.perform(cid, "join")
        p.perform(cid, "note", "private")
        p.perform(cid, "invite", self.b.id)
        p.perform(cid, "invite", self.b.id)
        self.other.perform(cid, "leave")
        p.perform(cid, "transfer", self.b.id)
        self.other.perform(cid, "resolve")
        p.perform(cid, "reopen", self.ch.cc_latest_id.id)
        rows = p.get_movements(cid)["rows"]
        self.assertEqual([r["action"] for r in rows], [
            "reopen", "resolve", "transfer", "leave", "invite", "join",
        ])
        self.assertEqual((rows[2]["actor"], rows[2]["target"]), (self.a.name, self.b.name))
        self.assertNotIn("private", str(rows))
        self.assertEqual(p.get_movements(cid, rows[3]["id"])["rows"], rows[4:])
        self.assertFalse(p.get_movements(cid)["more"])
        with self.assertRaises(AccessError):
            self.env["cc.movement"].with_user(self.a).search([])

    def test_priority_before_pagination_and_reset(self):
        for i in range(52):
            self.box._receive("flow%d" % i, "Visitor", "Next", "id%d" % i)
        second = self.panel.get_panel(filters={})["conversations"][1]
        self.panel.perform(second["id"], "join")
        self.panel.set_priority(second["id"], second["episode_id"], "high", "normal")
        self.panel.set_priority(*self.args, "urgent", "normal")
        first, high = self.other.get_panel(filters={})["conversations"][:2]
        self.assertEqual((first["id"], high["id"]), (self.ch.id, second["id"]))
        self.assertEqual((first["priority"], high["priority"]), ("urgent", "high"))
        third = self.other.get_panel(filters={})["conversations"][2]
        self.other.perform(third["id"], "pin")
        self.assertEqual(self.other.get_panel(filters={})["conversations"][0]["id"], third["id"])
        self.assertEqual(self.panel.get_movements(self.ch.id)["rows"][0]["priority"], "urgent")
        self.panel.perform(self.ch.id, "resolve")
        self.box._receive("flow", "Flow", "Back", "second")
        self.assertFalse(self.ch.cc_priority)
        self.assertEqual(self.other.get_movements(self.ch.id)["rows"][0]["action"], "return")
        with self.assertRaises(AccessError):
            self.panel.set_priority(*self.args, "high", "normal")

    def test_permissions_and_stale_changes(self):
        with self.assertRaises(AccessError):
            self.other.set_priority(*self.args, "urgent", "normal")
        with self.assertRaises(AccessError):
            self.other.set_snooze(*self.args, self.latest, self.until)
        with self.assertRaises(ValidationError):
            self.panel.set_priority(*self.args, "unsupported", "normal")
        self.panel.set_priority(*self.args, "high", "normal")
        with self.assertRaises(UserError):
            self.panel.set_priority(*self.args, "urgent", "normal")
        for value in (True, -1, "wrong", "2000-01-01 10:00:00"):
            with self.assertRaises(ValidationError):
                self.panel.set_snooze(*self.args, self.latest, value)
        self.panel.set_snooze(*self.args, self.latest, self.until)
        with self.assertRaises(UserError):
            self.panel.set_snooze(*self.args, self.latest, False)
        self.box.user_ids = [(3, self.a.id)]
        for denied in (self.panel, self.box.with_user(self.outside)):
            with self.assertRaises(AccessError):
                denied.get_movements(self.ch.id)
            with self.assertRaises(AccessError):
                denied.set_priority(*self.args, "normal", "high")
            with self.assertRaises(AccessError):
                denied.set_snooze(*self.args, self.latest, False, self.until)

    def test_personal_snooze_wakes_by_clock_without_job(self):
        self.panel.set_snooze(*self.args, self.latest, self.until)
        page = self.panel.get_panel(self.ch.id, {})
        self.assertEqual(page["total"], 0)
        self.assertGreater(page["next_wake"], 0)
        focused = self.panel.get_panel(self.ch.id, {"query": "No matching row"})
        self.assertGreater(focused["next_wake"], 0)
        self.assertEqual(page["views"]["snoozed"], 1)
        self.assertEqual(page["focus"]["snoozed_until"], self.until)
        self.assertFalse(self.other.get_panel(filters={})["conversations"][0]["snoozed_until"])
        self.assertEqual(self.panel.get_panel(filters={"view": "agent", "agent": self.a.id})["total"], 0)
        self.assertEqual(self.panel.get_panel(filters={"view": "snoozed"})["total"], 1)
        self.panel.save_filter("Later", dict(
            view="snoozed", box=0, tags=[], kind="", start="", end="", unread=False, due=False,
        ))
        with patch.object(fields.Datetime, "now", return_value=self.future):
            page = self.panel.get_panel(filters={"view": "mine"})
            self.assertEqual(page["next_wake"], 0)
            self.assertFalse(page["conversations"][0]["snoozed_until"])
            self.assertEqual(self.panel.get_panel(filters={"view": "snoozed"})["total"], 0)

    def test_wake_on_question_or_cancel_and_no_public_trace(self):
        self.panel.set_snooze(*self.args, self.latest, self.until)
        self.panel.set_snooze(*self.args, self.latest, False, self.until)
        self.assertEqual(self.panel.get_panel(filters={})["total"], 1)
        self.panel.set_snooze(*self.args, self.latest, self.until)
        self.panel.perform(self.ch.id, "note", "Internal")
        self.assertEqual(self.panel.get_panel(filters={})["total"], 0)
        self.box._receive("flow", "Flow", "Back", "new")
        self.assertEqual(self.panel.get_panel(filters={})["unread"], 1)
        self.assertEqual(len(self.other.get_movements(self.ch.id)["rows"]), 1)
        with self.assertRaises(UserError):
            self.panel.set_snooze(*self.args, self.latest, self.until)

    def test_archive_leave_and_close_clear_snooze(self):
        for action in ("archive", "leave", "resolve"):
            self.panel.set_snooze(*self.args, self.latest, self.until)
            self.panel.perform(self.ch.id, action)
            self.assertFalse(self.panel._personal_pref(self.ch).snoozed_until)
            self.assertEqual(self.panel.get_panel(filters={"view": "snoozed"})["total"], 0)
            if action != "resolve":
                self.panel.perform(self.ch.id, "unarchive" if action == "archive" else "join")

    def test_default_company_is_used_for_actions(self):
        company = self.env["res.company"].sudo().create({"name": "AAA Other"})
        self.a.sudo().write({"company_ids": [(4, company.id)]})
        panel = self.panel.with_context({})
        self.assertEqual(panel.env.company, self.box.company_id)
        panel.perform(self.ch.id, "pin")
        with self.assertRaises(AccessError):
            panel.with_context(allowed_company_ids=[company.id]).perform(self.ch.id, "pin")

    def test_movements_page_is_stable_on_new_activity(self):
        for i in range(25):
            self.panel.perform(self.ch.id, "leave")
            self.panel.perform(self.ch.id, "join")
        first = self.panel.get_movements(self.ch.id)
        self.assertTrue(first["more"])
        self.assertEqual(len(first["rows"]), 50)
        self.panel.set_priority(*self.args, "high", "normal")
        second = self.panel.get_movements(self.ch.id, first["rows"][-1]["id"])
        self.assertFalse(second["more"])
        self.assertEqual([r["action"] for r in second["rows"]], ["join"])

    def test_transfer_wakes_assignee_and_preserves_team_priority(self):
        self.panel.perform(self.ch.id, "invite", self.b.id)
        self.panel.set_priority(*self.args, "high", "normal")
        self.other.set_snooze(*self.args, self.latest, self.until)
        self.panel.perform(self.ch.id, "transfer", self.b.id)
        row = self.other.get_panel(filters={"view": "mine"})["conversations"][0]
        self.assertEqual(row["priority"], "high")
        self.assertFalse(row["snoozed_until"])
        self.assertEqual(self.other.get_movements(self.ch.id)["rows"][0]["action"], "transfer")
