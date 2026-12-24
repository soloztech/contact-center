# License AGPL-3.0-or-later
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from ..media import prepare_file


@tagged("post_install", "-at_install")
class TestExpiration(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        agent = new_test_user(cls.env, login="cc_expiration", groups="contact_center.group_agent")
        cls.box = cls.env["cc.inbox"].sudo().create({
            "name": "Expiration", "user_ids": [(4, agent.id)],
        })
        cls.panel = cls.box.with_user(agent)
        cls.now = fields.Datetime.now()
        cls.old = cls.now - timedelta(days=45)
        cls.pdf = prepare_file(b"%PDF-1.5\nfixture\n%%EOF", "fixture.pdf")

    def group(self, key="group"):
        return self.box._new_channel(key, {key}, group=True)

    def test_explicit_opt_in_and_box_scope(self):
        self.assertEqual(self.box.group_policy, "selected")
        self.assertFalse(self.box.retention_enabled)
        other = self.box.create({"name": "Another inbox"})
        msg, outside = [
            box._receive("group", "Group", "History", "same", direction="out",
                         group=True, occurred_at=self.old)
            for box in (self.box, other)
        ]
        self.box.retention_group_days = 30
        self.box._run_retention_batch()
        self.assertFalse(msg.cc_expired)
        self.box.retention_enabled = True
        self.box._run_retention_batch()
        self.assertTrue(msg.cc_expired)
        self.assertFalse(outside.cc_expired)
        self.assertEqual(outside._cc_text(), "History")
        self.assertFalse(other.retention_enabled)

    def test_invalid_policies_and_agent_access(self):
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.box.retention_enabled = True
        for name in ("direct", "group", "direct_media", "group_media"):
            with self.subTest(name=name), self.assertRaises(ValidationError), self.env.cr.savepoint():
                self.box.write({f"retention_{name}_days": -1})
        for vals in ({"group_policy": "none"}, {"retention_direct_days": 3}):
            with self.assertRaises(AccessError):
                self.panel.write(vals)
        self.box.write({"retention_enabled": True, "retention_group_days": 3})
        with self.assertRaises(AccessError):
            self.panel._run_retention_batch()

    def test_direct_expiration_follows_closed_episode_and_does_not_replay(self):
        msg = self.box._receive("guest", "Guest", "EraseContent", "first", occurred_at=self.old)
        ch = msg.cc_channel_id
        msg._cc_attach(self.pdf)
        file = msg._cc_file()
        self.panel.perform(ch.id, "join")
        self.panel.set_favorite(ch.id, msg.id, True)
        self.panel.perform(ch.id, "resolve")
        self.box.write({"retention_enabled": True, "retention_direct_days": 30})
        self.box._run_retention_batch()
        self.assertTrue(msg._cc_file())  # Old message, recently closed episode.
        msg.cc_episode_id.write({"opened_at": self.old, "closed_at": self.old + timedelta(days=1)})
        reply = self.box._receive("guest", "Guest", "New question", "second")
        reply.cc_quote_id = msg.id
        self.assertIn("EraseContent", str(self.panel.get_messages(ch.id)))
        self.box._run_retention_batch()
        self.assertTrue(msg.cc_expired and msg.cc_revoked)
        self.assertFalse(msg.body or msg.attachment_ids or file.exists())
        self.assertEqual(ch.cc_latest_id, reply)
        self.assertNotIn("EraseContent", str(self.panel.get_messages(ch.id)))
        self.assertFalse(self.panel.search_history(ch.id, "EraseContent")["items"])
        self.assertFalse(self.panel.list_favorites(ch.id)["items"])
        replay = self.box._receive("guest", "Guest", "EraseContent", "first", origin="recovery")
        self.assertEqual(replay, msg)
        self.assertFalse(replay.body)
        self.assertEqual(reply._cc_text(), "New question")

    def test_media_independent_of_message_and_open_episode(self):
        direct = self.box._receive("x", "Visitor", "Caption", "a", occurred_at=self.old)
        group = self.group()._cc_add("Group caption", "out", native_id="b", occurred_at=self.old)
        for msg in (direct, group):
            msg._cc_attach(self.pdf)
        self.box.write({
            "retention_enabled": True, "retention_direct_media_days": 7,
            "retention_group_media_days": 90,
        })
        self.box._run_retention_batch()
        self.assertEqual(direct._cc_text(), "Caption")
        self.assertTrue(direct.cc_media_expired)
        self.assertFalse(direct.cc_expired or direct.cc_revoked or direct.attachment_ids)
        self.assertEqual(direct.cc_media_state, "expired")
        self.assertFalse(self.panel.get_files(direct.cc_channel_id.id)["items"])
        with self.assertRaises(ValidationError):
            direct._cc_attach(self.pdf)
        self.assertEqual(group._cc_file().raw, self.pdf["raw"])
        self.box.retention_group_media_days = 7
        self.box._run_retention_batch()
        self.assertTrue(group.cc_media_expired)
        self.assertFalse(group.attachment_ids)
        self.assertEqual(group._cc_text(), "Group caption")
        self.box.retention_group_days = 30
        self.box._run_retention_batch()
        self.assertTrue(group.cc_expired)
        self.assertFalse(group.body)
        self.assertEqual(direct._cc_text(), "Caption")

    def test_media_keeps_shared_attachment_and_original(self):
        group = self.group()
        old = group._cc_add("Old", "out", native_id="old", occurred_at=self.old)
        old._cc_attach(self.pdf)
        file = old._cc_file()
        recent = group._cc_add("Recent", "out", native_id="new")
        recent.write({"attachment_ids": [(4, file.id)], "cc_media_kind": "pdf",
                      "cc_media_state": "ready"})
        original = self.env["ir.attachment"].sudo().create({
            "name": "original.pdf", "raw": self.pdf["raw"],
            "res_model": "res.partner", "res_id": self.panel.env.user.partner_id.id,
        })
        self.box.write({"retention_enabled": True, "retention_group_media_days": 7})
        self.box._run_retention_batch()
        self.assertFalse(old.attachment_ids)
        self.assertEqual(recent._cc_file(), file)
        self.assertEqual(file.raw, self.pdf["raw"])
        recent.date = self.old
        self.box._run_retention_batch()
        self.assertFalse(file.exists())
        self.assertEqual(original.raw, self.pdf["raw"])

    def test_hold_notes_and_pending_operations(self):
        label = self.env["cc.label"].sudo().create({"name": "Preserve content"})
        held = self.group("held")
        held.cc_tag_ids = [(4, label.id)]
        msg = held._cc_add("Protected", "out", native_id="a", occurred_at=self.old)
        msg._cc_attach(self.pdf)
        group = self.group()
        waiting = group._cc_add("Waiting", "out", occurred_at=self.old)
        waiting.cc_state = "uncertain"
        media = group._cc_add("Receiving", "out", native_id="b", occurred_at=self.old)
        media.write({"cc_media_kind": "pdf", "cc_media_state": "pending"})
        note = group._cc_add("Internal", "note", occurred_at=self.old)
        self.box.write({
            "retention_enabled": True, "retention_group_days": 30,
            "retention_group_media_days": 7, "retention_keep_label_id": label.id,
        })
        self.box._run_retention_batch()
        self.assertTrue(msg._cc_file())
        for item in (msg, waiting, media, note):
            self.assertFalse(item.cc_expired or item.cc_media_expired)
            self.assertTrue(item.body)
        held.cc_tag_ids = False
        self.box._run_retention_batch()
        self.assertTrue(msg.cc_expired)
        self.assertFalse(msg.attachment_ids)

    def test_batch_limit_and_strict_cutoff(self):
        group = self.group()
        cutoff = self.now - timedelta(days=30)
        old = [
            group._cc_add("Old", "out", native_id=str(i), occurred_at=self.old)
            for i in range(3)
        ]
        boundary = group._cc_add("Boundary", "out", native_id="edge", occurred_at=cutoff)
        self.box.write({"retention_enabled": True, "retention_group_days": 30})
        with patch.object(fields.Datetime, "now", return_value=self.now):
            for count in (2, 3, 3):
                self.box._run_retention_batch(limit=2)
                self.assertEqual(sum(m.cc_expired for m in old), count)
                self.assertFalse(boundary.cc_expired)
