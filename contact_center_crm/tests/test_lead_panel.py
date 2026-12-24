# License AGPL-3.0-or-later
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user


@tagged("post_install", "-at_install")
class TestLeadPanel(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.seller = new_test_user(
            cls.env, login="cc_crm_seller", groups="contact_center.group_agent,sales_team.group_sale_salesman",
        )
        cls.agent = new_test_user(cls.env, login="cc_crm_support", groups="contact_center.group_agent")
        cls.box = cls.env["cc.inbox"].sudo().create({
            "name": "Prospects", "user_ids": [(6, 0, [cls.seller.id, cls.agent.id])],
        })
        cls.channel = cls.box._receive("demo:visitor", "Visitor", "Hello", "crm1").cc_channel_id
        cls.cid = cls.channel.id
        cls.panel = cls.box.with_user(cls.seller)
        cls.panel.perform(cls.cid, "join")
        cls.lead = cls.env["crm.lead"].sudo().with_context(tracking_disable=True).create({
            "name": "Solar project", "phone": "999901234", "type": "lead",
            "company_id": cls.box.company_id.id, "user_id": cls.seller.id,
        })

    def test_creation_for_visitor_and_conversion(self):
        panel = self.panel.with_context(default_partner_id=self.seller.partner_id.id, default_type="opportunity")
        self.assertTrue(panel.contact_options(self.cid)["can_lead"])
        before = self.env["res.partner"].sudo().search_count([])
        rid = panel.create_crm_lead(self.cid, "  New project  ")
        lead = panel.env["crm.lead"].browse(rid)
        self.assertEqual(lead.type, "lead")
        self.assertEqual(lead.name, "New project")
        self.assertEqual(lead.user_id, self.seller)
        self.assertFalse(lead.partner_id)
        self.assertFalse(self.channel.sudo().cc_partner_id)
        self.assertEqual(self.env["res.partner"].sudo().search_count([]), before)
        self.assertEqual(panel.crm_links(self.cid)["linked"][0]["id"], rid)
        with self.assertRaises(ValidationError):
            panel.create_crm_lead(self.cid, "New project")
        self.assertFalse(panel.contact_options(self.cid)["current"])
        lead.write({"type": "opportunity"})
        self.assertEqual(panel.crm_links(self.cid)["linked"][0]["kind"], "opportunity")
        self.assertEqual(panel.open_document_chat("crm.lead", rid, self.cid, False)["params"]["channel_id"], self.cid)

    def test_manual_link_and_reverse_revalidate(self):
        rid = self.lead.id
        for term in ("Solar", "999901234", "#%s" % rid):
            data = self.panel.crm_links(self.cid, term)
            self.assertIn(rid, [r["id"] for r in data["options"]])
            self.assertFalse(data["linked"])
        self.assertFalse(self.panel.document_conversations("crm.lead", rid)["params"]["choices"])
        for _ in range(2):
            self.panel.set_crm_link(self.cid, rid, True)
        self.assertEqual(len(self.panel.crm_links(self.cid)["linked"]), 1)
        row, = self.panel.document_conversations("crm.lead", rid)["params"]["choices"]
        self.assertFalse(row["partner"])
        args = ("crm.lead", rid, row["id"], row["partner"])
        self.assertEqual(self.panel.open_document_chat(*args)["params"]["channel_id"], self.cid)
        self.panel.set_crm_link(self.cid, rid, False)
        with self.assertRaises(AccessError):
            self.panel.open_document_chat(*args)
        self.assertTrue(self.lead.exists())
        self.assertFalse(self.panel.crm_links(self.cid)["linked"])

    def test_opportunity_and_contact_are_independent(self):
        customer = self.env["res.partner"].sudo().create({"name": "Example"})
        self.panel.set_contact(self.cid, False, customer.id)
        self.lead.write({"type": "opportunity", "partner_id": customer.id})
        rid = self.lead.id
        self.panel.set_crm_link(self.cid, rid, True)
        row, = self.panel.document_conversations("crm.lead", rid)["params"]["choices"]
        self.assertEqual(row["partner"], customer.id)
        self.panel.set_contact(self.cid, customer.id, False)
        with self.assertRaises(AccessError):
            self.panel.open_document_chat("crm.lead", rid, self.cid, customer.id)
        row, = self.panel.document_conversations("crm.lead", rid)["params"]["choices"]
        self.assertFalse(row["partner"])
        self.assertEqual(row["id"], self.cid)

    def test_inbox_crm_acls_and_revocation(self):
        rid = self.lead.id
        self.panel.set_crm_link(self.cid, rid, True)
        support = self.box.with_user(self.agent)
        self.assertFalse(support.contact_options(self.cid)["can_lead"])
        with self.assertRaises(AccessError):
            support.sudo().crm_links(self.cid)
        with self.assertRaises(AccessError):
            self.panel.env["cc.crm.link"].search([])
        self.panel.perform(self.cid, "leave")
        self.assertFalse(self.panel.crm_links(self.cid)["edit"])
        with self.assertRaises(AccessError):
            self.panel.set_crm_link(self.cid, rid, False)
        with self.assertRaises(AccessError):
            self.panel.create_crm_lead(self.cid, "Must not create")
        self.box.write({"user_ids": [(3, self.seller.id)]})
        self.assertFalse(self.panel.document_conversations("crm.lead", rid)["params"]["choices"])
        with self.assertRaises(AccessError):
            self.panel.open_document_chat("crm.lead", rid, self.cid, False)
        with self.assertRaises(AccessError):
            self.panel.crm_links(self.cid)

    def test_portfolio_and_company(self):
        rid = self.lead.id
        other = self.env["res.company"].sudo().create({"name": "Other"})
        self.seller.sudo().write({"company_ids": [(4, other.id)]})
        foreign = self.lead.copy({"name": "Other portfolio", "company_id": other.id, "team_id": False})
        panel = self.panel.with_context(allowed_company_ids=[self.box.company_id.id, other.id])
        self.assertFalse(panel.crm_links(self.cid, "Other portfolio")["options"])
        with self.assertRaises(AccessError):
            panel.set_crm_link(self.cid, foreign.id, True)
        rule = self.env["ir.rule"].sudo().create({
            "name": "Read only portfolio", "model_id": self.env.ref("crm.model_crm_lead").id,
            "domain_force": str([("id", "!=", rid)]), "perm_read": False,
        })
        with self.assertRaises(AccessError):
            panel.set_crm_link(self.cid, rid, True)
        rule.unlink()
        panel.set_crm_link(self.cid, rid, True)
        self.env["ir.rule"].sudo().create({
            "name": "Hidden portfolio", "model_id": self.env.ref("crm.model_crm_lead").id,
            "domain_force": str([("id", "!=", rid)]),
        })
        self.assertFalse(panel.crm_links(self.cid)["linked"])
        with self.assertRaises(AccessError):
            panel.sudo().open_document_chat("crm.lead", rid, self.cid, False)
        with self.assertRaises(AccessError):
            panel.sudo().set_crm_link(self.cid, rid, False)

    def test_direct_and_input_only(self):
        group = self.box._new_channel("Group", {"demo:group"}, group=True)
        with self.assertRaises(AccessError):
            self.panel.crm_links(group.id)
        with self.assertRaises(AccessError):
            self.panel.set_crm_link(self.cid, True, True)
        with self.assertRaises(ValidationError):
            self.panel.set_crm_link(self.cid, self.lead.id, "false")
        for invalid in (True, " ", "x" * 121):
            with self.assertRaises(ValidationError):
                self.panel.create_crm_lead(self.cid, invalid)
