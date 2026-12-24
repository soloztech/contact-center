# License AGPL-3.0-or-later
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from dateutil.relativedelta import relativedelta
from odoo import SUPERUSER_ID, fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from .. import retention, retention_log
from ..media import prepare_file


@tagged("post_install", "-at_install")
class TestRetention(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        groups = "contact_center.group_agent,contact_center.group_manager"
        cls.manager = new_test_user(cls.env, login="preview", groups=groups)
        cls.box = (
            cls.env["cc.inbox"].sudo().create({"name": "Team", "user_ids": [(4, cls.manager.id)]})
        )
        cls.panel = cls.box.with_user(cls.manager)
        cls.now = fields.Datetime.now()
        cls.label = cls.env["cc.label"].sudo().create({"name": "Keep"})
        cls.before = cls.now - timedelta(days=30)
        cls.closed = cls.now - relativedelta(months=12)
        cls.pdf = prepare_file(b"%PDF-1.5\nexample\n%%EOF", "sample.pdf")

    def counts(self, keep=False):
        return self.panel._retention_counts(
            self.before, self.closed, self.label if keep else self.label.browse()
        )

    def group(self):
        return self.box._new_channel("Group", {"group-id"}, group=True)

    def test_assigned_manager_only(self):
        for role in ("group_agent", "group_manager"):
            user = new_test_user(self.env, login=role, groups="contact_center." + role)
            self.box.write({"user_ids": [(4, user.id)]})
            with self.assertRaises(AccessError):
                self.box.with_user(user).action_retention_preview()
        action = self.panel.action_retention_preview()
        sim = (
            self.env[action["res_model"]].with_user(self.manager).with_context(**action["context"])
        )
        values = sim.default_get(["box_id", "retention_direct_days", "retention_group_days",
                                  "retention_direct_media_days", "retention_group_media_days"])
        self.assertIn("filestore", sim.new(values).summary)
        self.box.user_ids = False
        with self.assertRaises(AccessError):
            sim.new(values).summary
        self.box.write({"active": False, "user_ids": [(4, self.manager.id)]})
        with self.assertRaises(AccessError):
            self.panel.with_context(active_test=False).action_retention_preview()

    def test_selection_is_scoped_to_current_company_and_box(self):
        foreign = self.env["res.company"].sudo().create({"name": "Company B"})
        self.manager.sudo().write({"company_ids": [(4, foreign.id)]})
        panel = self.panel.with_context(allowed_company_ids=[foreign.id, self.box.company_id.id])
        with self.assertRaises(AccessError):
            panel.action_retention_preview()
        other = self.box.copy({"name": "Other team", "user_ids": [(4, self.manager.id)]})
        other._receive("x", "X", "Other box", "private")
        self.assertFalse(self.counts()[False])

    def test_reopen_does_not_postpone_closed_episode(self):
        old = self.closed - timedelta(days=2)
        msg = self.box._receive("p", "P", "Closed", "a", occurred_at=old)
        ch = msg.cc_channel_id
        self.panel.perform(ch.id, "join")
        self.panel.perform(ch.id, "note", "Internal")
        self.panel.perform(ch.id, "resolve")
        msg.cc_episode_id.write({"opened_at": old, "closed_at": old + timedelta(days=1)})
        self.box._receive("p", "P", "Reopened", "b", occurred_at=self.now)
        self.box._receive("p", "P", "Imported", "c", occurred_at=old, origin="import")
        self.assertEqual(self.counts()[False], {"candidate": 1, "excluded": 1, "undated": 2})
        self.assertNotEqual(ch.cc_episode_id, msg.cc_episode_id)
        msg.cc_episode_id.closed_at = self.closed
        self.assertEqual(self.counts()[False]["recent"], 1)

    def test_group_age_hold_and_unresolved_delivery(self):
        g = self.group()
        for days in (96, 42, 9, 1):
            g._cc_add(
                "Photo", "out", native_id=str(days), occurred_at=self.now - timedelta(days=days)
            )
        g._cc_add("Waiting", "out", occurred_at=self.closed).cc_state = "uncertain"
        g._cc_add("Revoked", "out", occurred_at=self.closed).cc_revoked = True
        g.cc_tag_ids = [(4, self.label.id)]
        for days, expected in [(7, 3), (30, 2), (90, 1)]:
            self.before = self.now - timedelta(days=days)
            rows = self.counts()[True]
            self.assertEqual(rows["candidate"], expected)
            self.assertEqual(rows["pending"], 1)
            self.assertEqual(rows["excluded"], 1)
        self.assertEqual(self.counts(keep=True)[True], {"protected": 5, "excluded": 1})
        self.assertEqual(self.counts()[True]["candidate"], 1)

    def test_native_filestore_same_bytes_and_outside_document(self):
        g = self.group()
        a = g._cc_add("A", "out", native_id="A", occurred_at=self.closed)
        b = g._cc_add("B", "out", native_id="B", occurred_at=self.closed)
        for msg in (a, b):
            msg._cc_attach(self.pdf)
        size = len(self.pdf["raw"])
        counts = self.counts()
        self.assertEqual(counts[True]["files"], 2)
        self.assertEqual(counts[True]["bytes"], 2 * size)
        if a.attachment_ids.store_fname:
            self.assertEqual(counts[None], {"exclusive": 1, "bytes": size})
        original = (
            self.env["ir.attachment"]
            .sudo()
            .create(
                {
                    "name": "original.pdf",
                    "raw": self.pdf["raw"],
                    "res_model": "res.partner",
                    "res_id": self.manager.partner_id.id,
                }
            )
        )
        self.assertEqual(self.counts()[None], {"exclusive": 0})
        self.assertEqual(original.raw, a.attachment_ids.raw)
        self.assertTrue(b.attachment_ids.exists())

    def test_shared_message_link_is_not_exclusive(self):
        g = self.group()
        msg = g._cc_add("A", "out", native_id="A", occurred_at=self.closed)
        msg._cc_attach(self.pdf)
        newer = g._cc_add("B", "out", native_id="B", occurred_at=self.now)
        newer.write({"attachment_ids": [(4, msg.attachment_ids.id)]})
        self.assertFalse(self.counts()[True].get("files"))
        self.assertEqual(self.counts()[None]["exclusive"], 0)

    def test_confirm_saved_policy_preview_and_pause_after_edit(self):
        self.panel.write({"retention_direct_media_days": 7, "retention_group_days": 90,
                          "retention_keep_label_id": self.label.id})
        action = self.panel.action_retention_preview()
        sim = self.env[action["res_model"]].with_user(self.manager).with_context(**action["context"])
        wizard = sim.create({})
        self.assertEqual(wizard.retention_direct_media_days, 7)
        self.assertEqual(wizard.keep_label_id, self.label)
        self.assertFalse(self.box.retention_enabled)
        self.panel.write({"retention_group_days": 30})
        with self.assertRaises(ValidationError):
            wizard.action_enable()
        wizard = sim.with_context(**self.panel.action_retention_preview()["context"]).create({})
        wizard.action_enable()
        self.assertTrue(self.box.retention_enabled)
        self.panel.retention_direct_media_days = 20
        self.assertFalse(self.box.retention_enabled)
        with self.assertRaises(ValidationError):
            wizard.action_enable()
        sim.with_context(**self.panel.action_retention_preview()["context"]).create({}).action_enable()
        self.panel.action_pause_retention()
        self.assertFalse(self.box.retention_enabled)
        self.assertEqual(self.box.retention_direct_media_days, 20)

    def test_preview_separates_open_media_from_text(self):
        msg = self.box._receive("open", "Guest", "Caption", "file", occurred_at=self.closed)
        msg._cc_attach(self.pdf)
        counts = self.panel._retention_counts(None, None, self.label.browse(), None, self.before)
        self.assertEqual(counts[False]["media"], 1)
        self.assertEqual(counts[False]["files"], 1)
        self.assertNotIn("candidate", counts[False])
        self.assertEqual(msg._cc_file().raw, self.pdf["raw"])
        self.assertFalse(msg.cc_expired or msg.cc_media_expired)

    def test_reapply_retention_offline(self):
        group = self.group()
        old = group._cc_add("Sensitive caption", "out", native_id="Remote key", occurred_at=self.closed)
        old._cc_attach(self.pdf)
        direct = self.box._receive("x", "X", "Keep", "file", occurred_at=self.closed)
        direct._cc_attach(self.pdf)
        untouched = group._cc_add("Unchanged", "out", native_id="keep")
        with self.assertRaises(AccessError):
            self.panel._reapply_retention()
        admin = self.box.with_user(SUPERUSER_ID)
        with patch.object(retention, "tools") as config:
            config.config = {"http_enable": True, "max_cron_threads": 0}
            with self.assertRaises(ValidationError):
                admin._reapply_retention()
        with TemporaryDirectory() as tmp, patch.object(retention, "tools") as config:
            config.config = {"http_enable": False, "max_cron_threads": 0}
            folder = Path(tmp) / "journal" / "fixture"
            with patch.object(retention_log, "directory", return_value=folder):
                with self.assertRaises(FileNotFoundError):
                    admin._reapply_retention()
                with self.assertRaisesRegex(RuntimeError, "restore"), self.env.cr.savepoint():
                    self.box.write({"retention_enabled": True, "retention_group_days": 5,
                                    "retention_direct_media_days": 5})
                    _, entries = self.box._run_retention_batch()
                    self.assertEqual(len(entries), 2)
                    self.assertTrue(old.cc_expired and direct.cc_media_expired)
                    raise RuntimeError("restore")
                self.assertFalse(self.box.retention_enabled)
                self.assertTrue(old.attachment_ids and direct.attachment_ids)
                pending = retention_log.prepare(folder, entries)
                self.assertFalse(pending.stat().st_mode & 0o077)
                self.assertNotIn("Sensitive", pending.read_text())
                self.assertNotIn("Remote key", pending.read_text())
                with self.assertRaises(ValueError):
                    admin._reapply_retention()
                retention_log.publish(pending)
                self.assertEqual(admin._reapply_retention(), {"applied": 2, "missing": 0})
                self.assertEqual(admin._reapply_retention(), {"applied": 0, "missing": 0})
                self.assertTrue(old.cc_expired and not old.body)
                self.assertTrue(direct.cc_media_expired and not direct.cc_expired)
                self.assertFalse(old.attachment_ids or direct.attachment_ids)
                self.assertEqual(direct._cc_text(), "Keep")
                self.assertEqual(untouched._cc_text(), "Unchanged")

    def test_reapply_retention_integrity_and_scope(self):
        admin = self.box.with_user(SUPERUSER_ID)
        msg = self.group()._cc_add("Preserved", "out", native_id="a")
        self.assertNotEqual(retention_log.directory(admin.env), retention_log.directory(admin.env, "other-db"))
        with TemporaryDirectory() as tmp, patch.object(retention, "tools") as config:
            config.config = {"http_enable": False, "max_cron_threads": 0}
            folder = Path(tmp) / "journal" / "fixture"
            pending = retention_log.prepare(folder, [(msg.id, "other-identity", False)])
            retention_log.publish(pending)
            with patch.object(retention_log, "directory", return_value=folder):
                with self.assertRaises(ValidationError):
                    admin._reapply_retention()
                pending.with_suffix(".json").write_bytes(b"[]")
                with self.assertRaises(ValueError):
                    admin._reapply_retention()
                self.assertEqual(msg._cc_text(), "Preserved")
