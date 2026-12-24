# License AGPL-3.0-or-later
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user


@tagged("post_install", "-at_install")
class TestContinuity(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.a, cls.b, cls.other = [
            new_test_user(cls.env, login="continuity_" + name, groups="contact_center.group_agent")
            for name in ("a", "b", "other")
        ]
        cls.box = cls.env["cc.inbox"].sudo().create({
            "name": "Continuity", "user_ids": [(6, 0, (cls.a | cls.b).ids)],
        })
        cls.msg = cls.box._receive("person", "Guest", "Question", "initial")
        cls.ch = cls.msg.cc_channel_id
        cls.panel = cls.box.with_user(cls.a)
        cls.args = (cls.ch.id, cls.ch.cc_episode_id.id)
        cls.panel.perform(cls.ch.id, "join")

    def save(self, body="My note", revision=0):
        return self.panel.save_draft(*self.args, revision, body, True, "simulation")

    def test_private_draft(self):
        self.assertEqual(self.save(), 1)
        data = self.panel.get_draft(*self.args)
        self.assertEqual(data["body"], "My note")
        self.assertTrue(data["note"])
        self.assertEqual(self.ch.cc_latest_id, self.msg)
        self.assertTrue(self.ch.cc_due)
        with self.assertRaises(AccessError):
            self.box.with_user(self.b).get_draft(*self.args)
        self.panel.perform(self.ch.id, "invite", self.b.id)
        self.assertEqual(self.box.with_user(self.b).get_draft(*self.args), {"revision": 0})
        with self.assertRaises(AccessError):
            self.box.with_user(self.other).sudo().get_draft(*self.args)
        with self.assertRaises(AccessError):
            self.panel.env["cc.preference"].search([]).read(["draft_data"])
        for value in (["id"], "a" * 8001, "x\x00"):
            with self.assertRaises(ValidationError):
                self.save(value, 1)

    def test_draft_stale_tab_and_send(self):
        self.save()
        with self.assertRaises(UserError):
            self.save("obsolete")
        with self.assertRaises(UserError):
            self.panel.perform(self.ch.id, "note", "obsolete", episode_id=self.args[1], draft_revision=0)
        self.assertEqual(self.ch.cc_latest_id, self.msg)
        self.panel.perform(self.ch.id, "note", "My note", episode_id=self.args[1], draft_revision=1)
        self.assertNotIn("body", self.panel.get_draft(*self.args))
        with self.assertRaises(UserError):
            self.save("late save", 1)
        self.assertEqual(self.ch.cc_latest_id.cc_direction, "note")

    def test_note_before_first_autosave(self):
        values = dict(episode_id=self.args[1], draft_revision=0)
        self.panel.perform(self.ch.id, "note", "Fast", **values)
        latest = self.ch.cc_latest_id
        with self.assertRaises(UserError):
            self.save("late")
        with self.assertRaises(UserError):
            self.panel.perform(self.ch.id, "note", "Fast", **values)
        self.assertEqual(self.ch.cc_latest_id, latest)
        self.assertEqual(self.panel.get_draft(*self.args), {"episode": self.args[1], "revision": 1})

    def test_draft_lost_membership(self):
        self.save()
        self.panel.perform(self.ch.id, "transfer", self.b.id)
        with self.assertRaises(AccessError):
            self.panel.get_draft(*self.args)
        self.panel.perform(self.ch.id, "join")
        self.assertNotIn("body", self.panel.get_draft(*self.args))
        self.save()
        self.box.write({"user_ids": [(3, self.a.id)]})
        with self.assertRaises(AccessError):
            self.panel.get_draft(*self.args)
        self.box.write({"user_ids": [(4, self.a.id)]})
        self.panel.perform(self.ch.id, "join")
        self.assertNotIn("body", self.panel.get_draft(*self.args))

    def test_manual_reopen(self):
        self.save()
        self.panel.perform(self.ch.id, "resolve", self.msg.id)
        previous = self.msg.cc_episode_id
        with self.assertRaises(AccessError):
            self.box.with_user(self.other).perform(self.ch.id, "reopen", self.msg.id)
        with self.assertRaises(UserError):
            self.panel.perform(self.ch.id, "reopen", 0)
        self.panel.perform(self.ch.id, "reopen", self.msg.id)
        current = self.ch.cc_episode_id
        self.assertTrue(previous.closed_at)
        self.assertNotEqual(current, previous)
        self.assertEqual(self.ch._cc_active(self.box._eligible()), self.a)
        self.assertFalse(self.ch.cc_due)
        self.assertEqual(self.ch.cc_latest_id, self.msg)
        self.assertNotIn("body", self.panel.get_draft(self.ch.id, current.id))
        with self.assertRaises(AccessError):
            self.save("old", 1)
        with self.assertRaises(UserError):
            self.panel.perform(self.ch.id, "reopen", self.msg.id)
        self.panel.perform(self.ch.id, "note", "Back")
        rows = self.panel.get_messages(self.ch.id)
        self.assertEqual([r["episode_id"] for r in rows], [previous.id, current.id])
        self.assertFalse(self.ch.cc_due)
        self.box._receive("person", "Guest", "New", "later")
        self.assertTrue(self.ch.cc_due)
        self.assertEqual(self.ch.cc_episode_id, current)

    def test_inbound_wins(self):
        self.panel.perform(self.ch.id, "resolve", self.msg.id)
        incoming = self.box._receive("person", "Guest", "New", "later")
        with self.assertRaises(UserError):
            self.panel.perform(self.ch.id, "reopen", self.msg.id)
        self.assertEqual(self.ch.cc_episode_id, incoming.cc_episode_id)
        self.assertTrue(self.ch.cc_due)
        self.assertFalse(self.ch._cc_active(self.box._eligible()))
