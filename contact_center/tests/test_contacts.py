# License AGPL-3.0-or-later
import base64
from io import BytesIO
from unittest.mock import patch

from PIL import Image

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user


@tagged("post_install", "-at_install")
class TestContacts(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.agent, cls.peer, cls.other = [
            new_test_user(cls.env, login="contact_" + login, groups="contact_center.group_agent")
            for login in ("agent", "peer", "other")
        ]
        cls.box = (
            cls.env["cc.inbox"]
            .sudo()
            .create({"name": "Inbox", "user_ids": [(6, 0, [cls.agent.id, cls.peer.id])]})
        )
        cls.first = cls.box._receive("demo:1", "Visitor", "Hello", "ref1")
        cls.ch = cls.first.cc_channel_id
        cls.panel = cls.box.with_user(cls.agent)
        cls.panel.perform(cls.ch.id, "join")
        Partner = cls.env["res.partner"].sudo()
        cls.co = Partner.create({"name": "Contact Test Workshop", "is_company": True})
        cls.person = Partner.create(
            {"name": "Maria Sample", "parent_id": cls.co.id, "phone": "+55 (11) 1234-5678"}
        )
        cls.single = Partner.create({"name": "Other customer"})

    def test_panel_search_combines_name_shared_contact_and_preview(self):
        self.person.name = "Visitor Santos"
        self.ch.sudo().cc_partner_id = self.person
        other = self.box._receive("demo:2", "Account", "Quote", "ref2").cc_channel_id
        other.sudo().cc_partner_id = self.person
        third = self.box._receive("demo:3", "Team", "Visitor", "ref3").cc_channel_id
        self.box._receive("demo:4", "Unrelated", "Order", "ref4")
        result = self.panel.get_panel(filters={"query": "visitor"})
        self.assertEqual(result["total"], 3)
        self.assertEqual(result["views"]["all"], 3)
        self.assertEqual({c["id"] for c in result["conversations"]}, {self.ch.id, other.id, third.id})

    def test_local_avatar_requires_visible_contact_and_channel(self):
        data = BytesIO()
        Image.new("RGB", (190, 180), color="red").save(data, "PNG")
        self.single.image_1920 = base64.b64encode(data.getvalue())
        self.ch.sudo().cc_partner_id = self.single
        self.env.invalidate_all()
        with patch.object(type(self.env["ir.attachment"]), "_file_read", side_effect=AssertionError()):
            row = self.panel.get_panel(filters={})["conversations"][0]
            self.assertTrue(row["avatar"].startswith(f"/contact-center/avatar/{self.ch.id}/p"))
        version = row["avatar"].rsplit("/", 1)[1]
        self.assertEqual(self.panel._avatar_bytes(self.ch.id, version), self.single.image_128)
        self.assertFalse(self.panel._avatar_bytes(self.ch.id, "old"))
        with self.assertRaises(AccessError):
            self.panel.with_user(self.other)._avatar_bytes(self.ch.id, version)
        self.single.active = False
        self.assertFalse(self.panel._avatar_bytes(self.ch.id, version))
        self.assertNotIn("avatar", self.panel.get_panel(filters={})["conversations"][0])
        self.single.active = True
        self.ch.sudo().cc_partner_id = self.person
        self.assertFalse(self.panel._avatar_bytes(self.ch.id, version))

    def test_person_company_and_unlink(self):
        cid = self.ch.id
        self.assertFalse(self.panel.contact_options(cid)["current"])
        self.assertFalse(self.panel._commercial_context(cid)[0])
        self.assertEqual(
            {p["id"] for p in self.panel.contact_options(cid, "Test Workshop")["rows"]},
            {self.co.id, self.person.id},
        )
        self.assertEqual(
            self.panel.contact_options(cid, "11 1234-5678")["rows"][0]["id"], self.person.id
        )
        self.panel.set_contact(cid, False, self.person.id)
        person, company = self.panel._commercial_context(cid)
        self.assertEqual((person, company), (self.person, self.co))
        self.assertFalse(person.env.su)
        self.assertEqual(person.env.uid, self.agent.id)
        self.assertEqual(
            self.panel.get_panel()["conversations"][0]["contact"]["commercial"], self.co.name
        )
        self.assertEqual(self.ch.name, "Visitor")
        self.assertEqual(self.box._receive("demo:1", "Visitor", "Hello", "ref1"), self.first)
        self.assertEqual(self.first.author_guest_id, self.ch.cc_guest_id)
        self.assertFalse(self.first.author_id)
        self.assertEqual(self.ch.channel_member_ids.partner_id, self.agent.partner_id)
        self.panel.set_contact(cid, self.person.id, self.co.id)
        self.assertEqual(self.panel._commercial_context(cid), (self.co, self.co))
        self.assertTrue(self.panel.contact_options(cid)["current"]["company"])
        self.panel.set_contact(cid, self.co.id, self.single.id)
        self.assertEqual(self.panel._commercial_context(cid), (self.single, self.single))
        self.panel.set_contact(cid, self.single.id, False)
        self.assertFalse(self.panel.get_panel()["conversations"][0]["contact"])
        self.assertEqual(self.person.parent_id, self.co)
        self.assertEqual(self.person.phone, "+55 (11) 1234-5678")

    def test_no_cross_inbox_or_implicit_propagation(self):
        self.panel.set_contact(self.ch.id, False, self.person.id)
        box = self.env["cc.inbox"].sudo().create({"name": "Next", "user_ids": [(4, self.other.id)]})
        ch = box._receive("demo:1", "Visitor", "Hello", "ref1").cc_channel_id
        self.assertFalse(box.with_user(self.other).contact_options(ch.id)["current"])
        for method in (self.panel.contact_options, self.panel._commercial_context):
            with self.assertRaises(AccessError):
                method(ch.id)
        with self.assertRaises(AccessError):
            self.panel.set_contact(ch.id, False, self.co.id)
        with self.assertRaises(AccessError):
            self.ch.with_user(self.agent).write({"cc_partner_id": self.single.id})
        with self.assertRaises(AccessError):
            self.ch.with_user(self.agent).read(["cc_partner_id"])

    def test_members_only_and_stale_choice(self):
        other = self.box.with_user(self.peer)
        cid = self.ch.id
        self.assertFalse(other.contact_options(cid, "Maria")["rows"])
        with self.assertRaises(AccessError):
            other.set_contact(cid, False, self.co.id)
        other.perform(cid, "join")
        self.panel.set_contact(cid, False, self.co.id)
        with self.assertRaises(UserError):
            other.set_contact(cid, False, self.person.id)
        self.panel.perform(cid, "resolve")
        with self.assertRaises(AccessError):
            other.set_contact(cid, self.co.id, False)
        self.assertEqual(other.contact_options(cid)["current"]["id"], self.co.id)
        self.box._receive("demo:1", "Visitor", "Hello again", "ref2")
        self.assertEqual(other._commercial_context(cid)[0], self.co)
        self.box.write({"user_ids": [(3, self.peer.id)]})
        with self.assertRaises(AccessError):
            other._commercial_context(cid)

    def test_company_changed_before_confirmation(self):
        old = self.person.parent_id.id
        self.person.parent_id = False
        with self.assertRaises(UserError):
            self.panel.set_contact(self.ch.id, False, self.person.id, expected_parent_id=old)
        self.assertFalse(self.ch.cc_partner_id)

    def test_invalid_targets(self):
        p = self.env["res.partner"].sudo()
        for obj in (
            self.agent.partner_id,
            p.create({"name": "No", "type": "delivery"}),
            p.create({"name": "Archived", "active": False}),
        ):
            with self.assertRaises(AccessError):
                self.panel.with_context(active_test=False).set_contact(self.ch.id, False, obj.id)
        for fake in (True, 0, "1", None, [1]):
            with self.assertRaises(ValidationError):
                self.panel.set_contact(self.ch.id, False, fake)
        with self.assertRaises(ValidationError):
            self.panel.contact_options(self.ch.id, ["bad"])
        self.assertFalse(self.ch.cc_partner_id)

    def test_current_company_and_recheck(self):
        cid = self.ch.id
        other = self.env["res.company"].sudo().create({"name": "Other tenant"})
        self.agent.sudo().write({"company_ids": [(4, other.id)]})
        foreign = (
            self.env["res.partner"]
            .sudo()
            .create({"name": "Foreign client", "company_id": other.id})
        )
        panel = self.panel.with_context(allowed_company_ids=[self.box.company_id.id, other.id])
        self.assertFalse(panel.contact_options(cid, "Foreign client")["rows"])
        with self.assertRaises(AccessError):
            panel.set_contact(cid, False, foreign.id)
        panel.set_contact(cid, False, self.person.id)
        self.person.parent_id = False
        self.assertEqual(panel._commercial_context(cid), (self.person, self.person))
        self.person.company_id = other
        self.assertFalse(panel.get_panel()["conversations"][0]["contact"])
        self.assertTrue(panel.contact_options(cid)["locked"])
        self.assertFalse(panel._commercial_context(cid)[0])
        with self.assertRaises(AccessError):
            panel.set_contact(cid, self.person.id, self.co.id)

    def test_parent_record_rules(self):
        self.panel.set_contact(self.ch.id, False, self.person.id)
        self.env["ir.rule"].sudo().create(
            {
                "name": "Hide selected company",
                "model_id": self.env.ref("base.model_res_partner").id,
                "domain_force": str([("id", "!=", self.co.id)]),
            }
        )
        self.assertFalse(self.panel._commercial_context(self.ch.id)[0])
        self.assertFalse(self.panel.sudo()._commercial_context(self.ch.id)[0])
        self.assertFalse(self.panel.contact_options(self.ch.id)["current"])
        self.assertFalse(self.panel.get_panel()["conversations"][0]["contact"])

    def test_link_does_not_open_invoices(self):
        if "account.move" not in self.env:
            self.skipTest("Install account to exercise the document boundary")
        journal = (
            self.env["account.journal"]
            .sudo()
            .create({"name": "Test sales", "code": "CCCTX", "type": "sale"})
        )
        invoice = (
            self.env["account.move"]
            .sudo()
            .create(
                {"move_type": "out_invoice", "journal_id": journal.id, "partner_id": self.co.id}
            )
        )
        self.panel.set_contact(self.ch.id, False, self.person.id)
        exact, commercial = self.panel._commercial_context(self.ch.id)
        self.assertEqual(exact, self.person)
        self.assertEqual(commercial, invoice.partner_id)
        with self.assertRaises(AccessError):
            commercial.env["account.move"].browse(invoice.id).read(["name"])
        self.assertNotIn("invoice", self.panel.contact_options(self.ch.id)["current"])

    def test_create_and_link_permissions_are_distinct(self):
        self.assertFalse(self.panel.contact_options(self.ch.id)["can_create"])
        self.panel.set_contact(self.ch.id, False, self.co.id)
        self.agent.sudo().write({"groups_id": [(4, self.env.ref("base.group_partner_manager").id)]})
        self.assertTrue(self.panel.contact_options(self.ch.id)["can_create"])
        self.panel.perform(self.ch.id, "leave")
        self.assertFalse(self.panel.contact_options(self.ch.id)["can_create"])

    def _allow_contacts(self):
        self.agent.sudo().write({"groups_id": [(4, self.env.ref("base.group_partner_manager").id)]})

    def test_pair_keeps_person_and_commercial_context(self):
        self._allow_contacts()
        cid = self.ch.id
        initial = self.first.author_guest_id
        choices = self.panel.contact_options(cid, "Test Workshop", self.single.id)
        self.assertEqual([r["id"] for r in choices["rows"]], [self.co.id])
        self.assertFalse(self.single.parent_id)
        self.panel.set_contact(cid, False, self.single.id, self.single.id, self.co.id)
        self.assertEqual(self.single.parent_id, self.co)
        self.assertEqual(self.panel._commercial_context(cid), (self.single, self.co))
        self.assertEqual(self.panel.contact_options(cid)["current"]["parent"], self.co.name)
        self.assertEqual(self.first.author_guest_id, initial)
        self.panel.set_contact(cid, self.single.id, False)
        self.assertFalse(self.ch.cc_partner_id)
        self.assertEqual(self.single.parent_id, self.co)

    def test_company_first_shared_number(self):
        self._allow_contacts()
        cid = self.ch.id
        self.panel.set_contact(cid, False, self.co.id)
        self.assertEqual(
            [r["id"] for r in self.panel.contact_options(cid, "", self.co.id)["rows"]],
            [self.person.id],
        )
        opts = self.panel.contact_options(cid, "Other customer", self.co.id)
        self.assertEqual([r["id"] for r in opts["rows"]], [self.single.id])
        self.panel.set_contact(cid, self.co.id, self.co.id, self.single.id, self.co.id)
        self.assertEqual(self.single.parent_id, self.co)
        self.assertEqual(self.panel._commercial_context(cid), (self.co, self.co))

    def test_current_person_can_add_company_later(self):
        self._allow_contacts()
        self.panel.set_contact(self.ch.id, False, self.single.id)
        self.assertFalse(self.single.parent_id)
        self.panel.set_contact(
            self.ch.id, self.single.id, self.single.id, self.single.id, self.co.id
        )
        self.assertEqual(self.panel._commercial_context(self.ch.id), (self.single, self.co))

    def test_cannot_move_or_pair_unrelated_people(self):
        self._allow_contacts()
        cid = self.ch.id
        other = self.env["res.partner"].sudo().create({"name": "Other firm", "is_company": True})
        self.assertFalse(self.panel.contact_options(cid, "Maria", other.id)["rows"])
        with self.assertRaises(UserError):
            self.panel.set_contact(cid, False, self.person.id, self.person.id, other.id)
        self.assertEqual(self.person.parent_id, self.co)
        for target, person, org in [
            (self.person, self.single, self.co),
            (self.single, self.single, self.person),
            (self.single, self.co, self.single),
            (self.single, self.single, self.single),
        ]:
            with self.assertRaises(ValidationError):
                self.panel.set_contact(cid, False, target.id, person.id, org.id)
        self.assertFalse(self.single.parent_id or self.ch.cc_partner_id)

    def test_link_is_not_permission_to_edit(self):
        cid = self.ch.id
        self.assertFalse(self.panel.contact_options(cid)["can_write"])
        with self.assertRaises(AccessError):
            self.panel.set_contact(cid, False, self.single.id, self.single.id, self.co.id)
        self.assertFalse(self.single.parent_id or self.ch.cc_partner_id)
        self.panel.set_contact(cid, False, self.single.id)
        self._allow_contacts()
        with self.assertRaises(UserError):
            self.panel.set_contact(cid, False, self.single.id, self.single.id, self.co.id)
        self.panel.perform(cid, "leave")
        with self.assertRaises(AccessError):
            self.panel.set_contact(cid, self.single.id, self.single.id, self.single.id, self.co.id)
        self.assertFalse(self.single.parent_id)

    def test_existing_move_requires_review(self):
        if "account.move" not in self.env:
            self.skipTest("Install account to exercise the document boundary")
        self._allow_contacts()
        journal = (
            self.env["account.journal"]
            .sudo()
            .create({"name": "Pairing", "code": "CCREL", "type": "sale"})
        )
        move = (
            self.env["account.move"]
            .sudo()
            .create(
                {"move_type": "out_invoice", "journal_id": journal.id, "partner_id": self.single.id}
            )
        )
        with self.assertRaises(UserError):
            self.panel.set_contact(self.ch.id, False, self.single.id, self.single.id, self.co.id)
        self.assertFalse(self.single.parent_id or self.ch.cc_partner_id)
        self.assertEqual(move.commercial_partner_id, self.single)
        self.panel.set_contact(self.ch.id, False, self.single.id)
        self.assertEqual(self.ch.cc_partner_id, self.single)
