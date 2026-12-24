# License AGPL-3.0-or-later
from datetime import datetime, timedelta

from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from ..history_search import PAGE


@tagged("post_install", "-at_install")
class TestHistorySearch(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.agent = new_test_user(cls.env, login="cc_history", groups="contact_center.group_agent")
        cls.box = cls.env["cc.inbox"].sudo().create(dict(name="History", user_ids=[(4, cls.agent.id)]))
        cls.ch = cls.box._receive("demo:1", "Visitor", "Newest", "start").cc_channel_id
        cls.panel = cls.box.with_user(cls.agent)
        cls.day = datetime(2026, 1, 14, 12)

    def add(self, text, direction="in", when=None):
        return self.ch._cc_add(text, direction, occurred_at=when or self.day)

    def test_results_before_recent_page_and_context_preserve_state(self):
        older = [self.add(str(i)) for i in range(12)]
        text = "x" * 200 + "São João" + "y" * 200
        target = self.add(text, "note")
        newer = [self.add(str(i)) for i in range(65)]
        state = self.panel.get_panel()
        cid = self.ch.id
        self.assertNotIn(target.id, [r["id"] for r in self.panel.get_messages(cid)])
        page = self.panel.search_history(cid, " SAO JOAO ")
        item, = page["items"]
        self.assertEqual((item["id"], item["direction"]), (target.id, "note"))
        self.assertEqual(item["parts"], ["…" + "x" * 70, "São João", "y" * 100 + "…"])
        self.assertNotIn("body", item)
        window = self.panel.history_context(cid, target.id, "são joão")
        self.assertEqual([r["id"] for r in window], [m.id for m in older[-10:] + [target] + newer[:10]])
        self.assertEqual("".join(window[10]["parts"]), text)
        self.assertEqual(self.panel.get_panel(), state)
        self.assertFalse(self.ch._cc_active(self.agent))

    def test_literal_plaintext_and_decomposed_spelling(self):
        text = "Praça 25%_A <script> & CAFE\u0301 + \\ *"
        msg = self.add(text)
        self.add("Praça 25xxA original")
        for term, matched in [("25%_A", "25%_A"), ("<script> &", "<script> &"),
                              ("café", "CAFE\u0301"), ("\\ *", "\\ *")]:
            item, = self.panel.search_history(self.ch.id, term)["items"]
            self.assertEqual(item["id"], msg.id)
            self.assertEqual(item["parts"][1], matched)
            self.assertEqual("".join(item["parts"]), msg._cc_text())
        self.assertFalse(self.panel.search_history(self.ch.id, "amp;")["items"])

    def test_cursor_matches_date_and_id_despite_arrivals_and_revocation(self):
        old = [self.add("match") for _ in range(PAGE + 2)]
        late = self.add("match", when=self.day - timedelta(hours=1))
        page = self.panel.search_history(self.ch.id, "match")
        self.assertEqual([m["id"] for m in page["items"]], [m.id for m in old[:1:-1]])
        self.assertEqual(page["next"], old[2].id)
        self.add("match")
        old[2].cc_revoked = True
        page = self.panel.search_history(self.ch.id, "match", before=page["next"])
        self.assertEqual([m["id"] for m in page["items"]], [old[1].id, old[0].id, late.id])
        self.assertFalse(page["next"])

    def test_record_rules_apply_before_the_page_limit(self):
        visible = self.add("match")
        hidden = [self.add("match") for _ in range(PAGE + 1)]
        self.env["ir.rule"].sudo().create({
            "name": "Only one search result",
            "model_id": self.env.ref("mail.model_mail_message").id,
            "domain_force": repr([("id", "not in", [msg.id for msg in hidden])]),
        })
        page = self.panel.search_history(self.ch.id, "match")
        self.assertEqual([m["id"] for m in page["items"]], [visible.id])
        self.assertFalse(page["next"])
        with self.assertRaises(AccessError):
            self.panel.history_context(self.ch.id, hidden[0].id)

    def test_access_scope_and_edited_or_deleted_results(self):
        msg = self.add("secret")
        foreign = self.box._receive("demo:2", "Other", "secret", "foreign")
        other = self.box.sudo().create({"name": "Private"})._receive("demo:3", "Other", "secret", "hidden")
        for query in ("", " ", "x" * 129, "%\x00", [], False):
            with self.assertRaises(ValidationError):
                self.panel.search_history(self.ch.id, query)
        for mid in (foreign.id, other.id, "1", None, True, -1):
            with self.assertRaises(AccessError):
                self.panel.search_history(self.ch.id, "secret", mid)
            with self.assertRaises(AccessError):
                self.panel.history_context(self.ch.id, mid, "secret")
        with self.assertRaises(AccessError):
            self.panel.search_history(other.cc_channel_id.id, "secret")
        self.assertIn(msg.id, [r["id"] for r in self.panel.history_context(self.ch.id, msg.id)])
        with self.assertRaises(AccessError):
            self.panel.history_context(self.ch.id, foreign.id)
        msg.body = "new wording"
        with self.assertRaises(AccessError):
            self.panel.history_context(self.ch.id, msg.id, "secret")
        msg.cc_revoked = True
        self.assertFalse(self.panel.search_history(self.ch.id, "new wording")["items"])
        target = self.add("new wording")
        window = self.panel.history_context(self.ch.id, target.id, "new wording")
        self.assertFalse(next(m["body"] for m in window if m["id"] == msg.id))
        self.box.write({"user_ids": [(3, self.agent.id)]})
        with self.assertRaises(AccessError):
            self.panel.sudo().search_history(self.ch.id, "new wording")
        with self.assertRaises(AccessError):
            self.panel.history_context(self.ch.id, target.id, "new wording")
