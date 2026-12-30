# License AGPL-3.0-or-later
from datetime import timedelta
from unittest.mock import patch

from psycopg2.errors import SerializationFailure

from odoo import fields
from odoo.addons.contact_center.inbox import BATCH_REFRESH
from odoo.addons.contact_center_crm.intake import _optional_crm
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user
from odoo.tools import mute_logger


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

    def _intake(self):
        self.box.crm_intake_user_id = self.seller
        route = self.env["cc.connection"].sudo().create({
            "box_id": self.box.id, "provider": "test", "network": "test",
            "account": "demo", "outbound": True,
        })
        # Persist the activation time before the next simulated webhook takes its timestamp.
        self.box.flush_recordset(["crm_intake_since"])
        selected = patch.object(type(route), "_selected", return_value=True)
        selected.start()
        self.addCleanup(selected.stop)
        return route

    def _incoming(self, ref, route, **values):
        values.setdefault("occurred_at", fields.Datetime.now())
        return self.box._receive(
            "demo:" + ref, "Visitor", "Hello", ref, connection=route, **values
        ).cc_channel_id

    def test_inbound_lead_and_assignment(self):
        route = self._intake()
        ch = self._incoming("lead", route)
        self._incoming("lead", route)
        link, = self.box._crm_links(ch)
        lead = link.lead_id
        self.assertEqual(lead.create_uid, self.seller)
        self.assertEqual(lead.company_id, self.box.company_id)
        self.assertEqual(lead.type, "lead")
        self.assertFalse(lead.user_id or lead.phone or lead.partner_id)
        self.assertNotIn(self.box.name, lead.name)
        self.assertNotIn("Hello", lead.name)
        self.assertNotIn("Visitor", lead.name)
        self.assertFalse(ch.channel_member_ids)
        self.box.with_user(self.agent).perform(ch.id, "join")
        self.assertFalse(lead.user_id)
        self.panel.perform(ch.id, "join")
        self.assertEqual(lead.user_id, self.seller)
        self.assertFalse(link.pending_episode_id)
        self.panel.perform(ch.id, "resolve")
        self.box._receive("demo:lead", "Visitor", "Again", "next",
                          connection=route, occurred_at=fields.Datetime.now())
        self.assertEqual(self.box._crm_links(ch), link)

    def test_intake_keeps_existing_salesperson(self):
        route = self._intake()
        ch = self._incoming("owned", route)
        lead = self.box._crm_links(ch).lead_id
        self.assertTrue(lead)
        owner = new_test_user(self.env, login="crm_owner", groups="sales_team.group_sale_salesman")
        lead.with_context(tracking_disable=True).user_id = owner
        # Finish the owner's changes before simulating the other agent's request.
        self.env.flush_all()
        self.panel.perform(ch.id, "join")
        self.assertEqual(lead.user_id, owner)

    def test_prior_flush_error_is_not_an_optional_assignment(self):
        with patch.object(type(self.env.cr), "savepoint", side_effect=AccessError("Prior operation")):
            with self.assertRaisesRegex(AccessError, "Prior operation"):
                with _optional_crm(self.channel, "assign"):
                    self.fail("The assignment must not run")

    def test_intake_ignores_history_and_simulation(self):
        route = self._intake()
        self._incoming("outbound", route, direction="out")
        self._incoming("import", route, origin="import")
        self._incoming("recovery", route, origin="recovery")
        with patch.object(type(route), "_selected", return_value=False):
            self._incoming("wrong_db", route)
        self.box.with_context(cc_refresh=BATCH_REFRESH)._receive(
            "demo:batch", "Visitor", "Hello", "batch", connection=route, occurred_at=fields.Datetime.now()
        )
        self._incoming("simulation", False)
        self._incoming("undated", route, occurred_at=False)
        self._incoming("old", route, occurred_at=self.box.crm_intake_since - timedelta(days=1))
        guest = self.env["mail.guest"].sudo().create({"name": "Speaker", "cc_box_id": self.box.id})
        self._incoming("group", route, group=True, participant=guest)
        route.outbound = False
        self._incoming("observe", route)
        self.assertFalse(self.env["cc.crm.link"].sudo().search([("channel_id.cc_box_id", "=", self.box.id)]))

    def test_no_duplicate_for_invisible_link(self):
        self.panel.set_crm_link(self.cid, self.lead.id, True)
        self.panel.perform(self.cid, "resolve")
        route = self._intake()
        self.env["ir.rule"].sudo().create({
            "name": "Other portfolio", "model_id": self.env.ref("crm.model_crm_lead").id,
            "domain_force": str([("id", "!=", self.lead.id)]),
        })
        self.assertFalse(self.panel.crm_links(self.cid)["linked"])
        self._incoming("visitor", route)
        self.assertEqual(self.box._crm_links(self.channel).lead_id, self.lead)

    def test_intake_revocation_and_disabled(self):
        with self.assertRaises(AccessError):
            self.panel.crm_intake_user_id = self.seller
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.box.crm_intake_user_id = self.agent
        route = self._intake()
        self.box.crm_intake_user_id = False
        self.assertFalse(self.box._crm_links(self._incoming("disabled", route)))
        self.box.crm_intake_user_id = self.seller
        self.seller.sudo().active = False
        ch = self._incoming("revoked", route)
        self.assertTrue(ch.cc_latest_id)
        self.assertFalse(self.box._crm_links(ch))

    def test_intake_failure_keeps_message(self):
        route = self._intake()
        before = self.env["crm.lead"].sudo().search_count([])
        with patch.object(type(self.box), "_crm_record", side_effect=AccessError("Forbidden")):
            with self.assertLogs("odoo.addons.contact_center_crm.intake", level="WARNING"):
                ch = self._incoming("failed", route)
        self.assertTrue(ch.cc_latest_id)
        self.assertFalse(self.box._crm_links(ch))
        self.assertEqual(self.env["crm.lead"].sudo().search_count([]), before)

    def test_intake_sql_failure_keeps_message_and_resolution(self):
        route = self._intake()
        before = self.env["crm.lead"].sudo().search_count([])

        def reject(*args):
            self.env.cr.execute("INSERT INTO cc_crm_link (channel_id, lead_id) VALUES (NULL, NULL)")

        with patch.object(type(self.box), "_crm_record", side_effect=reject), mute_logger("odoo.sql_db"):
            with self.assertLogs("odoo.addons.contact_center_crm.intake", level="WARNING") as logs:
                ch = self._incoming("constraint", route)
        self.assertIn("NotNullViolation", logs.output[0])
        self.assertNotIn("INSERT", logs.output[0])
        self.assertTrue(ch.cc_latest_id)
        self.assertFalse(self.box._crm_links(ch))
        self.assertEqual(self.env["crm.lead"].sudo().search_count([]), before)
        self.panel.perform(ch.id, "join")
        self.panel.perform(ch.id, "resolve")
        self.assertFalse(ch.cc_episode_id)

    def test_assignment_automation_failure_keeps_join(self):
        route = self._intake()
        ch = self._incoming("automation", route)
        link = self.box._crm_links(ch)
        with patch.object(type(link.lead_id), "write", side_effect=RuntimeError("private payload")):
            with self.assertLogs("odoo.addons.contact_center_crm.intake", level="WARNING") as logs:
                self.panel.perform(ch.id, "join")
        self.assertNotIn("private payload", logs.output[0])
        self.assertFalse(link.lead_id.user_id)
        self.assertTrue(self.panel.crm_links(ch.id)["edit"])
        self.panel.perform(ch.id, "resolve")

    def test_intake_conflicts_propagate(self):
        route = self._intake()
        with patch.object(type(self.box), "_crm_record", side_effect=SerializationFailure()):
            with self.assertRaises(SerializationFailure), self.env.cr.savepoint():
                self._incoming("retry", route)

    def test_pending_assignment_is_limited_to_policy_and_episode(self):
        route = self._intake()
        ch = self._incoming("reset", route)
        link = self.box._crm_links(ch)
        self.assertEqual(link.pending_episode_id, ch.cc_episode_id)
        self.box.crm_intake_user_id = False
        self.box.crm_intake_user_id = self.seller
        self.panel.perform(ch.id, "join")
        self.assertFalse(link.lead_id.user_id)
        self.assertFalse(link.pending_episode_id)

        ch = self._incoming("reopen", route)
        link = self.box._crm_links(ch)
        agent = self.box.with_user(self.agent)
        agent.perform(ch.id, "join")
        agent.perform(ch.id, "resolve")
        self.panel.perform(ch.id, "reopen", ch.cc_latest_id.id)
        self.panel.perform(ch.id, "join")
        self.assertFalse(link.lead_id.user_id)

    def _reader(self):
        self.panel.set_crm_link(self.cid, self.lead.id, True)
        user = new_test_user(
            self.env, login="cc_history",
            groups="contact_center_crm.group_crm_reader,sales_team.group_sale_salesman_all_leads",
        )
        self.box.crm_reader_ids = user
        return self.box.with_user(user)

    def test_history_is_read_only(self):
        reader = self._reader()
        self.assertNotIn(reader.env.user, self.box._eligible())
        current = self.channel.cc_episode_id
        before = self.env["cc.preference"].sudo().search_count([])
        data = reader.crm_history(self.lead.id)
        self.assertEqual(data["channel_id"], self.cid)
        self.assertEqual([m["body"] for m in data["messages"]], ["Hello"])
        self.assertEqual(set(data["messages"][0]), {"id", "body", "date", "direction"})
        self.assertEqual(self.env["cc.preference"].sudo().search_count([]), before)
        self.assertEqual(self.channel.cc_episode_id, current)
        with self.assertRaises(AccessError):
            reader.env["mail.message"].browse(data["messages"][0]["id"]).read(["body"])
        with self.assertRaises(AccessError):
            reader.env[self.channel._name].browse(self.cid).read(["name"])
        with self.assertRaises(AccessError):
            reader.get_messages(self.cid)
        with self.assertRaises(AccessError):
            reader.perform(self.cid, "join")
        with self.assertRaises(AccessError):
            reader.perform(self.cid, "send", "Not allowed")
        with self.assertRaises(AccessError):
            reader.set_crm_link(self.cid, self.lead.id, False)
        with self.assertRaises(AccessError):
            reader.env["cc.crm.link"].search([])
        with self.assertRaises(AccessError):
            reader.write({"crm_reader_ids": [(5, 0, 0)]})

    def test_history_omits_private_content_and_other_conversations(self):
        reader = self._reader()
        self.channel._cc_add("Internal", "note")
        for values in ({"cc_revoked": True}, {"cc_expired": True}, {"cc_media_expired": True},
                       {"cc_state": "pending"}, {"is_internal": True}):
            self.channel._cc_add("Private", "in").write(values)
        self.channel._cc_add("Public answer", "out", native_id="answer")
        hidden = self.env["cc.inbox"].sudo().create({"name": "Outside scope"})
        other = hidden._receive("demo:secret", "Other", "Secret", "other").cc_channel_id
        group = self.box._new_channel("Group", {"demo:group"}, group=True)
        for ch in (other, group):
            self.env["cc.crm.link"].sudo().create({"lead_id": self.lead.id, "channel_id": ch.id})
            with self.assertRaises(AccessError):
                reader.crm_history(self.lead.id, ch.id)
        rows = reader.crm_history(self.lead.id)
        self.assertEqual([r["id"] for r in rows["channels"]], [self.cid])
        self.assertEqual([r["body"] for r in rows["messages"]], ["Public answer", "Hello"])
        with self.assertRaises(AccessError):
            reader.crm_history(self.lead.id, self.cid, other.cc_latest_id.id)
        with self.assertRaises(AccessError):
            reader.crm_history(self.lead.id, True)

    def test_history_rechecks_grants_and_link_on_next_page(self):
        reader = self._reader()
        for _ in range(50):
            self.channel._cc_add("Next", "in")
        page = reader.crm_history(self.lead.id)
        self.assertEqual(len(page["messages"]), 50)
        self.assertTrue(page["before"])
        args = (self.lead.id, self.cid, page["before"])
        self.assertEqual([m["body"] for m in reader.crm_history(*args)["messages"]], ["Hello"])
        self.box.crm_reader_ids = False
        with self.assertRaises(AccessError):
            reader.sudo().crm_history(*args)
        self.box.crm_reader_ids = reader.env.user
        self.box.active = False
        with self.assertRaises(AccessError):
            reader.crm_history(*args)
        self.box.active = True
        self.env["cc.crm.link"].sudo().search([("channel_id", "=", self.cid)]).unlink()
        with self.assertRaises(AccessError):
            reader.crm_history(*args)

    def test_history_rechecks_reader_and_lead(self):
        reader = self._reader()
        rid = self.lead.id
        with self.assertRaises(AccessError):
            self.panel.crm_history(rid)
        self.lead.active = False
        with self.assertRaises(AccessError):
            reader.with_context(active_test=False).crm_history(rid)
        self.lead.active = True
        other = self.env["res.company"].sudo().create({"name": "Other"})
        user = reader.env.user.sudo()
        user.write({"company_ids": [(4, other.id)]})
        with self.assertRaises(AccessError):
            reader.with_context(allowed_company_ids=[other.id, self.box.company_id.id]).crm_history(rid)
        rule = self.env["ir.rule"].sudo().create({
            "name": "Hidden portfolio", "model_id": self.env.ref("crm.model_crm_lead").id,
            "domain_force": str([("id", "!=", rid)]),
        })
        with self.assertRaises(AccessError):
            reader.sudo().crm_history(rid)
        rule.unlink()
        user.write({"groups_id": [(3, self.env.ref("contact_center_crm.group_crm_reader").id)]})
        with self.assertRaises(AccessError):
            reader.crm_history(rid)
