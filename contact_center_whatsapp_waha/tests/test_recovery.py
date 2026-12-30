# License AGPL-3.0-or-later
import base64
import hashlib
import os
from contextlib import nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from odoo.addons.contact_center_whatsapp.waha import media
from odoo.addons.contact_center_whatsapp.waha.gows import history_item
from odoo.addons.contact_center_whatsapp.waha.transport import Client, TemporaryLookup, Unconfirmed

PDF = b"%PDF-1.5\nfixture\n%%EOF"


@tagged("post_install", "-at_install")
class TestRecovery(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.technical = new_test_user(
            cls.env, login="rec_tech", groups="contact_center.group_manager"
        )
        cls.operator = new_test_user(cls.env, login="rec_ops", groups="contact_center.group_agent")
        cls.manager = new_test_user(
            cls.env,
            login="rec_both",
            groups="contact_center.group_agent,contact_center.group_manager",
        )
        cls.box = (
            cls.env["cc.inbox"]
            .sudo()
            .create({"name": "Support", "user_ids": [(6, 0, [cls.manager.id, cls.operator.id])]})
        )
        server = (
            cls.env["cc.server"]
            .sudo()
            .create({"provider": "waha", "name": "Test", "url": "https://example.invalid"})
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
        if path == getattr(self, "detail_path", None):
            return self.detail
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

    def pdf(self, ref, **kwargs):
        row = self.row(ref, **kwargs)
        row.update(hasMedia=True, body="", media={"url": None})
        row["_data"]["Message"] = {"documentMessage": {
            "fileName": "fixture.pdf", "mimetype": "application/pdf", "fileLength": len(PDF),
            "fileSHA256": base64.b64encode(hashlib.sha256(PDF).digest()).decode(),
        }}
        return row

    def _admit(self, *rows):
        self.rows = list(rows)
        self.wiz.action_preview()
        with patch.object(type(self.conn), "_defer", return_value=True) as defer:
            self.wiz.action_apply()
        defer.assert_called_once()
        op, mid, params = defer.call_args.args
        self.assertEqual(op, "capture")
        self.assertNotIn("url", str(params))
        return self.env["mail.message"].sudo().browse(mid), params

    def _capture(self, msg, params, row, raw=PDF):
        self.detail = dict(row, media={"url": "/api/files/support/" + msg.cc_external_id + ".pdf"})
        with patch.object(Client, "download", return_value=raw) as download:
            media._capture_one(
                SimpleNamespace(cursor=lambda: nullcontext(self.env.cr)),
                self.conn.id, self.conn.generation, msg.id, msg.cc_external_id, params,
            )
        return download

    def _recover(self, msg):
        self.manager.sudo().write({"groups_id": [(4, self.env.ref("base.group_system").id)]})
        admin = msg.with_user(self.manager)
        with patch.object(type(self.conn), "_defer", return_value=True) as defer:
            admin.action_cc_retry_capture()
            with self.assertRaises(UserError):
                admin.action_cc_retry_capture()
        defer.assert_called_once()
        return defer.call_args.args[-1]

    def test_restore_one_original_without_learning_an_address(self):
        row = self.pdf("A_1")
        msg, _ = self._admit(row)
        msg.cc_media_state = "unsupported"
        with self.assertRaises(AccessError):
            msg.with_user(self.operator).action_cc_retry_capture()
        params = self._recover(msg)
        self.detail_path = "/api/support/chats/902%40c.us/messages/false_902%40c.us_A_1?downloadMedia=true"
        with patch.object(Client, "history", return_value=[row]) as history:
            self._capture(msg, params, row).assert_called_once()
            history.assert_called_once_with(row["timestamp"], row["timestamp"], 100)
        self.assertEqual(msg._cc_file().raw, PDF)
        self.assertFalse(msg._cc_file().public)
        with self.assertRaises(UserError):
            msg.with_user(self.manager).action_cc_retry_capture()

    def test_restore_rejects_unconfirmed_address_duplicate_and_retention(self):
        row = self.pdf("R_1")
        msg, _ = self._admit(row)
        msg.cc_media_state = "unavailable"
        params = self._recover(msg)
        with patch.object(Client, "history") as history:
            self._capture(msg, dict(params, history_actor=False), row).assert_not_called()
            history.assert_not_called()
        msg.cc_media_state = "pending"
        with patch.object(Client, "history", side_effect=TemporaryLookup()):
            self._capture(msg, params, row).assert_not_called()
        self.assertTrue(msg.with_user(self.manager).cc_retry_capture)
        for rows in ([self.pdf("R_1", alt="303@lid")], [row, row], []):
            msg.cc_media_state = "pending"
            with patch.object(Client, "history", return_value=rows):
                self._capture(msg, params, row).assert_not_called()
            self.assertEqual(msg.cc_media_state, "unavailable")
        self.box.write({"retention_enabled": True, "retention_direct_media_days": 1})
        with self.assertRaises(UserError):
            msg.with_user(self.manager).action_cc_retry_capture()
        self.assertFalse(msg.attachment_ids)

    def test_direct_file_after_admission(self):
        row = self.pdf("A_1")
        self.detail_path = "/api/support/chats/902%40c.us/messages/false_902%40c.us_A_1?downloadMedia=true"
        msg, params = self._admit(row)
        self.assertEqual(msg.cc_media_state, "pending")
        self.assertEqual(len(self.calls), 6)
        self._capture(msg, params, row).assert_called_once()
        self.assertEqual(self.calls[-2], self.detail_path)
        self.assertEqual(msg.cc_media_state, "ready")
        self.assertEqual(msg._cc_file().raw, PDF)
        msg._cc_expire_content(media_only=True)
        with patch.object(type(self.conn), "_defer") as defer:
            self.wiz.action_preview()
            self.wiz.action_apply()
            defer.assert_not_called()
        self.assertTrue(msg.cc_media_expired)
        self.assertFalse(msg.attachment_ids)

    def test_matched_media_without_file_warns_once_and_never_retries(self):
        row = self.pdf("EXPIRED")
        msg, _ = self._admit(row, row)
        self.wiz.action_preview()
        self.assertIn("Em comum sem arquivo: 0", self.wiz.summary)  # Still pending.
        msg.cc_media_state = "expired"  # The download URL expired, not the inbox policy.
        with patch.object(type(self.conn), "_defer") as defer:
            self.wiz.action_preview()
            self.assertIn("Em comum sem arquivo: 1", self.wiz.summary)
            self.wiz.action_apply()
            defer.assert_not_called()
        msg._cc_expire_content(media_only=True)
        self.wiz.action_preview()
        self.assertIn("Em comum sem arquivo: 0", self.wiz.summary)

    def test_limit_one_file_and_require_new_preview(self):
        self.rows = [self.pdf("A"), self.pdf("B", seconds=1), self.row("C", seconds=2, out=True)]
        self.wiz.action_preview()
        fingerprint = self.wiz.fingerprint
        with patch.object(type(self.conn), "_defer", return_value=True) as defer:
            self.wiz.action_apply()
            self.assertIn("Mídias para nova conferência: 1", self.wiz.summary)
            self.wiz.fingerprint = fingerprint
            with self.assertRaises(UserError):
                self.wiz.action_apply()
            self.wiz.action_preview()
            self.wiz.action_apply()
        ids = [call.args[1] for call in defer.call_args_list]
        messages = self.env["mail.message"].sudo().browse(ids)
        self.assertEqual(messages.mapped("cc_external_id"), ["B", "A"])
        self.assertFalse(messages.cc_channel_id.cc_episode_id)

    def test_no_capture_on_revocation_or_lost_access(self):
        msg, params = self._admit(self.pdf("A"))
        self.conn._apply_event(dict(action="message.revoked", remote="whatsapp:pn:901:pn:902",
                                    direction="in", native_id="A"))
        self._capture(msg, params, self.rows[0]).assert_not_called()
        self.assertFalse(msg.attachment_ids)
        msg, params = self._admit(self.pdf("B"))
        self.box.user_ids = [(3, self.manager.id)]
        self._capture(msg, params, self.rows[0]).assert_not_called()
        self.assertFalse(msg.attachment_ids)
        self.assertEqual(len(self.calls), 12)

    def test_access_removed_during_download_discards_bytes(self):
        row = self.pdf("DURING")
        msg, params = self._admit(row)
        self.detail_path = "/api/support/chats/902%40c.us/messages/false_902%40c.us_DURING?downloadMedia=true"
        self.detail = dict(row, media={"url": "/api/files/support/DURING.pdf"})

        def lose_access(*args):
            self.box.user_ids = [(3, self.manager.id)]
            return PDF

        with patch.object(Client, "download", side_effect=lose_access) as download:
            media._capture_one(
                SimpleNamespace(cursor=lambda: nullcontext(self.env.cr)), self.conn.id,
                self.conn.generation, msg.id, msg.cc_external_id, params,
            )
        download.assert_called_once()
        self.assertFalse(msg.attachment_ids)
        self.assertEqual(msg.cc_media_state, "failed")

    def test_new_digest_requires_a_new_preview(self):
        self.rows = [self.pdf("CHANGED")]
        self.wiz.action_preview()
        node = self.rows[0]["_data"]["Message"]["documentMessage"]
        node["fileSHA256"] = base64.b64encode(b"x" * 32).decode()
        with patch.object(type(self.conn), "_defer") as defer:
            with self.assertRaises(UserError):
                self.wiz.action_apply()
            defer.assert_not_called()

    def test_detail_identity_and_bytes(self):
        for ref in ("MISMATCH", "DIGEST", "BYTES"):
            row = self.pdf(ref)
            self.detail_path = f"/api/support/chats/902%40c.us/messages/false_902%40c.us_{ref}?downloadMedia=true"
            msg, params = self._admit(row)
            if ref == "MISMATCH":
                row["_data"]["Info"]["Chat"] = "903@c.us"
            elif ref == "DIGEST":
                row["_data"]["Message"]["documentMessage"]["fileSHA256"] = base64.b64encode(b"x"*32).decode()
            download = self._capture(msg, params, row, PDF.replace(b"1.5", b"1.6"))
            self.assertEqual(download.call_count, int(ref == "BYTES"))
            self.assertEqual(msg.cc_media_state, "failed" if ref == "BYTES" else "unavailable")
            self.assertFalse(msg.attachment_ids)

    def test_media_scope_and_retention(self):
        private = self.pdf("PRIVATE")
        private["_data"]["Message"]["documentMessage"]["viewOnce"] = True
        self.rows = [private, self.pdf("GROUP", peer="12@g.us"), self.pdf("OUT", out=True)]
        self.wiz.action_preview()
        self.assertFalse(self.wiz.fingerprint)
        self.rows = [self.pdf("OLD")]
        self.box.write({"retention_enabled": True, "retention_direct_media_days": 7})
        self.wiz.action_preview()
        self.assertFalse(self.wiz.fingerprint)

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

    def test_duplicate_identity_is_scoped_and_idempotent(self):
        self.rows = [
            self.row("A"), self.row("A"), self.row("A", out=True),
            self.row("A", peer="903@c.us"), self.row("A", peer="123@lid"),
        ]
        self.wiz.action_preview()
        self.assertIn("Diretas: 4", self.wiz.summary)
        self.assertIn("Só na WAHA: 4", self.wiz.summary)
        self.wiz.action_apply()
        self.assertIn("Novas mensagens: 4", self.wiz.summary)
        self.wiz.action_preview()
        self.assertIn("Em comum: 4", self.wiz.summary)
        self.wiz.action_apply()
        self.assertIn("Novas mensagens: 0", self.wiz.summary)
        self.assertEqual(len(self.ui.get_panel()["conversations"]), 3)

    def test_duplicate_file_is_one_capture(self):
        self._admit(self.pdf("FILE"), self.pdf("FILE"))
        self.assertIn("Mídias para nova conferência: 0", self.wiz.summary)

    def test_conflicting_history_is_not_applied(self):
        changed = self.row("A")
        changed["body"] = changed["_data"]["Message"]["conversation"] = "Other"
        for first, second in (
            (self.row("A"), changed),
            (self.row("A"), self.pdf("A")),
            (self.row("A", alt="123@lid"), self.pdf("A", peer="123@lid")),
        ):
            for self.rows in ([first, second], [second, first]):
                with self.assertRaisesRegex(UserError, "versões diferentes"):
                    self.wiz.action_preview()
        self.assertFalse(self.ui.get_panel()["conversations"])

    def test_known_addresses_cannot_hide_conflicting_history(self):
        self.conn._apply_event(history_item(self.row("FIRST", alt="123@lid"), self.me, self.conn.owner))
        first, second = self.row("A"), self.pdf("A", peer="123@lid")
        for self.rows in ([first, second], [second, first]):
            with self.assertRaisesRegex(UserError, "versões diferentes"):
                self.wiz.action_preview()
        self.assertFalse(self.wiz.fingerprint)
        # One explicit pair must still count once, and the other direction is distinct.
        self.rows = [self.row("A", alt="123@lid"), self.row("A", out=True, peer="123@lid")]
        self.wiz.action_preview()
        self.assertIn("Só na WAHA: 2", self.wiz.summary)
        self.wiz.action_apply()
        self.assertIn("Novas mensagens: 2", self.wiz.summary)

    def test_new_address_binding_invalidates_preview_even_before_id_matches(self):
        self.rows = [self.row("MISSING", peer="123@lid")]
        self.wiz.action_preview()
        self.conn._apply_event(history_item(self.row("LIVE", alt="123@lid"), self.me, self.conn.owner))
        with self.assertRaises(UserError):
            self.wiz.action_apply()
        (ch,) = self.ui.get_panel()["conversations"]
        self.assertEqual(len(self.ui.get_messages(ch["id"])), 1)
        self.wiz.action_preview()
        self.wiz.action_apply()
        self.assertEqual(len(self.ui.get_messages(ch["id"])), 2)

    def test_full_second_cannot_be_subdivided(self):
        self.wiz.stop = self.wiz.start
        rows = [self.row("FULL%d" % i) for i in range(100)]
        with patch.object(Client, "history", return_value=rows) as history:
            with self.assertRaisesRegex(UserError, "único segundo"):
                self.wiz.action_preview()
            history.assert_called_once_with(1700000000, 1700000000, 100)
        self.assertFalse(self.wiz.fingerprint)
        self.assertFalse(self.ui.get_panel()["conversations"])

    def test_live_text_invalidates_previous_preview(self):
        self.rows = [self.row("A"), self.pdf("FILE")]
        self.wiz.action_preview()
        self.conn._apply_event(history_item(self.rows[0], self.me, self.conn.owner))
        with patch.object(type(self.conn), "_defer") as defer:
            with self.assertRaises(UserError):
                self.wiz.action_apply()
            defer.assert_not_called()
        self.wiz.action_preview()
        self.assertIn("Em comum: 1", self.wiz.summary)
        self.assertIn("Só na WAHA: 1", self.wiz.summary)

    def test_answered_gap_does_not_open(self):
        self.rows = [self.row("A"), self.row("answer", 1, True)]
        self.wiz.action_preview()
        self.wiz.action_apply()
        (only,) = self.ui.get_panel()["conversations"]
        self.assertFalse(only["due"])
        self.assertTrue(only["resolved"])
        self.assertFalse(self.env["cc.episode"].sudo().search([("channel_id", "=", only["id"])]))

    def test_mixed_scope(self):
        bot = self.row("assistant", peer="990000000099@c.us")
        bot["_data"]["Info"].update(Chat="990000000099@bot", Sender="990000000099@bot")
        self.rows = [bot, self.row("text")]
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

    def test_revoke_mid_lookup_aborts_apply(self):
        self.rows = [self.row("A")]
        self.wiz.action_preview()

        def revoke(*args):
            self.box.write({"user_ids": [(3, self.manager.id)]})
            return self.rows

        with patch.object(Client, "history", side_effect=revoke), self.assertRaises(AccessError):
            self.wiz.action_apply()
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
