# License AGPL-3.0-or-later
from unittest.mock import patch

from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from ..inbox import CHANNEL


@tagged("post_install", "-at_install")
class TestPanelPerf(TransactionCase):
    def test_bulk_read_keeps_channel_and_message_rules(self):
        user = new_test_user(self.env, login="cc_prefetch", groups="contact_center.group_agent")
        box = self.env["cc.inbox"].sudo().create({"name": "Team", "user_ids": [(6, 0, user.ids)]})
        panel = box.with_user(user)
        notes = [box._receive(str(i), "Guest", f"Needle {i}", str(i)) for i in range(4)]
        for note in notes:
            panel.perform(note.cc_channel_id.id, "join")
        # Even a membership must not restore a hidden channel or its last preview.
        for model, record in ((CHANNEL, notes[0].cc_channel_id), ("mail.message", notes[1])):
            self.env["ir.rule"].sudo().create({
                "name": "Exclude one record from the batch",
                "model_id": self.env["ir.model"]._get(model).id,
                "domain_force": str([("id", "!=", record.id)]),
            })
        self.env.invalidate_all()
        with patch.object(type(self.env.cr), "IN_MAX", 2):
            listing = panel.get_panel(filters={"view": "mine"})
            rows = {row["id"]: row for row in listing["conversations"]}
            self.assertEqual(set(rows), {n.cc_channel_id.id for n in notes[1:]})
            self.assertFalse(rows[notes[1].cc_channel_id.id]["preview"])
            self.assertEqual(rows[notes[2].cc_channel_id.id]["preview"], "Needle 2")
            found = panel.get_panel(filters={"query": "needle"})
            self.assertEqual(found["total"], 2)
        self.env.invalidate_all()
        self.assertEqual(panel.get_panel(filters={"view": "mine"}), listing)
        self.assertEqual(panel.get_panel(filters={"query": "needle"}), found)
