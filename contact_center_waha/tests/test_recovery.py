# License AGPL-3.0-or-later
import os
from datetime import datetime, timedelta
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from ..transport import Client, Unconfirmed


@tagged("post_install", "-at_install")
class TestRecovery(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.technical = new_test_user(
            cls.env, login="rec_tech", groups="contact_center_waha.group_waha"
        )
        cls.operator = new_test_user(cls.env, login="rec_ops", groups="contact_center.group_agent")
        cls.manager = new_test_user(
            cls.env,
            login="rec_both",
            groups="contact_center.group_agent,contact_center_waha.group_waha",
        )
        cls.box = (
            cls.env["cc.inbox"]
            .sudo()
            .create({"name": "Support", "user_ids": [(6, 0, [cls.manager.id, cls.operator.id])]})
        )
        server = (
            cls.env["cc.waha.server"]
            .sudo()
            .create({"name": "Test", "url": "https://example.invalid"})
        )
        cls.me = {"id": "901@c.us", "lid": "1001@lid"}
        cls.conn = (
            cls.env["cc.waha.connection"]
            .sudo()
            .create(
                {
                    "owner": cls.me["id"],
                    "session": "support",
                    "server_id": server.id,
                    "box_id": cls.box.id,
                    "enabled": True,
                }
            )
        )
        cls.wiz = (
            cls.env["cc.waha.recovery"]
            .with_user(cls.manager)
            .create(
                {
                    "connection_id": cls.conn.id,
                    "start": datetime(2023, 11, 14, 22, 13, 20),
                    "stop": datetime(2023, 11, 14, 22, 43, 20),
                }
            )
        )
        cls.ui = cls.box.with_user(cls.operator)

    def setUp(self):
        super().setUp()
        self.rows = []
        self.calls = []
        for ctx in (
            patch.dict(
                os.environ,
                {
                    self.conn.origin_ref: self.conn.server_id.url,
                    self.conn.api_ref: "test",
                    self.conn.secret_ref: "test",
                },
            ),
            patch.object(Client, "request", side_effect=self._serve),
        ):
            ctx.start()
            self.addCleanup(ctx.stop)

    def _serve(self, path, body=None, **kw):
        self.assertIsNone(body)
        self.calls.append(path)
        if path == "/api/sessions/support":
            return {"name": "support", "me": self.me, "status": "WORKING"}
        self.assertTrue(path.startswith("/api/support/chats/all/messages?"))
        self.assertIn("downloadMedia=false", path)
        self.assertIn("filter.timestamp.gte=1700000000", path)
        self.assertIn("filter.timestamp.lte=1700001800", path)
        self.assertIs(kw["expected"], list)
        return self.rows

    def row(self, ref, seconds=0, out=False, peer="902@c.us", alt=None):
        return {
            "timestamp": 1700000000 + seconds,
            "from": peer,
            "fromMe": out,
            "ack": 2,
            "id": ("true" if out else "false") + "_" + peer + "_" + ref,
            "body": "Text " + ref,
            "_data": {
                "Info": {
                    "ID": ref,
                    "Chat": peer,
                    "Sender": self.me["id"] if out else peer,
                    "IsGroup": False,
                    "IsFromMe": out,
                    "RecipientAlt" if out else "SenderAlt": alt,
                },
                "Message": {"conversation": "Text " + ref},
                "IsReal": True,
            },
        }

    def test_preview_and_overlap(self):
        self.rows = [
            self.row("A"),
            self.row("B", 1, True, alt="123@lid"),
            self.row("C", 2, peer="123@lid"),
        ]
        self.wiz.action_preview()
        self.assertFalse(self.ui.get_panel()["conversations"])
        self.assertNotIn("Text A", self.wiz.summary)
        self.assertFalse(self.env["cc.alias"].sudo().search([("box_id", "=", self.box.id)]))
        self.wiz.action_apply()
        (row,) = self.ui.get_panel()["conversations"]
        self.assertTrue(row["due"] and row["unread"])
        self.assertEqual(row["preview"], "Text C")
        self.assertEqual(
            [m["body"] for m in self.ui.get_messages(row["id"])], ["Text A", "Text B", "Text C"]
        )
        self.assertEqual(len(self.calls), 6)
        with self.assertRaises(UserError):
            self.wiz.action_apply()
        self.ui.perform(row["id"], "read")
        self.ui.perform(row["id"], "archive")
        self.wiz.action_preview()
        self.wiz.action_apply()
        (current,) = self.ui.get_panel()["conversations"]
        self.assertTrue(current["archived"])
        self.assertFalse(current["unread"])
        self.assertEqual(len(self.ui.get_messages(row["id"])), 3)

    def test_answered_gap_does_not_open(self):
        self.rows = [self.row("A"), self.row("answer", 1, True)]
        self.wiz.action_preview()
        self.wiz.action_apply()
        (only,) = self.ui.get_panel()["conversations"]
        self.assertFalse(only["due"])
        self.assertTrue(only["resolved"])
        self.assertFalse(self.env["cc.episode"].sudo().search([("channel_id", "=", only["id"])]))

    def test_mixed_scope(self):
        self.rows = [self.row("text")]
        for flag in ("IsEdit", "IsEphemeral", "IsViewOnce", "IsViewOnceV2"):
            row = self.row(flag)
            row["_data"][flag] = True
            self.rows.append(row)
        self.rows.extend(
            [
                dict(self.row("audio"), hasMedia=True),
                self.row("group", peer="123@g.us"),
                self.row("status", peer="status@broadcast"),
                self.row("own", peer="1001@lid"),
            ]
        )
        self.wiz.action_preview()
        self.wiz.action_apply()
        (ch,) = self.ui.get_panel()["conversations"]
        self.assertEqual(len(self.ui.get_messages(ch["id"])), 1)
        self.assertEqual(ch["preview"], "Text text")

    def test_recheck_before_apply(self):
        self.rows = [self.row("A")]
        self.wiz.action_preview()
        self.rows.append(self.row("B"))
        with self.assertRaises(UserError):
            self.wiz.action_apply()
        self.rows.pop()
        self.conn.write({"enabled": True})
        with self.assertRaises(UserError):
            self.wiz.action_apply()
        self.assertFalse(self.ui.get_panel()["conversations"])

    def test_scope_and_revocation(self):
        for user in (self.technical, self.operator):
            with self.assertRaises(AccessError):
                self.conn.with_user(user).action_recovery()
        self.assertFalse(self.calls)
        self.rows = [self.row("A")]
        self.wiz.action_preview()
        self.box.write({"user_ids": [(3, self.manager.id)]})
        with self.assertRaises(AccessError):
            self.wiz.action_apply()
        self.assertEqual(len(self.calls), 3)
        self.assertFalse(self.ui.get_panel()["conversations"])

    def test_fail_closed(self):
        for rows in (
            [self.row("A")] * 100,
            [self.row("outside", 1801)],
            [self.row("A"), dict(self.row("B"), id="false_903@c.us_B")],
        ):
            self.rows = rows
            with self.assertRaises(UserError):
                self.wiz.action_preview()
        with (
            patch.object(Client, "history", side_effect=Unconfirmed()),
            self.assertRaises(UserError),
        ):
            self.wiz.action_preview()
        with (
            patch.object(Client, "verify", side_effect=[self.me, {"lid": "2002@lid"}]),
            self.assertRaises(UserError),
        ):
            self.rows = [self.row("A")]
            self.wiz.action_preview()
        self.wiz.stop = self.wiz.start + timedelta(hours=2)
        with self.assertRaises(UserError):
            self.wiz.action_preview()
        self.assertFalse(self.ui.get_panel()["conversations"])

    def test_local_only_not_deleted_or_overwritten(self):
        self.rows = [self.row("A"), self.row("B", 1)]
        self.wiz.action_preview()
        self.wiz.action_apply()
        (ch,) = self.ui.get_panel()["conversations"]
        before = self.ui.get_messages(ch["id"])
        self.rows.pop()
        self.wiz.action_preview()
        self.assertIn("Só no Odoo: 1", self.wiz.summary)
        self.wiz.action_apply()
        self.assertEqual(self.ui.get_messages(ch["id"]), before)

    def test_text_comparison_excludes_local_media(self):
        self.rows = [self.row("A")]
        self.wiz.action_preview()
        self.wiz.action_apply()
        (ch,) = self.ui.get_panel()["conversations"]
        mid = self.ui.get_messages(ch["id"])[0]["id"]
        self.env["mail.message"].sudo().browse(mid).write(
            {"cc_media_kind": "image", "cc_media_state": "expired"}
        )
        self.rows = []
        self.wiz.action_preview()
        self.assertIn("Só no Odoo: 0", self.wiz.summary)

    def test_no_resurrection_or_new_episode(self):
        self.rows = [self.row("A")]
        self.wiz.action_preview()
        self.wiz.action_apply()
        (ch,) = self.ui.get_panel()["conversations"]
        self.ui.perform(ch["id"], "join")
        self.ui.perform(ch["id"], "resolve")
        self.conn._apply_event(
            {
                "action": "message.revoked",
                "remote": "whatsapp:pn:901:pn:902",
                "direction": "in",
                "native_id": "A",
            }
        )
        self.rows.append(self.row("B", 2))
        self.wiz.action_preview()
        self.wiz.action_apply()
        (only,) = self.ui.get_panel()["conversations"]
        self.assertTrue(only["resolved"])
        self.assertFalse(only["due"])
        self.assertTrue(self.ui.get_messages(ch["id"])[0]["revoked"])

    def test_conflict_persists_and_other_peers_recover(self):
        self.rows = [self.row("A", alt="1002@lid")]
        self.wiz.action_preview()
        self.wiz.action_apply()
        self.rows = [self.row("B", 1, alt="1003@lid"), self.row("C", 2, peer="903@c.us")]
        self.wiz.action_preview()
        self.wiz.action_apply()
        self.assertIn("Em revisão: 1", self.wiz.summary)
        self.assertEqual(
            self.env["cc.address.review"].sudo().search_count([("box_id", "=", self.box.id)]), 1
        )
        self.assertEqual(len(self.ui.get_panel()["conversations"]), 2)
