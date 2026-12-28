# License AGPL-3.0-or-later
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from ..inbox import CHANNEL, AddressConflict


@tagged("post_install", "-at_install")
class TestInbox(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.a, cls.b, cls.c, cls.outside = [
            new_test_user(cls.env, login="cc_" + login, groups="contact_center.group_agent")
            for login in ("alpha", "beta", "gamma", "outside")
        ]
        cls.config = new_test_user(cls.env, login="cc_admin", groups="contact_center.group_manager")
        cls.box = (
            cls.env["cc.inbox"]
            .sudo()
            .create({"name": "Support", "user_ids": [(6, 0, (cls.a | cls.b | cls.c).ids)]})
        )
        cls.first = cls.box._receive("visitor", "Visitor", "Help", "id1")
        cls.ch = cls.first.cc_channel_id
        cls.episode = cls.ch.cc_episode_id

    def act(self, user, operation, value=False):
        return self.box.with_user(user).perform(self.ch.id, operation, value)

    def row(self, user):
        rows = self.box.with_user(user).get_panel()["conversations"]
        return next(row for row in rows if row["id"] == self.ch.id)

    def test_invalid_assignment_target(self):
        self.act(self.a, "join")
        for action in ("invite", "transfer"):
            for target in ("no", str(self.b.id), float(self.b.id), True, None, self.a.id):
                with self.subTest(action=action, target=target), self.assertRaises(AccessError):
                    self.act(self.a, action, target)
        self.assertEqual(self.row(self.a)["member_ids"], [self.a.id])

    def test_participation(self):
        self.assertFalse(self.first.author_id)
        self.assertEqual(self.first.author_guest_id, self.ch.cc_guest_id)
        self.assertFalse(self.ch.channel_member_ids.guest_id)
        self.assertEqual(self.first.subtype_id, self.env.ref("mail.mt_comment"))
        self.assertFalse(self.row(self.b)["member_ids"])
        with self.assertRaises(AccessError):
            self.act(self.a, "send", "not joined")
        self.act(self.a, "join")
        self.act(self.a, "join")
        self.act(self.a, "invite", self.b.id)
        self.act(self.a, "invite", self.b.id)
        self.act(self.b, "send", "Second participant")
        self.assertEqual(self.ch.cc_latest_id.author_id, self.b.partner_id)
        self.assertCountEqual(self.row(self.c)["member_ids"], [self.a.id, self.b.id])
        self.act(self.a, "send", "Hello")
        msg = self.ch.cc_latest_id
        self.assertEqual(msg.author_id, self.a.partner_id)
        self.assertEqual(msg.cc_state, "simulated")
        self.act(self.a, "transfer", self.c.id)
        self.assertCountEqual(self.row(self.a)["member_ids"], [self.b.id, self.c.id])
        self.assertTrue(msg.with_user(self.a).read(["body"]))
        for op in ("send", "note", "invite", "resolve", "transfer"):
            with self.assertRaises(AccessError):
                self.act(self.a, op, "no")
        self.act(self.a, "join")
        self.act(self.a, "send", "Back again")
        self.act(self.a, "leave")
        self.act(self.b, "leave")
        self.act(self.c, "leave")
        self.assertFalse(self.row(self.b)["member_ids"])
        self.assertEqual(self.ch.cc_episode_id, self.episode)

    def test_revocation_and_documents(self):
        self.act(self.a, "join")
        self.act(self.b, "join")
        self.act(self.a, "send", "mine")
        authored = self.ch.cc_latest_id
        file = (
            self.env["ir.attachment"]
            .sudo()
            .create(
                {
                    "name": "fixture.txt",
                    "raw": b"fixture",
                    "res_model": CHANNEL,
                    "res_id": self.ch.id,
                }
            )
        )
        self.assertTrue(file.with_user(self.a).read(["datas"]))
        with self.assertRaises(AccessError), self.env.cr.savepoint():
            file.with_user(self.a).generate_access_token()
        with self.assertRaises(AccessError), self.env.cr.savepoint():
            file.sudo().write({"public": True})
        self.assertFalse(file.access_token)
        self.box.write({"user_ids": [(3, self.a.id)]})
        self.assertFalse(self.box.with_user(self.a).get_panel()["conversations"])
        for user in (self.a, self.outside, self.config):
            for record in (self.ch, self.first, authored, self.episode, file):
                with self.subTest(user=user.login, model=record._name, rid=record.id):
                    target = record.with_user(user)
                    with self.assertRaises(AccessError):
                        target.read(["datas" if record == file else "create_date"])
                    if record != self.episode or user != self.config:
                        self.assertFalse(target.search([("id", "=", record.id)]))
            with self.assertRaises(AccessError):
                self.box.with_user(user).get_messages(self.ch.id)
            with self.assertRaises(AccessError):
                self.act(user, "join")
        with self.assertRaises(AccessError):
            authored.with_user(self.a).export_data(["body"])
        self.assertTrue(file.with_user(self.b).read(["datas"]))
        self.assertNotIn(self.a.partner_id, self.ch.channel_member_ids.partner_id)
        self.assertEqual(self.row(self.b)["member_ids"], [self.b.id])

    def test_inactive_transfer(self):
        self.act(self.a, "join")
        self.b.sudo().write({"active": False})
        with self.assertRaises(AccessError):
            self.act(self.a, "transfer", self.b.id)
        self.assertEqual(self.row(self.c)["member_ids"], [self.a.id])

    def test_no_bypass(self):
        self.act(self.a, "join")
        with self.assertRaises(AccessError):
            self.act(self.a, "invite", self.outside.id)
        with self.assertRaises(AccessError):
            self.ch.with_user(self.a).add_members(partner_ids=self.outside.partner_id.ids)
        with self.assertRaises(AccessError):
            self.ch.with_user(self.a).message_post(body="outside")
        with self.assertRaises(AccessError):
            self.first.with_user(self.a).write({"body": "edit"})
        with self.assertRaises(AccessError):
            self.ch.with_user(self.a).write({"cc_box_id": False})
        with self.assertRaises(AccessError):
            self.env["mail.message"].with_user(self.a).create(
                {"model": CHANNEL, "res_id": self.ch.id, "body": "other"}
            )
        with self.assertRaises(AccessError):
            self.box.with_user(self.a).write({"name": "other"})
        with self.assertRaises(AccessError):
            self.box.with_user(self.config).get_panel()
        self.assertTrue(self.box.with_user(self.config).read(["name"]))

    def test_control_channel(self):
        channel = self.env[CHANNEL].with_user(self.a).create({"name": "Ordinary channel"})
        msg = channel.message_post(body="Internal control", message_type="comment")
        self.assertFalse(msg.cc_channel_id)
        self.assertTrue(msg.with_user(self.a).read(["body"]))

    def test_local_state(self):
        tag = self.env["cc.label"].sudo().create({"name": "Support"})
        self.act(self.a, "read")
        self.act(self.a, "archive")
        self.act(self.a, "tag", tag.id)
        self.assertTrue(self.row(self.a)["archived"])
        self.assertFalse(self.row(self.a)["unread"])
        self.assertTrue(self.row(self.b)["unread"])
        self.assertFalse(self.row(self.b)["archived"])
        self.assertIn(tag.id, self.row(self.b)["tag_ids"])
        self.act(self.b, "join")
        self.act(self.b, "note", "<i>not HTML</i>")
        note = (
            self.env["mail.message"]
            .sudo()
            .search([("cc_channel_id", "=", self.ch.id), ("cc_direction", "=", "note")])
        )
        self.assertEqual(note.subtype_id, self.env.ref("mail.mt_note"))
        self.assertTrue(note.is_internal)
        self.assertTrue(self.ch.cc_due)
        self.assertFalse(self.episode.last_agent_id)
        self.assertFalse(note.notification_ids)
        self.assertIn("&lt;i&gt;", note.body)
        self.box._receive("visitor", "", "Next", "id2")
        self.assertFalse(self.row(self.a)["archived"])

    def test_reopen_once(self):
        self.act(self.a, "join")
        self.act(self.a, "send", "done")
        self.act(self.a, "resolve")
        self.assertTrue(self.row(self.a)["resolved"])
        with self.assertRaises(UserError):
            self.act(self.b, "join")
        self.assertEqual(self.box._receive("visitor", "", "Help", "id1"), self.first)
        self.box._receive("visitor", "", "Echo", "id2", "out")
        self.assertFalse(self.ch.cc_episode_id)
        msg = self.box._receive("visitor", "", "New", "id3")
        again = self.box._receive("visitor", "", "Further", "id4")
        self.assertEqual(msg.cc_episode_id, again.cc_episode_id)
        self.assertNotEqual(self.episode, msg.cc_episode_id)
        self.assertTrue(self.row(self.a)["preferred"])
        self.assertFalse(self.row(self.a)["member_ids"])
        self.act(self.b, "join")
        self.assertFalse(self.row(self.a)["preferred"])

    def test_reopen_inactive(self):
        self.act(self.a, "join")
        self.act(self.a, "send", "done")
        self.act(self.a, "resolve")
        self.a.sudo().write({"active": False})
        self.box._receive("visitor", "", "Fresh", "id2")
        self.assertFalse(self.ch.cc_episode_id.preferred_id)
        self.assertFalse(self.row(self.b)["member_ids"])

    def test_reopen_removed(self):
        self.act(self.a, "join")
        self.act(self.a, "send", "done")
        self.act(self.a, "resolve")
        self.box.write({"user_ids": [(3, self.a.id)]})
        self.box._receive("visitor", "", "Fresh", "id3")
        self.assertFalse(self.ch.cc_episode_id.preferred_id)

    def test_other_company(self):
        other = self.env["res.company"].sudo().create({"name": "Other"})
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.env["cc.inbox"].sudo().create(
                {"name": "Foreign", "company_id": other.id, "user_ids": [(4, self.a.id)]}
            )
        box = self.env["cc.inbox"].sudo().create({"name": "Foreign", "company_id": other.id})
        msg = box._receive("visitor", "Other", "Another", "id1")
        self.assertNotEqual(msg.cc_channel_id, self.ch)
        with self.assertRaises(AccessError):
            msg.with_user(self.a).read(["body"])

    def test_invoice_is_separate(self):
        if "account.move" not in self.env:
            self.skipTest("Install account to exercise the document boundary")
        clerk = new_test_user(self.env, login="cc_billing", groups="account.group_account_invoice")
        journal = (
            self.env["account.journal"]
            .sudo()
            .create({"name": "Test sales", "code": "CCINV", "type": "sale"})
        )
        invoice = (
            self.env["account.move"]
            .sudo()
            .create(
                {
                    "move_type": "out_invoice",
                    "journal_id": journal.id,
                    "partner_id": self.a.partner_id.id,
                }
            )
        )
        file = (
            self.env["ir.attachment"]
            .sudo()
            .create(
                {
                    "name": "invoice.txt",
                    "raw": b"fixture",
                    "res_model": "account.move",
                    "res_id": invoice.id,
                }
            )
        )
        self.act(self.a, "join")
        self.assertTrue(self.first.with_user(self.a).read(["body"]))
        self.assertTrue(invoice.with_user(clerk).read(["name"]))
        self.assertTrue(file.with_user(clerk).read(["datas"]))
        for record, user, field in [
            (self.ch, clerk, "name"),
            (self.first, clerk, "body"),
            (invoice, self.a, "name"),
            (file, self.a, "datas"),
        ]:
            with self.assertRaises(AccessError):
                record.with_user(user).read([field])

    def test_guest_hidden_outside_inbox(self):
        guest = self.ch.cc_guest_id
        normal = self.env["mail.guest"].sudo().create({"name": "Not a CC guest"})
        self.assertTrue(normal.with_user(self.outside).read(["name"]))
        self.assertTrue(guest.with_user(self.a).read(["name"]))
        with self.assertRaises(AccessError):
            guest.with_user(self.outside).read(["name"])
        self.box.write({"user_ids": [(3, self.a.id)]})
        self.assertFalse(self.env["mail.guest"].with_user(self.a).search([("id", "=", guest.id)]))

    def test_live_before_empty_and_stale_decisions(self):
        self.act(self.a, "join")
        panel = self.box.with_user(self.a)
        empty = self.box._new_channel("Empty", {"demo:empty"})
        rows = panel.get_panel()["conversations"]
        self.assertEqual([r["id"] for r in rows], [self.ch.id, empty.id])
        shown = rows[0]["latest_id"]
        self.box._receive("visitor", "Visitor", "New", "latest")
        for action in ("read", "resolve"):
            with self.assertRaises(UserError):
                self.act(self.a, action, shown)
        self.assertEqual(self.ch.cc_episode_id, self.episode)
        self.assertTrue(panel.get_panel()["conversations"][0]["unread"])

    def test_panel_filter_before_page_and_keep_focus_separate(self):
        panel = self.box.with_user(self.a)
        old = self.box._new_channel("Agência", {"demo:old"})
        self.env[CHANNEL].sudo().create(
            [{"name": "Empty %s" % i, "cc_box_id": self.box.id} for i in range(49)]
        )
        first = panel.get_panel(old.id, filters={})
        ids = [r["id"] for r in first["conversations"]]
        self.assertEqual((first["total"], first["unread"], len(ids)), (51, 1, 50))
        self.assertEqual(ids[0], self.ch.id)
        self.assertNotIn(old.id, ids)
        self.assertEqual(first["focus"]["id"], old.id)
        last = panel.get_panel(filters={}, offset=100)
        self.assertEqual(last["offset"], 50)
        self.assertEqual([r["id"] for r in last["conversations"]], [old.id])
        found = panel.get_panel(filters={"query": "AGENcia"})
        self.assertEqual([r["id"] for r in found["conversations"]], [old.id])

    def test_latest_message_rule_on_results_and_focus(self):
        panel = self.box.with_user(self.a)
        self.env["ir.rule"].sudo().create({
            "name": "Hide the last message",
            "model_id": self.env.ref("mail.model_mail_message").id,
            "domain_force": str([("id", "!=", self.first.id)]),
        })
        narrow = panel.get_panel(self.ch.id, filters={"query": "Help"})
        self.assertFalse(narrow["total"])
        self.assertEqual(narrow["focus"]["id"], self.ch.id)
        self.assertFalse(narrow["focus"]["latest_id"])
        self.assertFalse(narrow["focus"]["preview"])
        row, = panel.get_panel(filters={"query": "Visitor"})["conversations"]
        self.assertFalse(row["latest_id"])
        self.assertFalse(row["preview"])

    def test_search_after_box_access_changes(self):
        panel = self.box.with_user(self.a)
        second = self.box.copy({"name": "Second", "user_ids": [(6, 0, self.a.ids)]})
        second._receive("other", "Other", "Ajuda urgente", "other-1")
        self.box._receive("next", "Next", "Ajuda urgente", "next-1")
        filters = {"query": "AJUDA"}
        self.assertEqual(panel.get_panel(filters=filters)["total"], 2)
        second.write({"user_ids": [(6, 0, self.b.ids)]})
        result = panel.get_panel(filters=filters)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["counts"], {0: 1, self.box.id: 1})
        self.assertEqual(panel.get_panel(filters={"query": "other"})["total"], 0)

    def test_batch_search_respects_message_rules(self):
        from unittest.mock import patch

        other = self.box._receive("next", "Next", "Help too", "next-1")
        self.env["ir.rule"].sudo().create({
            "name": "Hide a specific note from search",
            "model_id": self.env.ref("mail.model_mail_message").id,
            "domain_force": str([("id", "!=", other.id)]),
        })
        # Keep two authorized rows after the rule, so the batch path actually runs.
        self.box._receive("third", "Third", "Other", "third-1")
        with patch.object(type(self.env.cr), "IN_MAX", 1):
            data = self.box.with_user(self.a).get_panel(filters={"query": "Help"})
        self.assertEqual([r["id"] for r in data["conversations"]], [self.ch.id])

    def test_preview_prefilter_keeps_exact_results_and_permissions(self):
        from unittest.mock import patch

        panel = self.box.with_user(self.a)
        for number, body in enumerate((
            "Invoice 20%_PAID", "Café & chá", "two  spaces", "x" * 130 + "hidden", "Private note",
        )):
            last = self.box._receive(f"demo{number}", "Alice", body, f"key{number}")
        expired = self.box._receive("expired", "Alice", "Private", "gone")
        expired.sudo().write({"cc_expired": True, "cc_revoked": True, "body": False})
        self.first.sudo().write({"cc_media_kind": "voice", "body": False})
        self.env["ir.rule"].sudo().create({
            "name": "Exclude private notes even if prefetched",
            "model_id": self.env.ref("mail.model_mail_message").id,
            "domain_force": str([("id", "!=", last.id)]),
        })
        for query in ("20%_paid", "cafe & cha", "two spaces", "VOZ", "expirada", "private", "hidden", "zzz"):
            with self.subTest(query=query):
                expected = panel.get_panel(filters={"query": query})
                with patch.object(type(self.env.cr), "IN_MAX", 2):
                    self.assertEqual(panel.get_panel(filters={"query": query}), expected)
                if query == "expirada":
                    self.assertEqual(expected["total"], 1)
                if query in ("private", "hidden", "zzz"):
                    self.assertEqual(expected["total"], 0)

    def test_search_keeps_facets_for_matching_channels_only(self):
        panel = self.box.with_user(self.a)
        red = self.env["cc.label"].sudo().create({"name": "Red"})
        self.act(self.a, "join")
        self.act(self.a, "tag", red.id)
        other = self.box.copy({"name": "Second", "user_ids": [(6, 0, self.a.ids)]})
        other._receive("second", "Second", "Help", "id2")
        filters = {"box": self.box.id, "unread": True}
        expected = panel.get_panel(filters=filters)
        hidden = self.box._receive("third", "Third", "Unrelated", "id3")
        panel.perform(hidden.cc_channel_id.id, "tag", red.id)
        found = panel.get_panel(filters=dict(filters, query="Help"))
        self.assertEqual(found, expected)
        self.assertEqual(found["counts"], {0: 2, self.box.id: 1, other.id: 1})

    def test_unread_search_only_reads_candidate_previews(self):
        from unittest.mock import patch

        self.act(self.a, "read")
        other = self.box._receive("second", "Second", "Help", "id2")
        panel = self.box.with_user(self.a)
        with patch.object(type(panel), "_panel_matches", wraps=panel._panel_matches) as match:
            data = panel.get_panel(self.ch.id, filters={"query": "Help", "unread": True})
        self.assertEqual([row[0] for row in match.call_args[0][0]], other.cc_channel_id.ids)
        self.assertEqual((data["unread"], data["total"]), (1, 1))
        self.assertEqual(data["conversations"][0]["id"], other.cc_channel_id.id)
        self.assertFalse(data["focus"]["unread"])
        self.assertEqual(data["focus"]["id"], self.ch.id)

    def test_panel_personal_unread_and_notes(self):
        a, b = self.box.with_user(self.a), self.box.with_user(self.b)
        self.act(self.a, "read")
        self.assertEqual(a.get_panel(filters={})["unread"], 0)
        self.assertEqual(b.get_panel(filters={})["unread"], 1)
        self.act(self.b, "join")
        self.act(self.b, "note", "Atenção: 50%")
        data = a.get_panel(filters={"query": "atencao", "due": True, "unread": True})
        self.assertEqual((data["total"], data["unread"]), (1, 1))
        self.assertTrue(data["conversations"][0]["unread"])
        self.assertFalse(a.get_panel(filters={"query": "Help"})["total"])
        self.act(self.a, "archive")
        self.assertEqual(a.get_panel(filters={})["total"], 0)
        self.assertEqual(a.get_panel(filters={"view": "archived"})["unread"], 1)
        self.assertEqual(b.get_panel(filters={"view": "mine"})["total"], 1)
        self.assertTrue(a.get_panel()["conversations"][0]["archived"])
        self.box._receive("visitor", "Visitor", "Again", "id2")
        self.assertEqual(a.get_panel(filters={"unread": True})["total"], 1)

    def test_unread_facets_exclude_read_channels(self):
        panel = self.box.with_user(self.a)
        self.act(self.a, "join")
        self.act(self.a, "read")
        message = self.box._receive("next", "Next", "Hello", "id2")
        data = panel.get_panel(filters={"unread": True}, offset=50)
        self.assertEqual((data["total"], data["unread"], data["offset"]), (1, 1, 0))
        self.assertEqual(data["views"], {"all": 1, "queue": 1})
        self.assertEqual(data["counts"], {0: 1, self.box.id: 1})
        self.assertEqual(data["conversations"][0]["id"], message.cc_channel_id.id)
        self.assertTrue(data["conversations"][0]["unread"])
        self.assertEqual(panel.get_panel(filters={})["views"]["mine"], 1)

    def test_panel_facets_and_alternative_labels(self):
        panel = self.box.with_user(self.a)
        red, blue = self.env["cc.label"].sudo().create([{"name": "Red"}, {"name": "Blue"}])
        self.act(self.a, "join")
        for tag in (red, blue):
            self.act(self.a, "tag", tag.id)
        next_ch = self.box._receive("next", "Next", "Hello", "id2").cc_channel_id
        panel.perform(next_ch.id, "tag", blue.id)
        other = self.box.copy({"name": "Second", "user_ids": [(6, 0, self.a.ids)]})
        third = other._receive("third", "Third", "Hello", "id3").cc_channel_id
        panel.perform(third.id, "tag", red.id)
        filters = {"box": self.box.id, "tags": red.ids}
        data = panel.get_panel(filters=filters)
        self.assertEqual((data["total"], data["views"]["mine"]), (1, 1))
        self.assertEqual((data["counts"][0], data["counts"][other.id]), (2, 1))
        self.assertEqual((data["tags"][red.id], data["tags"][blue.id]), (1, 2))
        filters["tags"] = [red.id, blue.id]
        data = panel.get_panel(filters=filters)
        self.assertEqual((data["total"], data["views"]["queue"]), (2, 1))
        self.box._new_channel("Group", {"demo:group"}, group=True)
        data = panel.get_panel(filters={"kind": "group", "view": "resolved"})
        self.assertEqual((data["total"], data["unread"]), (1, 0))

    def test_panel_search_only_visible_contacts_and_literal_text(self):
        panel = self.box.with_user(self.a)
        self.act(self.a, "join")
        partners = self.env["res.partner"].sudo()
        co = partners.create({"name": "Estúdio", "is_company": True})
        person = partners.create({"name": "Lúcia", "parent_id": co.id})
        panel.set_contact(self.ch.id, False, person.id)
        for query in ("lucia", "ESTUDIO", "elp"):
            self.assertEqual(panel.get_panel(filters={"query": query})["total"], 1)
        for query in ("H_lp", "%", "id1"):
            self.assertEqual(panel.get_panel(filters={"query": query})["total"], 0)
        self.env["ir.rule"].sudo().create(
            {
                "name": "Hidden parent",
                "model_id": self.env.ref("base.model_res_partner").id,
                "domain_force": str([("id", "!=", co.id)]),
            }
        )
        for query in ("lucia", "estudio"):
            self.assertFalse(panel.get_panel(filters={"query": query})["total"])

    def test_panel_focus_draft_and_totals_recheck_access(self):
        panel = self.box.with_user(self.a)
        self.act(self.a, "join")
        ids = self.ch.ids
        self.assertEqual(panel.get_panel(filters={}, draft_ids=ids)["draft_ids"], ids)
        self.act(self.a, "leave")
        self.assertFalse(panel.get_panel(filters={}, draft_ids=ids)["draft_ids"])
        foreign = self.env["res.company"].sudo().create({"name": "Other company"})
        self.a.sudo().write({"company_ids": [(4, foreign.id)]})
        other = panel.with_context(allowed_company_ids=[foreign.id, self.box.company_id.id])
        for actor in (other, self.box.with_user(self.outside)):
            data = actor.get_panel(filters={"box": self.box.id, "query": "Visitor"}, draft_ids=ids)
            self.assertEqual((data["total"], data["unread"]), (0, 0))
            self.assertNotIn(self.box.id, data["counts"])
            self.assertFalse(data["draft_ids"])
            with self.assertRaises(AccessError):
                actor.get_panel(self.ch.id, filters={})

    def test_panel_dates_in_agent_timezone(self):
        from datetime import datetime

        panel = self.box.with_user(self.a).with_context(tz="America/Sao_Paulo")
        for hour in (2, 3):
            self.box._receive(
                "peer:%s" % hour,
                "Boundary",
                "Date",
                "event",
                occurred_at=datetime(2025, 6, 2, hour),
            )
        data = panel.get_panel(
            filters={"query": "Boundary", "start": "2025-06-01", "end": "2025-06-01"}
        )
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["conversations"][0]["date"], "2025-06-02 02:00:00")

    def test_panel_search_matches_only_displayed_preview(self):
        panel = self.box.with_user(self.a)
        self.box._receive("visitor", "", "Café & chá <5 " + "x" * 130 + "hidden", "new")
        for query, count in (("cafe & cha <5", 1), ("hidden", 0), ("&amp;", 0)):
            self.assertEqual(panel.get_panel(filters={"query": query})["total"], count)
        self.first.sudo().write({"cc_media_kind": "voice", "body": False})
        self.ch.sudo().cc_latest_id = self.first
        self.assertEqual(panel.get_panel(filters={"query": "mensagem de voz"})["total"], 1)

    def test_panel_counts_only_eligible_members_of_current_episode(self):
        panel = self.box.with_user(self.a)
        self.act(self.b, "join")
        self.assertEqual(panel.get_panel(filters={"view": "queue"})["total"], 0)
        self.b.sudo().active = False
        data = panel.get_panel(filters={"view": "queue"})
        self.assertEqual(data["total"], 1)
        self.assertFalse(data["conversations"][0]["member_ids"])
        self.act(self.a, "join")
        self.act(self.a, "resolve")
        self.box._receive("visitor", "", "Back", "new")
        data = panel.get_panel(filters={"view": "queue"}, draft_ids=self.ch.ids)
        self.assertEqual(data["total"], 1)
        self.assertFalse(data["draft_ids"])

    def test_panel_personal_changes_refresh_only_the_agent(self):
        from unittest.mock import patch

        with patch.object(type(self.env["bus.bus"]), "_sendone") as notify:
            for action in ("read", "unread", "archive", "unarchive"):
                self.act(self.a, action)
                notify.assert_called_once_with(self.a.partner_id, "cc.refresh", {})
                notify.reset_mock()

    def test_panel_invalid_filters(self):
        panel = self.box.with_user(self.a)
        for filters in (
            {"view": "invalid"},
            {"tags": "1"},
            {"query": []},
            {"start": "2026-02-30"},
            {"unread": "false"},
        ):
            with self.subTest(filters=filters), self.assertRaises(ValidationError):
                panel.get_panel(filters=filters)
        for offset in (True, -1):
            with self.assertRaises(ValidationError):
                panel.get_panel(filters={}, offset=offset)

    def test_history_pagination(self):
        for i in range(50):
            self.box._receive("visitor", "", "Next", "page-%s" % i)
        inbox = self.box.with_user(self.a)
        last = inbox.get_messages(self.ch.id)
        self.assertEqual(len(last), 50)
        self.assertEqual(len(inbox.get_messages(self.ch.id, limit=100)), 51)
        with self.assertRaises(ValidationError):
            inbox.get_messages(self.ch.id, limit=501)
        self.assertEqual(
            [m["id"] for m in inbox.get_messages(self.ch.id, last[0]["id"])], [self.first.id]
        )

    def test_late_question_independent_of_preview(self):
        from datetime import timedelta

        from odoo import fields

        now = fields.Datetime.now()
        a, b = self.box.with_user(self.a), self.box.with_user(self.b)
        for peer, note in [("test:pn:100", False), ("test:pn:200", True)]:
            first = self.box._receive(
                peer, "Other", "Start", "first", occurred_at=now - timedelta(seconds=120)
            )
            ch = first.cc_channel_id
            self.box._receive(
                peer,
                "",
                "Answer",
                "second",
                direction="out",
                occurred_at=now - timedelta(seconds=60),
            )
            a.perform(ch.id, "join")
            if note:
                a.perform(ch.id, "note", "Internal")
            preview = ch.cc_latest_id
            for actor in (a, b):
                actor.perform(ch.id, "read")
                actor.perform(ch.id, "archive")
            gap = self.box._receive(
                peer,
                "",
                "Earlier",
                "gap",
                occurred_at=now - timedelta(seconds=90),
                origin="recovery",
            )
            self.assertFalse(ch.cc_due)
            self.assertEqual(gap.cc_episode_id, first.cc_episode_id)
            question = self.box._receive(
                peer, "", "Next", "late", occurred_at=now - timedelta(seconds=15)
            )
            self.assertEqual(question.cc_episode_id, first.cc_episode_id)
            self.assertEqual(ch.cc_latest_id, preview if note else question)

            def row(actor, channel=ch):
                return next(r for r in actor.get_panel()["conversations"] if r["id"] == channel.id)

            for actor in (a, b):
                status = row(actor)
                self.assertTrue(status["unread"] and status["due"] and not status["archived"])
            a.perform(ch.id, "read")
            self.assertFalse(row(a)["unread"])
            self.assertTrue(row(b)["unread"])

    def test_history_origin_and_close_boundary(self):
        from datetime import timedelta

        old = self.first.date - timedelta(days=7)
        loaded = self.box._receive(
            "old-peer", "Archive", "Old", "import", occurred_at=old, origin="import"
        )
        self.assertFalse(
            loaded.cc_episode_id or loaded.cc_channel_id.cc_latest_id or loaded.cc_channel_id.cc_due
        )
        self.assertTrue(
            self.box._receive("live-peer", "Live", "Old", "live", occurred_at=old).cc_episode_id
        )
        self.act(self.a, "join")
        self.act(self.a, "resolve")
        end = self.episode.closed_at
        self.box._receive(
            "visitor",
            "",
            "Earlier",
            "before",
            occurred_at=end - timedelta(seconds=1),
            origin="recovery",
        )
        self.assertFalse(self.ch.cc_episode_id)
        self.box._receive("visitor", "", "Tie", "at", occurred_at=end)
        self.assertTrue(self.ch.cc_episode_id and self.ch.cc_due)

    def test_discuss_lists_only_ordinary_channels(self):
        self.act(self.a, "join")
        normal = self.env[CHANNEL].with_user(self.a).create({"name": "Ordinary"})
        target = self.a.partner_id if CHANNEL == "mail.channel" else self.env[CHANNEL]
        visible = target.with_user(self.a)._get_channels_as_member()
        self.assertIn(normal, visible)
        self.assertNotIn(self.ch, visible)
        self.assertFalse(self.env[CHANNEL].with_user(self.a).search([("id", "=", self.ch.id)]))
        self.assertTrue(self.row(self.a)["member_ids"])
        self.assertTrue(self.box.with_user(self.b).get_messages(self.ch.id))
        self.act(self.a, "send", "Still works")
        self.assertEqual(self.ch.cc_latest_id.author_id, self.a.partner_id)

    def test_box_notice_simulation_and_archive(self):
        box = self.box.with_user(self.config)
        self.assertIn("Simulação", box.delivery_notice)
        self.box.active = False
        self.assertIn("Caixa arquivada", box.delivery_notice)

    def test_personal_flags_match_off_page_focus_and_counts(self):
        a, b = self.box.with_user(self.a), self.box.with_user(self.b)
        self.act(self.a, "read")
        self.act(self.a, "archive")
        other = self.box._receive("another", "Another", "Fresh", "next")
        selected = a.get_panel(self.ch.id, filters={"query": "fresh"})
        self.assertEqual((selected["total"], selected["unread"]), (1, 1))
        self.assertEqual(selected["conversations"][0]["id"], other.cc_channel_id.id)
        self.assertTrue(selected["focus"]["archived"])
        self.assertFalse(selected["focus"]["unread"])
        personal = a.get_panel(filters={"view": "archived"})
        self.assertFalse(personal["conversations"][0]["unread"])
        self.assertTrue(personal["conversations"][0]["archived"])
        visible = b.get_panel(filters={"query": "Help", "view": "queue"})
        self.assertEqual((visible["total"], visible["unread"]), (1, 1))
        self.assertFalse(visible["conversations"][0]["archived"])
        self.assertTrue(visible["conversations"][0]["unread"])

    def test_unassigned_address_held_until_review(self):
        Review = self.env["cc.address.review"].sudo()
        key = "demo:lid:42"
        Review._block(self.box, {key})
        Review._block(self.box, {key})
        held = Review.search([("box_id", "=", self.box.id)])
        self.assertEqual(len(held), 1)
        for remote, aliases in ((key, ()), ("visitor", (key,)), ("demo:pn:1", (key,))):
            with self.assertRaises(AddressConflict):
                self.box._receive(remote, "Unknown", "Pending", "pending", aliases=aliases)
        self.assertFalse(self.env["cc.alias"].sudo().search([("key", "=", key)]))
        self.assertEqual(self.box._receive("visitor", "Visitor", "Hello", "again").cc_channel_id, self.ch)
        other = self.env["cc.inbox"].sudo().create({"name": "Separate"})
        self.assertTrue(other._receive(key, "Other", "Hello", "separate"))
        self.a.sudo().write({"groups_id": [(4, self.env.ref("contact_center.group_manager").id)]})
        held.with_user(self.a).action_keep_separate()
        self.assertTrue(self.box._receive(key, "Visitor", "Hello", "pending"))
