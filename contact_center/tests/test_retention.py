# License AGPL-3.0-or-later
from datetime import timedelta

from dateutil.relativedelta import relativedelta
from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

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
        values = sim.default_get(["box_id", "direct_months", "group_days"])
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
