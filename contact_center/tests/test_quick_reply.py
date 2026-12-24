# License AGPL-3.0-or-later
from psycopg2 import IntegrityError

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user
from odoo.tools import mute_logger


@tagged("post_install", "-at_install")
class TestQuickReply(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        agent = "contact_center.group_agent"
        cls.operator = new_test_user(cls.env, login="quick_a", groups=agent)
        cls.manager = new_test_user(
            cls.env, login="quick_b", groups=agent + ",contact_center.group_manager"
        )
        cls.box = cls.env["cc.inbox"].sudo().create(
            dict(name="A", user_ids=[(4, cls.operator.id), (4, cls.manager.id)])
        )
        cls.ch = cls.box._receive("guest", "Guest", "Start", "start").cc_channel_id
        cls.panel = cls.box.with_user(cls.operator)
        cls.panel.perform(cls.ch.id, "join")
        cls.replies = cls.env["cc.quick.reply"].with_user(cls.manager)
        cls.values = dict(box_id=cls.box.id, shortcut="Prazo", name="Entrega", body="Hoje\nàs 15h")
        cls.reply = cls.replies.create(cls.values)

    def assert_cannot_use(self, panel):
        with self.assertRaises(AccessError):
            panel.quick_replies(self.ch.id)
        with self.assertRaises(AccessError):
            panel.quick_reply_text(self.ch.id, self.reply.id)

    def assert_hidden(self, record):
        self.assertFalse(record.search([("id", "=", record.id)]))
        with self.assertRaises(AccessError):
            record.read(["body"])

    def test_preview_then_fresh_plain_text_without_side_effect(self):
        before = self.panel.get_panel()
        messages = self.panel.get_messages(self.ch.id)
        self.assertEqual(
            self.panel.quick_replies(self.ch.id, "PRA"),
            [dict(id=self.reply.id, shortcut="prazo", name="Entrega", preview="Hoje às 15h")],
        )
        text = "Olá <cliente>!\n" + "🎉" * 150
        self.reply.body = text
        self.assertEqual(self.panel.quick_reply_text(self.ch.id, self.reply.id), text)
        self.assertEqual(len(self.panel.quick_replies(self.ch.id)[0]["preview"]), 100)
        self.assertEqual(self.panel.get_panel(), before)
        self.assertEqual(self.panel.get_messages(self.ch.id), messages)

    def test_bound_order_and_literal_underscore(self):
        self.replies.create(
            [dict(self.values, shortcut="prazo_%d" % i) for i in reversed(range(10))]
            + [dict(self.values, shortcut="p_1"), dict(self.values, shortcut="AÇÃO-1")]
        )
        rows = self.panel.quick_replies(self.ch.id, "prazo")
        self.assertEqual(len(rows), 8)
        self.assertEqual(rows[0]["id"], self.reply.id)
        matching = self.panel.quick_replies(self.ch.id, "p_")
        self.assertEqual([r["shortcut"] for r in matching], ["p_1"])
        self.assertEqual(self.panel.quick_replies(self.ch.id, "AÇ")[0]["shortcut"], "ação-1")
        self.assertFalse(self.panel.quick_replies(self.ch.id, "razo"))

    def test_invalid_queries_and_identifiers(self):
        for query in (False, [], 1, "%", "/pra", "a b", "a" * 41):
            with self.assertRaises(ValidationError):
                self.panel.quick_replies(self.ch.id, query)
        for value in (None, -1, True, "1", [], 2**31):
            with self.assertRaises(AccessError):
                self.panel.quick_replies(value)
            with self.assertRaises(UserError):
                self.panel.quick_reply_text(self.ch.id, value)

    def test_one_shortcut_per_box_even_when_archived(self):
        self.reply.active = False
        panel = self.panel.with_context(active_test=False)
        self.assertFalse(panel.quick_replies(self.ch.id))
        with self.assertRaises(UserError):
            panel.quick_reply_text(self.ch.id, self.reply.id)
        self.assert_hidden(self.reply.with_user(self.operator).with_context(active_test=False))
        with mute_logger("odoo.sql_db"), self.assertRaises(IntegrityError), self.env.cr.savepoint():
            self.replies.create(dict(self.values, shortcut="PRAZO"))
        self.reply.write(dict(active=True, shortcut="DIA"))
        self.assertEqual(panel.quick_replies(self.ch.id)[0]["shortcut"], "dia")

    def test_same_shortcut_in_two_inboxes(self):
        other = self.box.copy(dict(name="B", user_ids=[(4, self.manager.id)]))
        ch = other._receive("guest", "Guest", "Start", "other").cc_channel_id
        reply = self.replies.create(dict(self.values, box_id=other.id, body="Amanhã"))
        self.assert_hidden(reply.with_user(self.operator))
        with self.assertRaises(AccessError):
            self.panel.quick_replies(ch.id)
        panel = other.with_user(self.manager)
        for channel in (self.ch, ch):
            panel.perform(channel.id, "join")
        self.assertEqual(panel.quick_replies(ch.id)[0]["preview"], "Amanhã")
        self.assertEqual(panel.quick_replies(self.ch.id)[0]["id"], self.reply.id)
        with self.assertRaises(UserError):
            panel.quick_reply_text(self.ch.id, reply.id)
        with self.assertRaises(ValidationError):
            self.reply.write({"box_id": other.id})

    def test_current_company_not_just_enabled_companies(self):
        company = self.env["res.company"].sudo().create(dict(name="Other"))
        self.manager.sudo().write({"company_ids": [(4, company.id)]})
        first = dict(allowed_company_ids=[self.box.company_id.id, company.id])
        second = dict(allowed_company_ids=[company.id, self.box.company_id.id])
        other = self.box.copy(dict(company_id=company.id, user_ids=[(6, 0, [self.manager.id])]))
        ch = other._receive("guest", "Guest", "Start", "other").cc_channel_id
        panel = self.box.with_user(self.manager).with_context(**first)
        panel.perform(self.ch.id, "join")
        self.assertEqual(panel.quick_reply_text(self.ch.id, self.reply.id), self.values["body"])
        self.assert_cannot_use(panel.with_context(**second))
        self.assert_hidden(self.reply.with_context(**second))
        reply = self.replies.with_context(**second).create(
            dict(self.values, box_id=other.id, body="Empresa B")
        )
        panel = panel.with_context(**second)
        panel.perform(ch.id, "join")
        self.assertEqual(panel.quick_reply_text(ch.id, reply.id), "Empresa B")
        self.assert_hidden(reply.with_context(**first))
        with self.assertRaises(AccessError):
            panel.with_context(**first).quick_replies(ch.id)

    def test_revoked_assignment_and_archived_box(self):
        record = self.reply.with_user(self.operator)
        self.assertTrue(record.read(["body"]))
        self.assertTrue(self.panel.quick_replies(self.ch.id))
        self.box.active = False
        self.assert_cannot_use(self.panel.with_context(active_test=False))
        self.assert_hidden(record.with_context(active_test=False))
        self.box.write(dict(active=True, user_ids=[(3, self.operator.id)]))
        self.assert_cannot_use(self.panel)
        self.assert_hidden(record)

    def test_participation_rechecked_after_exit_or_resolution(self):
        self.panel.perform(self.ch.id, "leave")
        self.assert_cannot_use(self.panel)
        self.panel.perform(self.ch.id, "join")
        self.assertTrue(self.panel.quick_replies(self.ch.id))
        self.panel.perform(self.ch.id, "resolve")
        self.assert_cannot_use(self.panel)

    def test_configuration_needs_role_and_assignment(self):
        record = self.reply.with_user(self.operator)
        with self.assertRaises(AccessError):
            record.write(dict(body="Changed"))
        with self.assertRaises(AccessError):
            record.create(dict(self.values, shortcut="novo"))
        with self.assertRaises(AccessError):
            self.reply.unlink()
        config = new_test_user(self.env, login="quick_setup", groups="contact_center.group_manager")
        self.box.write({"user_ids": [(4, config.id)]})
        self.assert_hidden(self.reply.with_user(config))
        with self.assertRaises(AccessError):
            self.replies.with_user(config).create(dict(self.values, shortcut="novo"))
        self.box.write({"user_ids": [(3, self.manager.id)]})
        self.assert_hidden(self.reply)
        with self.assertRaises(AccessError):
            self.reply.write(dict(body="Changed"))
        with self.assertRaises(AccessError):
            self.replies.with_context(default_box_id=self.box.id).create(
                dict(name="Novo", shortcut="novo", body="Oi")
            )

    def test_validate_text_and_shortcut_before_use(self):
        for vals in (
            dict(name=" "),
            dict(body="\n"),
            dict(body="a" * 8001),
            dict(shortcut="inv álido"),
            dict(shortcut="/prazo"),
            dict(shortcut="a" * 41),
            dict(shortcut=""),
        ):
            with self.assertRaises(ValidationError), self.env.cr.savepoint():
                self.reply.write(vals)
