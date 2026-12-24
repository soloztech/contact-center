# License AGPL-3.0-or-later
from datetime import datetime

from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from ..history_search import PAGE


@tagged("post_install", "-at_install")
class TestFavorites(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.a, cls.b = [
            new_test_user(cls.env, login="cc_favorite_" + name, groups="contact_center.group_agent")
            for name in ("a", "b")
        ]
        cls.box = cls.env["cc.inbox"].sudo().create({
            "name": "Favorites", "user_ids": [(6, 0, (cls.a | cls.b).ids)],
        })
        cls.msg = cls.box._receive("user", "Guest", "Hello", "first")
        cls.ch = cls.msg.cc_channel_id
        cls.panel = cls.box.with_user(cls.a)
        cls.other = cls.box.with_user(cls.b)

    def test_personal_set_does_not_change_discuss_or_conversation(self):
        cid = self.ch.id
        before = self.panel.get_panel()
        for _ in range(2):
            self.assertTrue(self.panel.set_favorite(cid, self.msg.id, True))
        self.assertEqual(before, self.panel.get_panel())
        self.assertFalse(self.ch._cc_active(self.a))
        self.assertFalse(self.msg.starred_partner_ids)
        self.assertTrue(self.panel.get_messages(cid)[0]["favorite"])
        self.assertTrue(self.panel.search_history(cid, "hello")["items"][0]["favorite"])
        self.assertTrue(self.panel.history_context(cid, self.msg.id)[0]["favorite"])
        self.assertFalse(self.other.get_messages(cid)[0]["favorite"])
        self.assertFalse(self.other.list_favorites(cid)["items"])
        with self.assertRaises(AccessError):
            self.panel.env["cc.preference"].search([]).read(["favorite_message_ids"])
        self.other.set_favorite(cid, self.msg.id, True)
        for _ in range(2):
            self.assertFalse(self.panel.set_favorite(cid, self.msg.id, False))
        self.assertFalse(self.panel.list_favorites(cid)["items"])
        self.assertTrue(self.other.list_favorites(cid)["items"])

    def test_cursor_revoked_and_personal_page(self):
        cid = self.ch.id
        items = [
            self.ch._cc_add(str(i), "note", occurred_at=datetime(2026, 1, 14, 12))
            for i in range(PAGE + 2)
        ]
        for item in items:
            self.panel.set_favorite(cid, item.id, True)
        first = self.panel.list_favorites(cid)
        self.assertEqual([row["id"] for row in first["items"]], [m.id for m in items[:1:-1]])
        self.assertEqual(first["next"], items[2].id)
        items[2].cc_revoked = True
        self.panel.set_favorite(cid, self.msg.id, True)
        older = self.panel.list_favorites(cid, before=first["next"])
        self.assertEqual([row["id"] for row in older["items"]], [items[1].id, items[0].id])
        self.assertFalse(older["next"])
        self.assertFalse(next(m["favorite"] for m in self.panel.get_messages(cid) if m["id"] == items[2].id))
        with self.assertRaises(AccessError):
            self.panel.set_favorite(cid, items[2].id, True)

    def test_attachment_and_revoked_access(self):
        cid = self.ch.id
        doc = self.ch._cc_add("", "in")
        doc._cc_attach(dict(name="only.pdf", raw=b"%PDF-1.5\nfixture\n%%EOF", mimetype="application/pdf", kind="pdf"))
        self.panel.set_favorite(cid, doc.id, True)
        item, = self.panel.list_favorites(cid)["items"]
        self.assertEqual(item["media"]["id"], doc._cc_file().id)
        foreign = self.box._receive("other", "Other", "World", "foreign")
        for mid in (foreign.id, [], True, "1", 0, -1, None):
            with self.assertRaises(AccessError):
                self.panel.set_favorite(cid, mid, True)
            with self.assertRaises(AccessError):
                self.panel.list_favorites(cid, mid)
        with self.assertRaises(ValidationError):
            self.panel.set_favorite(cid, self.msg.id, 1)
        self.box.write({"user_ids": [(3, self.a.id)]})
        with self.assertRaises(AccessError):
            self.panel.sudo().list_favorites(cid)
        with self.assertRaises(AccessError):
            self.panel.sudo().set_favorite(cid, doc.id, False)

    def test_no_orphan_or_hidden_message(self):
        cid = self.ch.id
        old = self.ch._cc_add("Remove", "note")
        self.panel.set_favorite(cid, old.id, True)
        old.unlink()
        self.assertFalse(self.panel.list_favorites(cid)["items"])
        self.panel.set_favorite(cid, self.msg.id, True)
        self.env["ir.rule"].sudo().create({
            "name": "Blocked message",
            "model_id": self.env.ref("mail.model_mail_message").id,
            "domain_force": repr([("id", "!=", self.msg.id)]),
        })
        self.assertFalse(self.panel.list_favorites(cid)["items"])
        with self.assertRaises(AccessError):
            self.panel.set_favorite(cid, self.msg.id, False)
