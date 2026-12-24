# License AGPL-3.0-or-later
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user


@tagged("post_install", "-at_install")
class TestFollowup(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.a, cls.b, cls.c = [
            new_test_user(cls.env, login="cc_alert_" + login, groups="contact_center.group_agent")
            for login in ("first", "second", "outside")
        ]
        cls.box = cls.env["cc.inbox"].sudo().create({
            "name": "Inbox", "user_ids": [(6, 0, (cls.a | cls.b).ids)],
        })
        cls.ch = cls.box._receive("demo", "Customer", "Hello", "a").cc_channel_id
        cls.sender = cls.box.with_user(cls.a)
        cls.peer = cls.box.with_user(cls.b)
        cls.sender.perform(cls.ch.id, "join")
        cls.args = (cls.ch.id, cls.ch.cc_episode_id.id, cls.ch.cc_latest_id.id)
        cls.date = fields.Datetime.to_string(fields.Datetime.now() + timedelta(hours=2))

    def note(self, users):
        self.sender.perform(self.ch.id, "note", {"users": users, "text": "Internal only"})
        return self.ch.cc_latest_id

    def test_invitation_transfer_private_and_stale_dismissal(self):
        with patch.object(type(self.env["bus.bus"]), "_sendone") as sent:
            self.sender.perform(self.ch.id, "invite", self.b.id)
        alerts = [call.args for call in sent.call_args_list if call.args[1] == "cc.followup"]
        self.assertEqual(alerts, [(self.b.partner_id, "cc.followup", {})])
        self.assertFalse(self.sender.my_followups())
        self.assertFalse(self.box.with_user(self.c).my_followups())
        invitation = self.peer.my_followups()[0]["assignment"]
        self.assertEqual(invitation["kind"], "invite")
        self.assertNotIn("Hello", str(invitation))
        self.sender.perform(self.ch.id, "invite", self.b.id)
        self.assertEqual(self.peer.my_followups()[0]["assignment"], invitation)
        with self.assertRaises(AccessError):
            self.box.with_user(self.c).dismiss_assignment(self.ch.id, invitation["token"])
        self.sender.dismiss_assignment(self.ch.id, invitation["token"])
        self.assertEqual(self.peer.my_followups()[0]["assignment"], invitation)
        self.sender.perform(self.ch.id, "transfer", self.b.id)
        self.peer.dismiss_assignment(self.ch.id, invitation["token"])
        transfer = self.peer.my_followups()[0]["assignment"]
        self.assertEqual(transfer["kind"], "transfer")
        self.assertNotEqual(transfer["token"], invitation["token"])
        self.peer.dismiss_assignment(self.ch.id, transfer["token"])
        self.assertFalse(self.peer.my_followups())
        self.assertEqual(self.ch._cc_active(self.box._eligible()), self.b)
        self.assertEqual(self.ch.cc_latest_id.id, self.args[2])
        self.assertTrue(self.ch.cc_due)

    def test_notice_lifetime_and_revocation(self):
        self.sender.perform(self.ch.id, "invite", self.b.id)
        self.peer.set_reminder(*self.args, self.date)
        note = self.note([self.b.id])
        self.box._receive("demo", "Customer", "New", "subsequent")
        row, = self.peer.my_followups()
        self.assertEqual(row["assignment"]["kind"], "invite")
        self.assertFalse(row["when"])
        self.peer.perform(self.ch.id, "leave")
        row, = self.peer.my_followups()
        self.assertFalse(row["assignment"])
        self.assertEqual(row["mention"], note.id)
        self.sender.perform(self.ch.id, "invite", self.b.id)
        self.assertTrue(self.peer.my_followups()[0]["assignment"])
        self.box.write({"user_ids": [(3, self.b.id)]})
        self.assertFalse(self.peer.my_followups())
        self.box.write({"user_ids": [(4, self.b.id)]})
        self.assertFalse(self.peer.my_followups())

    def test_preferred_return_only_until_someone_joins(self):
        self.sender.perform(self.ch.id, "send", "Simulated")
        self.sender.perform(self.ch.id, "resolve")
        self.box._receive("demo", "Customer", "Old", "history", origin="import")
        self.assertFalse(self.sender.my_followups())
        self.box._receive("demo", "Customer", "Back", "return")
        self.assertFalse(self.peer.my_followups())
        alert = self.sender.my_followups()[0]["assignment"]
        self.assertEqual(alert["kind"], "return")
        self.assertEqual(alert["episode"], self.ch.cc_episode_id.id)
        self.assertFalse(self.ch._cc_active(self.box._eligible()))
        self.box._receive("demo", "Customer", "Back", "return")
        self.assertEqual(self.sender.my_followups()[0]["assignment"], alert)
        self.peer.perform(self.ch.id, "join")
        self.assertFalse(self.sender.my_followups())
        self.peer.perform(self.ch.id, "resolve")
        self.assertFalse(self.sender.my_followups())

    def test_private_alert_and_stale_ack(self):
        mails = self.env["mail.mail"].sudo().search_count([])
        with patch.object(type(self.env["bus.bus"]), "_sendone") as sent:
            first = self.note([self.b.id])
        alerts = [call.args for call in sent.call_args_list if call.args[1] == "cc.followup"]
        self.assertEqual(alerts, [(self.b.partner_id, "cc.followup", {})])
        self.assertEqual(self.env["mail.mail"].sudo().search_count([]), mails)
        self.assertTrue(first.is_internal)
        self.assertEqual(first.cc_direction, "note")
        self.assertIn("@" + self.b.name, first._cc_text())
        self.assertFalse(first.partner_ids)
        self.assertTrue(self.ch.cc_due)
        self.assertFalse(self.ch._cc_active(self.b))
        self.assertFalse(self.sender.my_followups())
        self.assertFalse(self.box.with_user(self.c).my_followups())
        item, = self.peer.my_followups()
        self.assertEqual(item["mention"], first.id)
        self.assertNotIn("Internal only", str(item))
        with self.assertRaises(AccessError):
            self.box.with_user(self.c).acknowledge_mention(self.ch.id, first.id)
        second = self.note([self.b.id])
        self.peer.acknowledge_mention(self.ch.id, first.id)
        self.assertEqual(self.peer.my_followups()[0]["mention"], second.id)
        self.peer.acknowledge_mention(self.ch.id, second.id)
        self.assertFalse(self.peer.my_followups())
        self.assertTrue(self.peer.get_panel()["conversations"][0]["unread"])

    def test_note_rechecks_audience(self):
        for users in ([self.a.id], [self.c.id]):
            with self.assertRaises(AccessError):
                self.note(users)
        for users in ([0], [True], [self.b.id] * 2, "name", [{}]):
            with self.assertRaises(ValidationError):
                self.note(users)
        self.sender.perform(self.ch.id, "note", "Unstructured @name")
        self.assertFalse(self.peer.my_followups())
        self.note([self.b.id])
        self.env["ir.rule"].sudo().create({
            "name": "Hide the note", "model_id": self.env.ref("mail.model_mail_message").id,
            "domain_force": "[('cc_direction', '!=', 'note')]",
        })
        self.assertFalse(self.peer.my_followups())
        with self.assertRaises(AccessError), self.env.cr.savepoint():
            self.note([self.b.id])

    def test_reminder_private_replace_and_cancel(self):
        with self.assertRaises(AccessError):
            self.peer.set_reminder(*self.args, self.date)
        for when in ("1999-12-12 12:30:00", "", True, 1, None, "bad"):
            with self.assertRaises(ValidationError):
                self.sender.set_reminder(*self.args, when)
        self.sender.set_reminder(*self.args, self.date)
        self.assertFalse(self.peer.my_followups())
        item, = self.sender.my_followups()
        self.assertEqual((item["id"], item["when"]), (self.ch.id, self.date))
        self.assertGreater(item["delay"], 0)
        self.assertEqual(self.ch.cc_latest_id.id, self.args[2])
        self.assertTrue(self.ch.cc_due)
        later = fields.Datetime.to_string(fields.Datetime.now() + timedelta(days=1))
        self.sender.set_reminder(*self.args, later, self.date)
        with self.assertRaises(UserError):
            self.sender.set_reminder(*self.args, False, self.date)
        self.sender.set_reminder(*self.args, False, later)
        self.assertFalse(self.sender.my_followups())

    def test_cancel_on_customer_not_note_import_or_replay(self):
        self.sender.set_reminder(*self.args, self.date)
        self.note([self.b.id])
        self.box._receive("demo", "Customer", "Replay", "a")
        self.box._receive("demo", "Customer", "Imported", "b", origin="import")
        self.assertTrue(self.sender.my_followups())
        self.box._receive("demo", "Customer", "New", "c")
        self.assertFalse(self.sender.my_followups())
        self.assertTrue(self.peer.my_followups())
        with self.assertRaises(UserError):
            self.sender.set_reminder(*self.args, self.date)

    def test_transfer_close_and_reopen(self):
        self.sender.set_reminder(*self.args, self.date)
        self.sender.perform(self.ch.id, "transfer", self.b.id)
        self.assertFalse(self.sender.my_followups())
        self.peer.set_reminder(*self.args, self.date)
        self.peer.perform(self.ch.id, "resolve")
        self.assertFalse(self.peer.my_followups())
        self.box._receive("demo", "Customer", "New", "b")
        self.peer.perform(self.ch.id, "join")
        with self.assertRaises(AccessError):
            self.peer.set_reminder(*self.args, self.date)
        self.assertFalse(self.peer.my_followups())

    def test_revoke_and_restore(self):
        self.peer.perform(self.ch.id, "join")
        self.peer.set_reminder(*self.args, self.date)
        note = self.note([self.b.id])
        item, = self.peer.my_followups()
        self.assertTrue(item["when"] and item["mention"])
        self.box.write({"user_ids": [(3, self.b.id)]})
        self.assertFalse(self.peer.my_followups())
        with self.assertRaises(AccessError):
            self.peer.acknowledge_mention(self.ch.id, note.id)
        self.box.write({"user_ids": [(4, self.b.id)]})
        self.assertFalse(self.peer.my_followups())
