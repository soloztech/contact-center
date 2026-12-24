# License AGPL-3.0-or-later

import logging
from unittest.mock import patch

from odoo.exceptions import AccessError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user


_logger = logging.getLogger(__name__)


@tagged("post_install", "-at_install")
class TestCommercialDocuments(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        groups = ["contact_center.group_agent"]
        if "crm.lead" in cls.env or "sale.order" in cls.env:
            groups.append("sales_team.group_sale_salesman")
        if "account.move" in cls.env:
            groups.append("account.group_account_invoice")
        cls.seller = new_test_user(cls.env, login="cc_seller", groups=",".join(groups))
        cls.agent = new_test_user(cls.env, login="cc_support", groups=groups[0])
        cls.box = cls.env["cc.inbox"].sudo().create({
            "name": "Sales", "user_ids": [(6, 0, [cls.seller.id, cls.agent.id])],
        })
        cls.ch = cls.box._receive("demo:1", "Visitor", "Hello", "doc1").cc_channel_id
        Partner = cls.env["res.partner"].sudo()
        cls.customer = Partner.create({"name": "Example Workshop", "is_company": True})
        cls.person, cls.sibling = Partner.create([
            {"name": name, "parent_id": cls.customer.id} for name in ("Buyer", "Colleague")
        ])
        cls.panel = cls.box.with_user(cls.seller)
        cls.panel.perform(cls.ch.id, "join")
        cls.panel.set_contact(cls.ch.id, False, cls.person.id)
        cls.link = (cls.ch.id, cls.person.id, cls.customer.id)

    def test_no_implicit_access_or_injected_model(self):
        support = self.box.with_user(self.agent)
        self.assertNotIn("documents", support.contact_options(self.ch.id))
        for model in ("account.move", "sale.order", "crm.lead"):
            with self.assertRaises(AccessError):
                support.sudo().commercial_documents(*self.link, model)
            with self.assertRaises(AccessError):
                support.sudo().recent_documents(*self.link, model)
        for invalid in ("res.partner", "mail.message", ["sale.order"], True):
            with self.assertRaises(AccessError):
                self.panel.commercial_documents(*self.link, invalid)
        for invalid in (True, 0, None, -1, "1", [1], 2147483648):
            with self.assertRaises(AccessError):
                self.panel.commercial_documents(*self.link, "sale.order", invalid)

    def test_only_installed_apps_and_fresh_link(self):
        with patch.object(type(self.panel), "_contact_search", side_effect=AssertionError("unexpected suggestions")):
            summary = self.panel.contact_options(self.ch.id, summary=True)
        self.assertEqual(summary["current"]["id"], self.person.id)
        self.assertNotIn("rows", summary)
        options = self.panel.contact_options(self.ch.id)
        models = {m for m in ("account.move", "sale.order", "crm.lead") if m in self.panel._document_types()}
        if not models:
            self.assertNotIn("documents", options)
            return
        self.assertEqual(set(options["documents"]["models"]), models)
        self.assertEqual(options["documents"]["entity_id"], self.customer.id)
        model = next(iter(models))
        self.panel.commercial_documents(*self.link, model)
        self.person.parent_id = False
        with self.assertRaises(AccessError):
            self.panel.commercial_documents(*self.link, model)
        self.panel.set_contact(self.ch.id, self.person.id, False)
        self.assertNotIn("documents", self.panel.contact_options(self.ch.id))
        with self.assertRaises(AccessError):
            self.panel.commercial_documents(*self.link, model)

    def test_opportunities_person_company_and_portfolio(self):
        if "crm.lead" not in self.panel._document_types():
            self.skipTest("Install crm to check opportunities")
        model = "crm.lead"
        Lead = self.env[model].sudo().with_context(tracking_disable=True)
        a, b, sibling, lead = Lead.create([
            {"name": name, "partner_id": partner.id, "type": kind,
             "user_id": self.seller.id, "company_id": self.box.company_id.id}
            for name, partner, kind in [
                ("Buyer", self.person, "opportunity"),
                ("Company", self.customer, "opportunity"),
                ("Colleague", self.sibling, "opportunity"),
                ("Lead", self.person, "lead"),
            ]
        ])
        listing = self.panel.commercial_documents(*self.link, model)
        self.assertEqual(set(self.panel.env[model].search(listing["domain"]).ids), {a.id, b.id})
        self.assertEqual(self.panel.commercial_documents(*self.link, model, a.id)["resId"], a.id)
        self.env["ir.rule"].sudo().create({
            "name": "Restricted portfolio", "model_id": self.env.ref("crm.model_crm_lead").id,
            "domain_force": str([("id", "!=", b.id)]),
        })
        self.assertEqual(self.panel.env[model].search(listing["domain"]), a)
        self.assertEqual([r["id"] for r in self.panel.recent_documents(*self.link, model)], [a.id])
        for denied in (b, sibling, lead):
            with self.assertRaises(AccessError):
                self.panel.sudo().commercial_documents(*self.link, model, denied.id)

    def test_orders_current_company_and_inbox_revocation(self):
        if "sale.order" not in self.panel._document_types():
            self.skipTest("Install sale to check quotations")
        model = "sale.order"
        order = self.env[model].sudo().with_context(tracking_disable=True).create({
            "partner_id": self.customer.id, "user_id": self.seller.id,
        })
        other = self.env["res.company"].sudo().create({"name": "Other tenant"})
        self.seller.sudo().write({"company_ids": [(4, other.id)]})
        company = self.box.company_id.id
        panel = self.panel.with_context(
            allowed_company_ids=[company, other.id], active_test=False, default_partner_id=1,
        )
        listing = panel.commercial_documents(*self.link, model)
        self.assertEqual(listing["context"]["allowed_company_ids"], [company])
        self.assertNotIn("default_partner_id", listing["context"])
        self.assertIn(("company_id", "=", company), listing["domain"])
        self.assertEqual(panel.commercial_documents(*self.link, model, order.id)["resId"], order.id)
        with self.assertRaises(AccessError):
            panel.with_context(allowed_company_ids=[other.id, company]).commercial_documents(
                *self.link, model
            )
        self.box.write({"user_ids": [(3, self.seller.id)]})
        self.assertEqual(panel.env[model].search([("id", "=", order.id)]), order)
        with self.assertRaises(AccessError):
            panel.commercial_documents(*self.link, model, order.id)

    def test_only_customer_invoices_and_no_document_contents(self):
        if "account.move" not in self.panel._document_types():
            self.skipTest("Install account to check invoices")
        model = "account.move"
        journal = self.env["account.journal"].sudo().create({
            "name": "Sales test", "type": "sale", "code": "CCDOC",
        })
        invoice, refund = self.env[model].sudo().create([
            {"move_type": kind, "partner_id": self.customer.id, "journal_id": journal.id}
            for kind in ("out_invoice", "out_refund")
        ])
        listing = self.panel.commercial_documents(*self.link, model)
        self.assertEqual(self.panel.env[model].search(listing["domain"]), invoice)
        item = self.panel.commercial_documents(*self.link, model, invoice.id)
        self.assertEqual(set(item), {"resModel", "resId", "context"})
        self.assertFalse(item["context"]["create"] or item["context"]["edit"])
        with self.assertRaises(AccessError):
            self.panel.commercial_documents(*self.link, model, refund.id)
        self.panel.set_contact(self.ch.id, self.person.id, self.customer.id)
        with self.assertRaises(AccessError):
            self.panel.commercial_documents(*self.link, model, invoice.id)

    def test_contact_action_with_or_without_bridges(self):
        result = self.panel.document_conversations("res.partner", self.customer.id)
        self.assertEqual([c["id"] for c in result["params"]["choices"]], [self.ch.id])
        self.assertFalse(result["params"]["choices"][0]["pdf"])
        self.assertFalse(self.panel._can_send_documents(self.ch))
        self.assertFalse(self.panel._document_attempt("0" * 32))
        for name in ("account.move", "sale.order", "crm.lead", "mail.message"):
            if name not in self.panel._document_types():
                with self.assertRaises(AccessError):
                    self.panel.document_conversations(name, 1)
        self.box.write({"user_ids": [(3, self.seller.id)]})
        with self.assertRaises(AccessError):
            self.panel.open_document_chat("res.partner", self.customer.id, self.ch.id, self.person.id)

    def test_snapshot_pages(self):
        if "sale.order" not in self.panel._document_types():
            self.skipTest("Install sale to check private quotations")

        def page(limit):
            self.env.invalidate_all()
            start = self.cr.sql_log_count
            rows = self.panel.get_messages(self.ch.id, limit=limit)
            count = self.cr.sql_log_count - start
            self.assertEqual(len(rows), limit)
            return {row["id"]: row["media"] for row in rows}, count

        def check_queries(kind):
            page(10)  # warm model and rule caches, clear record caches before each call
            small, small_sql = page(10)
            large, large_sql = page(50)

            def individual(messages):
                return {m.id: m._cc_media_info() for m in messages}

            with patch.object(type(self.env["mail.message"]), "_cc_page_media", individual):
                reference, single_sql = page(50)
            _logger.info("CC_SNAPSHOT %s SQL 10=%d 50=%d individual50=%d",
                         kind, small_sql, large_sql, single_sql)
            self.assertEqual(large, reference)
            self.assertLessEqual(large_sql, single_sql)
            self.assertLessEqual(large_sql, small_sql + 2)
            self.assertEqual(small, {mid: large[mid] for mid in small})
            return large

        for i in range(50):
            self.ch._cc_add(str(i), "in")
        self.assertFalse(any(check_queries("texts").values()))

        orders = self.env["sale.order"].sudo().with_context(tracking_disable=True).create([
            {"partner_id": self.person.id, "user_id": self.seller.id} for _ in range(50)
        ])
        raw = b"%PDF-1.5\nfixture\n%%EOF"
        messages = self.env["mail.message"].sudo()
        sources = self.env["ir.attachment"].sudo().create([
            {"name": "source.pdf", "raw": raw, "res_model": order._name, "res_id": order.id}
            for order in orders
        ])
        for order, source in zip(orders, sources):
            msg = self.ch._cc_add("Quote", "out", self.seller.partner_id.id)
            msg._cc_attach(dict(name="quote.pdf", raw=raw, mimetype="application/pdf", kind="pdf"))
            snap = self.env["cc.document.snapshot"].sudo().create(dict(
                model=order._name, record_id=order.id, partner=self.person.id,
                stamp=str(order.id), checksum=source.checksum, source_file_id=source.id,
            ))
            msg.attachment_ids.write({"res_model": snap._name, "res_id": snap.id})
            msg.cc_snapshot_id = snap.id
            messages |= msg

        rows = check_queries("pdf")
        self.assertTrue(all(item["id"] for item in rows.values()))
        support = self.box.with_user(self.agent)
        self.assertFalse(any(r["media"]["id"] for r in support.get_messages(self.ch.id)))
        self.assertFalse(support.get_files(self.ch.id)["items"])

        # Mix denied and valid originals, a stale link, a replaced snapshot and an ORM rule.
        sources[-1].write({"res_model": "cc.document.snapshot",
                           "res_id": messages[-1].cc_snapshot_id.id})
        sources[-2].raw = raw + b"changed"
        sources[-3].unlink()
        orders[-4].partner_id = self.sibling
        messages[-5].attachment_ids.raw = raw + b"changed"
        self.env["ir.rule"].sudo().create({
            "name": "Private quote", "model_id": self.env.ref("sale.model_sale_order").id,
            "domain_force": str([("id", "!=", orders[-6].id)]),
        })
        rows, _ = page(50)
        self.assertEqual(rows, {m.id: m._cc_media_info() for m in messages.with_user(self.seller)})
        self.assertEqual([mid for mid, item in rows.items() if item["id"]], messages[:-6].ids)
        gallery = self.panel.get_files(self.ch.id)["items"]
        self.assertEqual([row["id"] for row in gallery], messages[-7:-25:-1].ids)
        with self.assertRaises(AccessError):
            self.panel.message_context(self.ch.id, messages[-1].id)
        self.panel.set_contact(self.ch.id, self.person.id, self.sibling.id)
        self.assertFalse(any(item["id"] for item in page(50)[0].values()))
