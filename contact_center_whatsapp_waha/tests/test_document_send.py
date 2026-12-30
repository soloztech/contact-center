# License AGPL-3.0-or-later
import base64
from unittest import SkipTest
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged
from odoo.tests.common import new_test_user

from .test_waha import WahaCase


ACTIONS = {
    "partner": "contact_center_ui.action_partner",
    "opportunity": "contact_center_crm.action_opportunity",
    "order": "contact_center_sale.action_order",
}
PDF = b"%PDF-1.5\nquotation\n%%EOF"


@tagged("post_install", "-at_install")
class TestDocumentSend(WahaCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        bridges = ("contact_center_crm", "contact_center_sale", "contact_center_account")
        if cls.env["ir.module.module"].search_count([
            ("name", "in", bridges), ("state", "=", "installed"),
        ]) != len(bridges):
            raise SkipTest("Optional CRM, Sales and Invoicing bridges are not installed.")
        cls.agent.sudo().write({"groups_id": [
            (4, cls.env.ref(group).id)
            for group in ("sales_team.group_sale_salesman", "account.group_account_invoice")
        ]})
        cls.support = new_test_user(cls.env, login="doc_support", groups="contact_center.group_agent")
        cls.box.write({"user_ids": [(4, cls.support.id)]})
        cls.route.allow_send = True
        cls.customer = cls.env["res.partner"].create(
            {"name": "Buyer", "mobile": "+990000000002", "user_id": cls.agent.id}
        )
        cls.product = cls.env["product.product"].create({"name": "Service", "type": "service"})
        cls.order = cls.env["sale.order"].create({
            "partner_id": cls.customer.id, "user_id": cls.agent.id,
            "order_line": [(0, 0, {"product_id": cls.product.id, "price_unit": 19.50})],
        })

    def setUp(self):
        super().setUp()
        self.panel, self.ch, _ = self.prepare_send()
        self.panel.set_contact(self.ch.id, False, self.customer.id)
        self.link = ("sale.order", self.order.id, self.ch.id, self.customer.id)

    def _send(self, link, preview):
        return self.panel.send_document_pdf(*link, preview["stamp"], preview["key"], True)

    def _queued(self):
        preview = self.panel.preview_document_pdf(*self.link)
        with patch.object(type(self.env["ir.actions.report"]), "_render_qweb_pdf", return_value=(PDF, "pdf")):
            self._send(self.link, preview)
        return self.ch.sudo().cc_latest_id

    def test_form_scopes_and_revocation(self):
        lead = self.env["crm.lead"].create({
            "name": "Opportunity", "partner_id": self.customer.id,
            "type": "opportunity", "user_id": self.agent.id, "company_id": self.box.company_id.id,
        })
        for source, record in (("partner", self.customer), ("opportunity", lead), ("order", self.order)):
            server = self.env.ref(ACTIONS[source])
            result = server.with_user(self.agent).with_context(
                active_id=record.id, active_ids=[record.id], active_model=record._name,
            ).run()
            row, = result["params"]["choices"]
            self.assertEqual(row["id"], self.ch.id)
            self.assertEqual(bool(row["pdf"]), source == "order")
        chat = self.panel.open_document_chat(*self.link)
        self.assertEqual(chat["params"]["channel_id"], self.ch.id)
        with self.assertRaises(AccessError):
            self.box.with_user(self.support).sudo().open_document_chat(*self.link)
        for invalid in (("res.users", 1), ("mail.message", 1), ("sale.order", True)):
            with self.assertRaises(AccessError):
                self.panel.document_conversations(*invalid)
        self.box.write({"user_ids": [(3, self.agent.id)]})
        with self.assertRaises(AccessError):
            self.panel.open_document_chat(*self.link)

    def test_version_confirmation_idempotency_and_snapshot(self):
        preview = self.panel.preview_document_pdf(*self.link)
        with self.assertRaises(UserError):
            self.panel.send_document_pdf(*self.link, preview["stamp"], preview["key"])
        self.order.order_line.name = "Updated terms"
        with self.assertRaises(UserError):
            self._send(self.link, preview)
        preview = self.panel.preview_document_pdf(*self.link)
        with patch.object(type(self.env["ir.actions.report"]), "_render_qweb_pdf",
                          return_value=(PDF, "pdf")) as render:
            self._send(self.link, preview)
            self._send(self.link, preview)
            render.assert_called_once_with("sale.action_report_saleorder", res_ids=self.order.ids)
        msg = self.ch.sudo().cc_latest_id
        self.assertEqual(msg.cc_state, "pending")
        self.assertEqual(msg.with_user(self.agent)._cc_file().raw, PDF)
        self.assertFalse(msg.with_user(self.support)._cc_file())
        self.assertFalse(self.box.with_user(self.support).get_files(self.ch.id)["items"])
        self.assertEqual(len(self.panel.get_files(self.ch.id)["items"]), 1)
        for who in (self.agent, self.support):
            with self.assertRaises(AccessError):
                msg.attachment_ids.with_user(who).check("read")
            with self.assertRaises(AccessError):
                msg.attachment_ids.with_user(who).read(["raw"])
        payload, _ = self._reserve(msg)
        self.assertEqual(base64.b64decode(payload["file"]["data"]), PDF)
        self.assertFalse(self._reserve(msg))
        self.assertFalse(msg._forwardable_media())
        self.box.write({"user_ids": [(3, self.agent.id)]})
        self.assertFalse(msg.with_user(self.agent)._cc_file())

    def test_snapshot_not_reusable_as_upload_or_forward(self):
        msg = self._queued()
        self.assertEqual(self.panel._document_attempt(msg.cc_send_key), msg)
        self.assertFalse(self.box.with_user(self.support)._document_attempt(msg.cc_send_key))
        file = msg.with_user(self.agent)._cc_file()
        payload = dict(key="b" * 32, text="", upload=dict(raw=PDF, name=file.name),
                       route_revision=self.route.generation)
        for extra in (
            dict(cc_snapshot_id=msg.cc_snapshot_id.id),
            dict(upload=dict(payload["upload"], attachment_id=file.id)),
            dict(key=msg.cc_send_key),
        ):
            with self.assertRaises(UserError):
                self.panel.perform(self.ch.id, "send", dict(payload, **extra))
        self.assertEqual(self.ch.cc_latest_id, msg)
        dest = self.process(self.event("D", peer="990000000003@c.us", alt="321@lid")).cc_channel_id
        self.panel.perform(dest.id, "join")
        row = next(r for r in self.panel.get_panel()["conversations"] if r["id"] == dest.id)
        target = dict(id=dest.id, name=row["name"], group=False, box_id=self.box.id,
                      box=self.box.name, destination=row["destination"],
                      route_revision=self.route.generation, source_revision=self.route.generation)
        self._reserve(msg)
        msg._cc_progress("sent")
        row = next(r for r in self.panel.get_messages(self.ch.id) if r["id"] == msg.id)
        self.assertFalse(row["forwardable"])
        with self.assertRaises(AccessError):
            self.panel.forward_message(self.ch.id, msg.id, "", file.id, target, "c" * 32)
        self.assertFalse(self.panel._document_attempt("c" * 32))

    def test_route_disable_and_replacement_invalidate_confirmation(self):
        preview = self.panel.preview_document_pdf(*self.link)
        self.assertTrue(self.panel._can_send_documents(self.ch))
        self.route.enabled = False
        self.assertFalse(self.panel._can_send_documents(self.ch))
        with self.assertRaises(UserError):
            self._send(self.link, preview)
        self.route.session = "replacement"
        self.route.write({"enabled": True, "allow_send": True})
        with self.assertRaises(UserError):
            self._send(self.link, preview)
        self.assertFalse(self.panel._document_attempt(preview["key"]))

    def test_other_company_cannot_reuse_preview_or_snapshot(self):
        other = self.env["res.company"].sudo().create({"name": "Separate company"})
        self.agent.sudo().write({"company_ids": [(4, other.id)]})
        elsewhere = self.panel.with_context(allowed_company_ids=[other.id])
        preview = self.panel.preview_document_pdf(*self.link)
        with self.assertRaises(AccessError):
            elsewhere.send_document_pdf(*self.link, preview["stamp"], preview["key"], True)
        self.assertFalse(self.panel._document_attempt(preview["key"]))
        msg = self._queued()
        self.assertFalse(msg.with_user(self.agent).with_context(allowed_company_ids=[other.id])._cc_file())
        self.assertTrue(msg.with_user(self.agent)._cc_file())
        self.agent.sudo().write({"company_id": other.id, "company_ids": [(6, 0, other.ids)]})
        self.assertFalse(self._reserve(msg))
        self.assertFalse(msg.cc_external_id)

    def test_modified_snapshot_file_never_reserved(self):
        msg = self._queued()
        file = msg._cc_file()
        self.assertEqual(file.checksum, msg.cc_snapshot_id.checksum)
        file.raw = b"%PDF-1.5\nchanged\n%%EOF"
        self.assertNotEqual(file.checksum, msg.cc_snapshot_id.checksum)
        self.assertFalse(msg.with_user(self.agent)._cc_file())
        self.assertFalse(self._reserve(msg))
        self.assertEqual(msg.cc_state, "failed")
        self.assertFalse(msg.cc_external_id)

    def test_change_between_commit_and_reservation(self):
        msg = self._queued()
        # Change price and quantity together, keeping the total identical.
        original = self.order.amount_total
        self.order.order_line.write({"price_unit": 9.75, "product_uom_qty": 2})
        self.assertEqual(self.order.amount_total, original)
        self.assertFalse(self._reserve(msg))
        self.assertEqual(msg.cc_state, "failed")
        self.assertFalse(msg.cc_external_id)

    def test_terms_change_after_confirmation(self):
        msg = self._queued()
        self.order.note = "Different terms"
        self.assertFalse(self._reserve(msg))
        self.assertEqual(msg.cc_state, "failed")

    def test_partner_change_and_ambiguous_destination(self):
        preview = self.panel.preview_document_pdf(*self.link)
        other = self.env["res.partner"].create({"name": "Other", "phone": self.customer.mobile})
        with self.assertRaises(UserError):
            self._send(self.link, preview)
        other.phone = False
        self.customer.mobile = "+990000000099"
        with self.assertRaises(UserError):
            self._send(self.link, preview)
        self.panel.set_contact(self.ch.id, self.customer.id, False)
        with self.assertRaises(AccessError):
            self.panel.open_document_chat(*self.link)

    def test_report_permissions_lost_before_reservation(self):
        msg = self._queued()
        self.env["ir.rule"].sudo().create({
            "name": "Restricted portfolio", "model_id": self.env.ref("sale.model_sale_order").id,
            "domain_force": str([("id", "!=", self.order.id)]),
        })
        self.assertFalse(msg.with_user(self.agent)._cc_file())
        self.assertFalse(self._reserve(msg))
        self.assertEqual(msg.cc_state, "failed")

    def test_invoice_paid_or_reversed(self):
        debtor, income = self.env["account.account"].create([
            dict(name="Debtor", code="941001", account_type="asset_receivable", reconcile=True),
            dict(name="Income", code="941002", account_type="income"),
        ])
        self.customer.property_account_receivable_id = debtor
        journal = self.env["account.journal"].create({
            "name": "Sales", "code": "CCINV", "type": "sale", "default_account_id": income.id,
        })
        invoice = self.env["account.move"].create({
            "move_type": "out_invoice", "journal_id": journal.id, "partner_id": self.customer.id,
            "invoice_line_ids": [(0, 0, {"product_id": self.product.id, "price_unit": 50,
                                         "account_id": income.id, "tax_ids": [(5,)]})],
        })
        link = ("account.move", invoice.id, self.ch.id, self.customer.id)
        with self.assertRaises(UserError):
            self.panel.preview_document_pdf(*link)
        invoice.action_post()
        preview = self.panel.preview_document_pdf(*link)
        with patch.object(type(self.env["ir.actions.report"]), "_render_qweb_pdf",
                          return_value=(PDF, "pdf")) as render:
            self._send(link, preview)
            render.assert_called_once_with("account.account_invoices", res_ids=invoice.ids)
        msg = self.ch.sudo().cc_latest_id
        for state in ("paid", "reversed", "partial", "in_payment"):
            invoice.payment_state = state
            with self.assertRaises(UserError):
                self.panel.preview_document_pdf(*link)
        self.assertFalse(self._reserve(msg))
        self.assertEqual(msg.cc_state, "failed")
