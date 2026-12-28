# License AGPL-3.0-or-later
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user


@tagged("post_install", "-at_install")
class TestSavedFilter(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        group = "contact_center.group_agent"
        cls.a = new_test_user(cls.env, login="filter_a", groups=group)
        cls.b = new_test_user(cls.env, login="filter_b", groups=group)
        cls.box = cls.env["cc.inbox"].sudo().create(
            dict(name="Blue", user_ids=[(6, 0, (cls.a | cls.b).ids)])
        )
        cls.panel = cls.box.with_user(cls.a)
        cls.label = cls.env["cc.label"].sudo().create({"name": "Urgent"})
        cls.criteria = dict(
            view="all", box=cls.box.id, tags=cls.label.ids, kind="direct",
            start="", end="", unread=False, due=False,
        )

    def test_criteria_reuse_current_matches_without_storing_search(self):
        first = self.box._receive("first", "Agência", "Olá", "msg1").cc_channel_id
        self.panel.perform(first.id, "tag", self.label.id)
        rows = self.panel.save_filter("  Urgentes ", self.criteria)
        self.assertEqual(rows, self.panel.list_filters())
        self.assertEqual(rows[0]["name"], "Urgentes")
        self.assertTrue(rows[0]["available"])
        self.assertEqual(rows[0]["criteria"], self.criteria)
        second = self.box._receive("second", "Loja", "Olá", "msg2").cc_channel_id
        self.panel.perform(second.id, "tag", self.label.id)
        filters = rows[0]["criteria"]
        self.assertEqual(self.panel.get_panel(filters=filters)["total"], 2)
        result = self.panel.get_panel(filters=dict(filters, query="agencia"))
        self.assertEqual([row["id"] for row in result["conversations"]], first.ids)
        self.assertEqual(self.panel.list_filters(), rows)

    def test_name_order_duplicate_and_removal(self):
        original = self.panel.save_filter("B", self.criteria)[0]
        rows = self.panel.save_filter("a", dict(self.criteria, box=0, tags=[]))
        self.assertEqual([row["name"] for row in rows], ["a", "B"])
        with self.assertRaises(ValidationError):
            self.panel.save_filter(" b ", dict(self.criteria, view="mine"))
        self.assertEqual(self.panel.delete_filter(rows[0]["id"]), [original])
        self.assertEqual(self.panel.delete_filter(original["id"]), [])
        with self.assertRaises(AccessError):
            self.panel.delete_filter(original["id"])

    def test_private_even_with_rpc_defaults_or_forged_ids(self):
        panel = self.panel.with_context(default_user_id=self.b.id, default_criteria={"query": "x"})
        row = panel.save_filter("Personal", self.criteria)[0]
        self.assertEqual(self.panel.list_filters(), [row])
        other = self.box.with_user(self.b)
        self.assertFalse(other.list_filters())
        other.save_filter(row["name"], self.criteria)
        for bad in (row["id"], str(row["id"]), True, [row["id"]]):
            with self.assertRaises(AccessError):
                other.delete_filter(bad)
        self.assertEqual(self.panel.list_filters(), [row])
        self.assertEqual(len(other.list_filters()), 1)

    def test_no_generic_crud_or_access_by_nonagent(self):
        row = self.panel.save_filter("Only mine", self.criteria)[0]
        item = self.panel.env["cc.saved.filter"].browse(row["id"])
        with self.assertRaises(AccessError):
            item.read(["criteria"])
        with self.assertRaises(AccessError):
            item.create(dict(user_id=self.b.id, company_id=self.box.company_id.id,
                             name="x", name_key="x", criteria=self.criteria))
        with self.assertRaises(AccessError):
            item.write({"criteria": {"domain": []}})
        with self.assertRaises(AccessError):
            item.unlink()
        user = new_test_user(self.env, login="filter_setup", groups="contact_center.group_manager")
        config = self.box.with_user(user)
        with self.assertRaises(AccessError):
            config.list_filters()
        with self.assertRaises(AccessError):
            config.save_filter("Queue", dict(self.criteria, box=0, tags=[]))
        with self.assertRaises(AccessError):
            config.delete_filter(row["id"])

    def test_current_company_with_two_enabled(self):
        first = self.box.company_id
        second = self.env["res.company"].sudo().create({"name": "Other"})
        self.a.sudo().write({"company_ids": [(4, second.id)]})
        a = self.panel.with_context(allowed_company_ids=[first.id, second.id])
        b = self.panel.with_context(allowed_company_ids=[second.id, first.id])
        row = a.with_context(default_company_id=second.id).save_filter("Team", self.criteria)[0]
        self.assertFalse(b.list_filters())
        with self.assertRaises(AccessError):
            b.delete_filter(row["id"])
        with self.assertRaises(AccessError):
            b.save_filter("Other box", dict(self.criteria, tags=[]))
        with self.assertRaises(AccessError):
            b.save_filter("Other tag", dict(self.criteria, box=0))
        b.save_filter("Team", dict(self.criteria, box=0, tags=[]))
        self.assertEqual(a.list_filters(), [row])

    def test_revoked_box_does_not_become_all_boxes(self):
        row = self.panel.save_filter("Team", self.criteria)[0]
        self.box.active = False
        panel = self.panel.with_context(active_test=False)
        self.assertEqual(panel.list_filters(), [dict(row, available=False, criteria={})])
        with self.assertRaises(AccessError):
            panel.save_filter("Archived", self.criteria)
        self.box.active = True
        self.assertEqual(panel.list_filters(), [row])
        self.box.write({"user_ids": [(3, self.a.id)]})
        self.assertEqual(panel.list_filters(), [dict(row, available=False, criteria={})])
        with self.assertRaises(AccessError):
            panel.save_filter("Revoked", self.criteria)
        self.assertFalse(panel.delete_filter(row["id"]))

    def test_deleted_label_does_not_change_the_selection(self):
        other = self.label.copy(dict(name="Other"))
        criteria = dict(self.criteria, tags=[other.id, self.label.id])
        row = self.panel.save_filter("Both", criteria)[0]
        other.unlink()
        self.assertEqual(self.panel.list_filters(), [dict(row, available=False, criteria={})])
        with self.assertRaises(AccessError):
            self.panel.save_filter("Again", criteria)

    def test_active_participants_not_authors_or_previous_episode(self):
        ch = self.box._receive("a", "Loja", "Olá", "msg1").cc_channel_id
        self.panel.perform(ch.id, "join")
        other = self.box.with_user(self.b)
        self.panel.perform(ch.id, "invite", self.b.id)
        team = dict(view="agent", agent=self.b.id)
        self.assertEqual(self.panel.get_panel(filters=team)["total"], 1)
        self.assertEqual(self.panel.get_panel(filters={"view": "mine"})["total"], 1)
        self.panel.perform(ch.id, "transfer", self.b.id)
        result = self.panel.get_panel(filters=team)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["views"].get("mine", 0), 0)
        self.assertEqual(result["conversations"][0]["member_ids"], self.b.ids)
        self.panel.perform(ch.id, "archive")
        self.assertEqual(self.panel.get_panel(filters=team)["total"], 0)
        self.assertEqual(other.get_panel(filters={"view": "mine"})["total"], 1)
        self.panel.perform(ch.id, "unarchive")
        other.perform(ch.id, "resolve")
        self.assertEqual(self.panel.get_panel(filters=team)["total"], 0)
        self.box._receive("a", "Loja", "Voltei", "msg2")
        self.assertEqual(self.panel.get_panel(filters=team)["total"], 0)
        other.perform(ch.id, "join")
        self.assertEqual(self.panel.get_panel(filters=team)["total"], 1)
        other.perform(ch.id, "leave")
        self.assertEqual(self.panel.get_panel(filters=team)["total"], 0)

    def test_agent_scope_and_revocation_in_saved_filters(self):
        criteria = dict(self.criteria, view="agent", agent=self.b.id, tags=[])
        self.panel.save_filter("Blue only", criteria)
        self.panel.save_filter("Any box", dict(criteria, box=0))
        other = self.box.copy({"name": "Orange", "user_ids": [(6, 0, (self.a | self.b).ids)]})
        ch = other._receive("b", "Loja", "Olá", "msg2").cc_channel_id
        other.with_user(self.b).perform(ch.id, "join")
        self.box.write({"user_ids": [(3, self.b.id)]})
        broad, narrow = self.panel.list_filters()
        self.assertTrue(broad["available"])
        self.assertEqual(broad["criteria"]["agent"], self.b.id)
        self.assertFalse(narrow["available"])
        self.assertEqual(narrow["criteria"], {})
        with self.assertRaises(AccessError):
            self.panel.save_filter("Stale", criteria)
        result = self.panel.get_panel(filters=criteria)
        self.assertFalse(result["total"])
        self.assertEqual(result["counts"][other.id], 1)
        other.write({"user_ids": [(3, self.a.id)]})
        self.assertFalse(any(r["available"] for r in self.panel.list_filters()))
        self.assertFalse(self.panel.get_panel(filters=broad["criteria"])["total"])
        with self.assertRaises(AccessError):
            self.panel.save_filter("No longer shared", broad["criteria"])

    def test_agent_filter_before_pagination_and_facets(self):
        first = self.box._receive("1", "Agência", "Olá", "1").cc_channel_id
        self.box.with_user(self.b).perform(first.id, "join")
        self.panel.perform(first.id, "tag", self.label.id)
        for i in range(51):
            self.box._receive("new%d" % i, "Outro", "Olá", str(i + 2))
        args = dict(view="agent", agent=self.b.id)
        page = self.panel.get_panel(filters=args, offset=50)
        self.assertEqual((page["offset"], page["total"], page["unread"]), (0, 1, 1))
        self.assertEqual(page["conversations"][0]["id"], first.id)
        self.assertEqual(page["tags"], {self.label.id: 1})
        self.assertEqual(page["counts"][self.box.id], 1)
        self.assertEqual(page["views"]["all"], 52)
        self.assertEqual(page["views"]["queue"], 51)
        self.assertEqual(self.panel.get_panel(filters=dict(args, query="agencia"))["total"], 1)
        self.assertFalse(self.panel.get_panel(filters=dict(args, query="outro"))["total"])

    def test_personal_criteria_round_trip(self):
        criteria = dict(self.criteria, drafts=True, reminders=True)
        self.panel.save_filter("Personal", criteria)
        self.assertEqual(self.panel.list_filters()[0]["criteria"], criteria)

    def test_agent_criteria_types_and_access(self):
        for value in [0, True, -1, 2**31, str(self.b.id), [self.b.id], None]:
            with self.subTest(value=value), self.assertRaises(ValidationError):
                self.panel.get_panel(filters=dict(view="agent", agent=value))
        for change in [dict(view="mine", agent=self.b.id), dict(view="agent")]:
            with self.assertRaises(ValidationError):
                self.panel.save_filter("Invalid", dict(self.criteria, **change))
        invalid = dict(self.criteria, view="agent", agent=2147483647)
        self.assertFalse(self.panel.get_panel(filters=invalid)["total"])
        with self.assertRaises(AccessError):
            self.panel.save_filter("Unknown", invalid)

    def test_validate_criteria_and_name(self):
        for name in (False, [], " ", "x" * 61, "a\nb"):
            with self.assertRaises(ValidationError):
                self.panel.save_filter(name, self.criteria)
        for change in (
            dict(query=""), dict(domain=[]), dict(channel_id=1), dict(user_id=self.b.id),
            dict(view="invalid"), dict(box=True), dict(kind="any"), dict(tags=[False]),
            dict(tags=self.label.ids * 2), dict(unread=1), dict(due="true"),
            dict(drafts="yes"), dict(reminders=1),
            dict(start=False), dict(end="2026-02-30"), dict(start="2026-07-02", end="2026-07-01"),
        ):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                self.panel.save_filter("Bad", dict(self.criteria, **change))
        for bad in (None, [], {}, {"view": "all"}):
            with self.assertRaises(ValidationError):
                self.panel.save_filter("Bad", bad)
        self.assertFalse(self.panel.list_filters())
