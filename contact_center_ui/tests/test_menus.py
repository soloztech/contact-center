# License AGPL-3.0-or-later
from odoo.exceptions import AccessError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user


@tagged("post_install", "-at_install")
class TestMenus(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.agent = new_test_user(
            cls.env, login="cc_menu_agent", groups="contact_center.group_agent"
        )
        cls.manager = new_test_user(
            cls.env, login="cc_menu_setup", groups="contact_center.group_manager"
        )
        cls.admin = new_test_user(
            cls.env,
            login="cc_menu_admin",
            groups="base.group_system,contact_center.group_agent,contact_center.group_manager",
        )

    def test_one_application_for_each_role(self):
        root = self.env.ref("contact_center.menu_root")
        self.assertFalse(root.parent_id or root.action)
        entries = (
            self.env["ir.model.data"]
            .sudo()
            .search(
                [
                    ("model", "=", "ir.ui.menu"),
                    (
                        "module",
                        "in",
                        [
                            "contact_center",
                            "contact_center_ui",
                            "contact_center_whatsapp_waha",
                            "contact_center_waha_manager",
                            "contact_center_debug",
                        ],
                    ),
                ]
            )
        )
        all_ids = set(entries.mapped("res_id"))
        for user, inbox, setup, tech in [
            (self.agent, True, False, False),
            (self.manager, False, True, False),
            (self.admin, True, True, True),
        ]:
            for debug in (False, True):
                menus = self.env["ir.ui.menu"].with_user(user).load_menus(debug)
                self.assertEqual(set(menus["root"]["children"]) & all_ids, {root.id})
                children = menus[root.id]["children"]
                if inbox:
                    self.assertEqual(children[0], self.env.ref("contact_center_ui.menu_root").id)
                self.assertEqual(self.env.ref("contact_center.admin_root").id in children, setup)
                self.assertEqual(self.env.ref("contact_center.menu_technical").id in children, tech)

    def test_native_actions_and_optional_entry_points(self):
        menus = self.env["ir.ui.menu"].with_user(self.admin).load_menus(False)
        shortcuts = menus[self.env.ref("contact_center_ui.menu_native").id]["children"]
        self.assertEqual(len(shortcuts), 13)
        actions = self.env["ir.ui.menu"].sudo().browse(shortcuts).mapped("action")
        self.assertIn(self.env.ref("rating.rating_rating_action"), actions)
        self.assertIn(self.env.ref("mail.action_view_mail_message"), actions)
        for ref, parent in [
            ("contact_center_waha_manager.menu_pair", "contact_center.menu_root"),
            ("contact_center_debug.menu_events", "contact_center.menu_technical"),
        ]:
            entry = self.env.ref(ref, raise_if_not_found=False)
            if entry:
                self.assertEqual(entry.parent_id, self.env.ref(parent))
        self.assertNotIn(self.env.ref("contact_center.admin_root").id, menus["root"]["children"])

    def test_no_technical_actions_by_direct_invocation(self):
        for name in ("channels", "episodes", "identities", "incoming", "notes", "outbox", "pending"):
            menu = self.env.ref("contact_center.menu_tech_" + name)
            action = self.env.ref("contact_center.action_tech_" + name)
            self.assertEqual(menu.parent_id, self.env.ref("contact_center.menu_records"))
            self.assertEqual(menu.action, action)
            for user in (self.manager, self.agent):
                with self.assertRaises(AccessError):
                    action.with_user(user).run()
            result = action.with_user(self.admin).run()
            self.assertFalse(result["context"]["edit"])
            self.assertFalse(result["context"]["create"])
            self.assertFalse(result["context"]["delete"])
            view_id, kind = result["views"][0]
            self.assertEqual(view_id, self.env.ref("contact_center.view_tech_" + name).id)
            if name == "pending":
                search = self.env.ref("contact_center.search_tech_pending")
                self.assertEqual(result["search_view_id"][0], search.id)
            Model = (
                self.env[result["res_model"]]
                .with_user(self.admin)
                .with_context(**result["context"])
            )
            Model.get_view(view_id=view_id, view_type=kind)
            Model.search(result["domain"], limit=1)

    def test_managed_channels_and_identities_stay_in_their_inbox(self):
        box = (
            self.env["cc.inbox"].sudo().create({"name": "Setup", "user_ids": [(4, self.admin.id)]})
        )
        msg = box._receive("remote:abc", "Guest", "Hello", "test")
        alias = self.env["cc.alias"].sudo().search([("channel_id", "=", msg.cc_channel_id.id)])
        self.assertTrue(alias.with_user(self.admin).read(["key"]))
        result = self.env.ref("contact_center.action_tech_channels").with_user(self.admin).run()
        channels = (
            self.env[result["res_model"]].with_user(self.admin).with_context(**result["context"])
        )
        self.assertIn(msg.cc_channel_id, channels.search(result["domain"]))
        box.write({"user_ids": [(3, self.admin.id)]})
        self.assertNotIn(msg.cc_channel_id, channels.search(result["domain"]))
        with self.assertRaises(AccessError):
            alias.with_user(self.admin).read(["key"])
