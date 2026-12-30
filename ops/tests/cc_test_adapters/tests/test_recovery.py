# License AGPL-3.0-or-later
import base64
import hashlib
import json
from datetime import timedelta, timezone
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

PEER = "pn:990000000031"
JID = PEER[3:] + "@s.whatsapp.net"
PDF = b"%PDF-1.5\nsynthetic\n%%EOF"
ENCODED = base64.b64encode(PDF).decode()
SHA = hashlib.sha256(PDF).digest()


@tagged("post_install", "-at_install")
class TestDirectRecovery(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.operator = new_test_user(cls.env, login="history_operator",
                                     groups="base.group_system,contact_center.group_agent")
        cls.agent = new_test_user(cls.env, login="history_agent", groups="contact_center.group_agent")
        cls.time = fields.Datetime.now() - timedelta(minutes=1)
        cls.iso = cls.time.replace(tzinfo=timezone.utc).isoformat()
        cls.stamp = int(cls.time.replace(tzinfo=timezone.utc).timestamp())

    def _setup(self, provider):
        self.downloads = []
        self.rows = []
        self.provider = provider
        server = self.env["cc.server"].sudo().create(
            dict(provider=provider, name="Lab", url="https://example.invalid")
        )
        self.box = self.env["cc.inbox"].sudo().create(dict(
            name=provider, user_ids=[(4, self.operator.id), (4, self.agent.id)]))
        self.route = self.env["cc.%s.connection" % provider].sudo().create(dict(
            server_id=server.id, box_id=self.box.id, session="lab", owner="990000000032",
            instance_id="7" if provider == "wuzapi" else "229800d4-7ee8-457b-8ede-e742484487ad",
            enabled=True,
        ))
        self.channel = self.route._event(dict(action="message", direction="in", peer=PEER, ref="LOCAL",
                                              name="Visitor", text="Local")).cc_channel_id
        action = self.route.with_user(self.operator).action_recovery()
        self.wizard = self.env[action["res_model"]].with_user(self.operator).create(dict(
            connection_id=action["context"]["default_connection_id"], channel_id=self.channel.id))
        transport = patch.object(type(self.route), "_client", return_value=self._api)
        transport.start()
        self.addCleanup(transport.stop)

    def _row(self, ref, text="Text", media=False):
        content = dict(conversation=text)
        if media:
            doc = dict(fileLength=len(PDF), mimetype="application/pdf", fileName="test.pdf")
            if self.provider == "wuzapi":
                digest = base64.b64encode(SHA).decode()
                doc.update(fileSHA256=digest, fileEncSHA256=digest,
                           directPath="/v/t123/fixture", mediaKey=digest, URL="https://example.invalid/unsafe")
            else:
                doc.update(fileSha256={str(i): b for i, b in enumerate(SHA)}, fileLength=dict(high=0, low=len(PDF)))
            content = dict(documentMessage=doc)
        if self.provider == "wuzapi":
            info = dict(ID=ref, Chat=JID, Sender=JID, IsFromMe=False, IsGroup=False, Timestamp=self.iso)
            return dict(user_id="7", chat_jid=JID, message_id=ref, message_type="document" if media else "text",
                        sender_jid=JID, data_json=json.dumps(dict(Info=info, Message=content)))
        return dict(key=dict(id=ref, fromMe=False, remoteJid=JID), instanceId=self.route.instance_id,
                    messageTimestamp=self.stamp, message=content, MessageUpdate=[])

    def _api(self, method, path, body=None):
        own = self.route.owner + "@s.whatsapp.net"
        if self.provider == "wuzapi":
            if path == "/session/status":
                return dict(success=True, data=dict(id="7", name="lab", connected=True, loggedIn=True, jid=own))
            if path.startswith("/chat/history?"):
                self.assertIn("limit=101", path)
                self.assertIn(PEER[3:] + "%40s.whatsapp.net", path)
                return dict(success=True, data=self.rows)
            self.assertEqual((method, path), ("POST", "/chat/downloaddocument"))
            self.assertEqual(body["Url"], "https://mmg.whatsapp.net/v/t123/fixture")
            self.downloads.append(path)
            return dict(success=True, data=dict(Data="data:application/pdf;base64," + self.encoded))
        if path == "/instance/connectionState/lab":
            return dict(instance=dict(instanceName="lab", state="open"))
        if path == "/instance/fetchInstances?instanceName=lab":
            return [dict(id=self.route.instance_id, name="lab", integration="WHATSAPP-BAILEYS",
                         connectionStatus="open", ownerJid=own)]
        if path == "/chat/findMessages/lab":
            self.assertEqual(body["where"]["key"]["remoteJid"], JID)
            self.assertEqual(body["offset"], 100)
            return dict(messages=dict(records=self.rows, total=len(self.rows), currentPage=1))
        self.assertEqual((method, path), ("POST", "/chat/getBase64FromMediaMessage/lab"))
        self.assertEqual(body["message"]["key"]["id"], "DOC")
        self.downloads.append(path)
        return {"base64": self.encoded}

    def _find(self, ref):
        return self.env["mail.message"].sudo().search([
            ("cc_channel_id", "=", self.channel.id), ("cc_external_id", "=", ref),
        ])

    def _exercise(self):
        self.rows = [self._row("LOCAL"), self._row("NEW"), self._row("DOC", media=True)]
        self.wizard.action_preview()
        self.assertTrue(self.wizard.fingerprint)
        self.assertFalse(self._find("NEW") or self._find("DOC") or self.downloads)
        self.rows[1] = self._row("NEW", text="Updated")
        with self.assertRaises(UserError):
            self.wizard.action_apply()
        self.assertFalse(self.downloads)
        self.wizard.action_preview()
        self.encoded = base64.b64encode(b"x" * len(PDF)).decode()
        with self.assertRaises(UserError):
            self.wizard.action_apply()
        self.assertFalse(self._find("NEW") or self._find("DOC"))
        self.encoded = ENCODED
        self.wizard.action_apply()
        self.assertEqual(len(self.downloads), 2)
        self.assertEqual(self._find("LOCAL")._cc_text(), "Local")
        self.assertEqual(self._find("NEW")._cc_text(), "Updated")
        msg = self._find("DOC").ensure_one()
        self.assertEqual(msg.date, self.time)
        self.assertEqual(msg._cc_file().raw, PDF)
        self.assertFalse(msg.attachment_ids.public or msg.attachment_ids.access_token)
        self.wizard.action_preview()
        self.assertFalse(self.wizard.fingerprint)
        msg._cc_expire_content(media_only=True)
        self.wizard.action_preview()
        self.assertFalse(self.wizard.fingerprint)
        self.assertFalse(msg.attachment_ids)
        self.assertEqual(len(self.downloads), 2)

    def _incoming_pdf(self, ref="DOC", *, unsupported=False, stamp=None):
        media = dict(kind="pdf", mime="application/pdf", name="test.pdf")
        if unsupported:
            media["base64"] = "invalid!"
        msg = self.route._event(dict(action="message", direction="in", peer=PEER, ref=ref,
                                     timestamp=stamp or self.stamp, text="Original", media=media))
        self.assertEqual(msg.cc_media_state, "unsupported" if unsupported else "unavailable")
        return msg

    def _single_capture(self, provider, *, unsupported=False):
        self._setup(provider)
        self.assertFalse(self.route.connection_id.outbound)
        self.assertIn("recover_media", self.route._cc_capabilities())
        msg = self._incoming_pdf(unsupported=unsupported)
        operator = msg.with_user(self.operator)
        self.assertTrue(operator.cc_retry_capture)
        # Both an unrelated text and another PDF share the exact timestamp.
        self.rows = [self._row("NEW"), self._row("OTHER", media=True), self._row("DOC", media=True)]
        self.encoded = ENCODED
        operator.action_cc_retry_capture()
        self.assertEqual(self._find("DOC"), msg)
        self.assertFalse(self._find("NEW") or self._find("OTHER"))
        self.assertEqual((msg.date, msg._cc_text()), (self.time, "Original"))
        self.assertEqual(msg.cc_media_state, "ready")
        self.assertEqual(msg._cc_file().raw, PDF)
        self.assertFalse(msg.attachment_ids.public or msg.attachment_ids.access_token)
        self.assertEqual(len(self.downloads), 1)
        self.assertFalse(operator.cc_retry_capture)
        with patch.object(type(self.route), "_client") as client:
            with self.assertRaises(UserError):
                operator.action_cc_retry_capture()
            client.assert_not_called()

    def test_wuzapi_capture_single_missing_file(self):
        self._single_capture("wuzapi")

    def test_evolution_capture_single_unsupported_file(self):
        self._single_capture("evolution", unsupported=True)

    def test_capture_checks_access_capability_age_and_generation_before_lookup(self):
        self._setup("wuzapi")
        msg = self._incoming_pdf()
        old = self._incoming_pdf("OLD", stamp=self.stamp - 24 * 3600)
        operator = msg.with_user(self.operator)
        with patch.object(type(self.route), "_client") as client:
            with self.assertRaises(AccessError):
                msg.with_user(self.agent).action_cc_retry_capture()
            with patch.object(type(self.route), "_cc_capabilities", return_value=[]):
                self.assertFalse(operator.cc_retry_capture)
                with self.assertRaises(UserError):
                    operator.action_cc_retry_capture()
            self.assertFalse(old.with_user(self.operator).cc_retry_capture)
            with self.assertRaises(UserError):
                old.with_user(self.operator).action_cc_retry_capture()
            self.route.enabled = False
            self.assertNotIn("recover_media", self.route._cc_capabilities())
            self.route.enabled = True
            self.assertNotEqual(msg.cc_generation, self.route.generation)
            with self.assertRaises(UserError):
                operator.action_cc_retry_capture()
            client.assert_not_called()

    def test_capture_rejects_conflicting_ids_and_corrupt_bytes(self):
        self._setup("evolution")
        msg = self._incoming_pdf()
        retry = msg.with_user(self.operator).action_cc_retry_capture
        self.rows = [self._row("DOC", media=True), self._row("DOC", media=True)]
        self.rows[1]["message"]["documentMessage"]["fileName"] = "conflict.pdf"
        with self.assertRaises(UserError):
            retry()
        self.assertFalse(self.downloads or msg.attachment_ids)
        self.rows.pop()
        self.encoded = base64.b64encode(b"x" * len(PDF)).decode()
        with self.assertRaises(UserError):
            retry()
        self.assertEqual(len(self.downloads), 1)
        self.assertFalse(msg.attachment_ids)
        self.assertEqual(msg.cc_media_state, "unavailable")

    def test_wuzapi_history_without_eager_download(self):
        self._setup("wuzapi")
        self._exercise()

    def test_wuzapi_empty_phone_does_not_hide_lid_history(self):
        self._setup("wuzapi")
        lid = "990000000045@lid"
        self.channel._cc_bind({self.route._prefix() + "lid:990000000045"})
        row = self._row("ON_LID")
        data = json.loads(row["data_json"])
        data["Info"].update(Chat=lid, Sender=lid)
        row.update(chat_jid=lid, sender_jid=lid, data_json=json.dumps(data))

        def api(method, path, body=None):
            if "chat_jid=" in path:
                return dict(success=True, code=200, data=[row] if "%40lid" in path else None)
            return self._api(method, path, body)

        with patch.object(type(self.route), "_client", return_value=api):
            self.wizard.action_preview()
            self.wizard.action_apply()
            self.assertTrue(self._find("ON_LID"))
            self.wizard.action_preview()
            self.assertFalse(self.wizard.fingerprint)
        for bad in (dict(success=False, code=200, data=None), dict(success=True, code=500, data=None),
                    dict(success=True, code=200, data={}), dict(success=True, data=None)):
            with self.assertRaises(ValueError):
                self.route._history(lambda *_: bad, PEER, self.stamp, self.stamp)

    def test_evolution_history_without_eager_download(self):
        self._setup("evolution")
        self._exercise()

    def test_revoked_unavailable_and_early_deletion(self):
        self._setup("evolution")
        self.rows = [self._row("DELETED"), self._row("EARLY"), self._row("DOC", media=True)]
        self.rows[0]["MessageUpdate"] = [{"status": "DELETED"}]
        self.route._event(dict(action="revoke", direction="in", peer=PEER, ref="EARLY"))
        msg = self.route._event(dict(action="message", direction="in", peer=PEER, ref="DOC", text="",
                                     media=dict(kind="pdf", mime="application/pdf", name="test.pdf")))
        self.assertEqual(msg.cc_media_state, "unavailable")
        self.encoded = ENCODED
        self.wizard.action_preview()
        self.wizard.action_apply()
        self.assertEqual(msg.cc_media_state, "ready")
        self.assertFalse(self._find("DELETED") or self._find("EARLY"))
        self.route._event(dict(action="revoke", direction="in", peer=PEER, ref="DOC"))
        self.wizard.action_preview()
        self.assertFalse(self.wizard.fingerprint)
        self.assertFalse(msg.attachment_ids)
        self.assertEqual(len(self.downloads), 1)

    def test_wuzapi_ignore_changed_history_and_reject_cross_chat(self):
        self._setup("wuzapi")
        self.rows = [self._row("A"), self._row("B"),
                     dict(self._row("DEL"), message_type="delete", text_content="A"),
                     dict(self._row("EDIT"), message_type="edit", quoted_message_id="B")]
        self.wizard.action_preview()
        self.assertFalse(self.wizard.fingerprint)
        self.rows.append(dict(self._row("C"), chat_jid="990000000042@s.whatsapp.net"))
        with self.assertRaises(UserError):
            self.wizard.action_preview()

    def test_admin_team_and_route_still_required(self):
        self._setup("evolution")
        with self.assertRaises(AccessError):
            self.route.with_user(self.agent).action_recovery()
        self.rows = [self._row("NEW")]
        self.wizard.action_preview()
        self.route.enabled = False
        with self.assertRaises(AccessError):
            self.wizard.action_apply()
        self.route.enabled = True
        with self.assertRaises(UserError):
            self.wizard.action_apply()
        self.wizard.action_preview()
        self.box.write({"user_ids": [(3, self.operator.id)]})
        with self.assertRaises(AccessError):
            self.wizard.action_apply()
        self.assertFalse(self._find("NEW"))

    def test_reject_ambiguous_or_incomplete_window(self):
        self._setup("evolution")
        for rows in ([self._row("M"), self._row("M", text="Different")],
                     [self._row("M")] * 101, [dict(self._row("M"), instanceId="foreign")]):
            self.rows = rows
            with self.assertRaises(UserError):
                self.wizard.action_preview()
        self.wizard.start = self.wizard.stop - timedelta(hours=2)
        with self.assertRaises(UserError):
            self.wizard.action_preview()
