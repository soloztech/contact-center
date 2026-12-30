# License AGPL-3.0-or-later
import base64
import hashlib
import hmac
import json
from contextlib import nullcontext
from unittest.mock import Mock, patch

from odoo.exceptions import ValidationError
from odoo.tests import tagged
from odoo.tests.common import BaseCase, TransactionCase, new_test_user

from odoo.addons.contact_center_whatsapp.wuzapi import protocol as api, recovery


OWNER = "990000000001"
OWN = OWNER + "@s.whatsapp.net"
ADDRESS = "990000000002"
JID = ADDRESS + "@s.whatsapp.net"
INSTANCE = "0123456789abcdef" * 2
SECRET = "only-for-tests" * 3
RESERVED = "3EB00123456789ABCDEF01"
INFO = dict(ID="MSG1", Chat=JID, Sender=JID, IsFromMe=False, IsGroup=False, PushName="Test")
BODY = dict(type="Message", instanceName="lab", userID=INSTANCE)
TEXT = dict(BODY, event=dict(Info=INFO, Message={"conversation": "Hello"}))


def decode(body):
    return api.decode(body, "lab", OWNER, instance_id=INSTANCE)


def signed(data):
    raw = json.dumps(data).encode()
    return raw, {"x-hmac-signature": hmac.digest(SECRET.encode(), raw, "sha256").hex()}


class TestWuzProtocol(BaseCase):
    def test_signed_bytes_and_instance(self):
        raw, headers = signed(TEXT)
        api.authenticate(raw, headers, SECRET)
        for body, signature, key in ((raw + b" ", headers, SECRET), (raw, {}, SECRET),
                                     (raw, headers, ""), (raw, headers, "other")):
            with self.assertRaises(api.Invalid):
                api.authenticate(body, signature, key)
        for other in (dict(TEXT, userID="other"), dict(TEXT, instanceName="other")):
            with self.assertRaises(api.Invalid):
                decode(other)

    def test_peer_identity(self):
        info = dict(INFO, SenderAlt="998877665544@lid")
        event = dict(Info=info, Message={"extendedTextMessage": {
            "text": "Hello", "contextInfo": {"stanzaID": "ORIGINAL"}}})
        item, = decode(dict(BODY, event=event))
        self.assertEqual(item["quote"], "ORIGINAL")
        self.assertEqual(item["aliases"], ["lid:998877665544"])
        for bad in (dict(Sender=OWN), dict(IsFromMe=0), dict(SenderAlt=OWN), dict(IsFromMe=True)):
            with self.assertRaises(api.Invalid):
                decode(dict(BODY, event=dict(event, Info=dict(info, **bad))))
        self.assertFalse(decode(dict(BODY, event=dict(event, Info=dict(info, Chat="990001@g.us")))))
        self.assertFalse(decode(dict(BODY, event=dict(event, IsViewOnce=True))))

    def test_echo_and_batched_receipts(self):
        echo = dict(INFO, Sender=OWN, SenderAlt="998877665544@lid", IsFromMe=True)
        item, = decode(dict(BODY, event=dict(TEXT["event"], Info=echo)))
        self.assertEqual((item["direction"], item["peer"], item["aliases"]), ("out", "pn:" + ADDRESS, []))
        info = dict(INFO, MessageIDs=["A", "B", "A"])
        body = dict(BODY, type="ReadReceipt", event=info)
        for value, state in (("Read", "read"), ("Delivered", "delivered")):
            items = decode(dict(body, state=value))
            self.assertEqual([(i["ref"], i["state"]) for i in items], [("A", state), ("B", state)])
        self.assertFalse(decode(dict(body, state="ReadSelf")))
        self.assertFalse(decode(dict(body, state="Read", event=dict(info, IsFromMe=True))))
        with self.assertRaises(api.Invalid):
            decode(dict(body, state="Read", event=dict(info, MessageIDs=["A", None])))

    def test_media_edit_revoke(self):
        info = dict(INFO, Timestamp="2026-01-21T22:03:01Z")
        event = dict(Info=info, Message={"audioMessage": {"PTT": True, "mimetype": "audio/ogg"}})
        item, = decode(dict(BODY, base64="YQ==", event=event))
        self.assertEqual((item["media"]["kind"], item["media"]["base64"]), ("voice", "YQ=="))
        for kind, action in ((0, "revoke"), (14, "edit")):
            control = dict(type=kind, key={"ID": "ORIGINAL"}, editedMessage={"conversation": "Updated"})
            item, = decode(dict(BODY, event=dict(Info=info, Message=dict(protocolMessage=control))))
            self.assertEqual((item["action"], item["ref"], item["direction"]), (action, "ORIGINAL", "in"))
            if kind:
                self.assertEqual(item["text"], "Updated")

    def test_owner_and_lookup(self):
        data = dict(connected=True, loggedIn=True, id=INSTANCE, name="lab", jid=OWNER + ":2@s.whatsapp.net")
        call = Mock(return_value=dict(success=True, data=data))
        api.verify(call, "lab", OWNER, instance_id=INSTANCE)
        call.assert_called_once_with("GET", "/session/status")
        for bad in (dict(jid=JID), dict(loggedIn=False), dict(id="other"), dict(name="other")):
            call.return_value = dict(success=True, data=dict(data, **bad))
            with self.assertRaises(api.Invalid):
                api.verify(call, "lab", OWNER, instance_id=INSTANCE)
        user = dict(Query=ADDRESS, IsInWhatsapp=True, JID=JID)
        call.return_value = dict(success=True, data={"Users": [user]})
        self.assertEqual(api.lookup(call, "lab", ADDRESS), ("pn:" + ADDRESS, None))
        user["JID"] = OWN
        with self.assertRaises(api.Invalid):
            api.lookup(call, "lab", ADDRESS)

    def test_lookup_lid_requires_matching_pair(self):
        lid = "990000000077@lid"
        user = dict(Query="+" + ADDRESS, IsInWhatsapp=True, JID=lid)
        check = dict(success=True, data={"Users": [user]})
        pair = dict(jid=JID, lid=lid)
        call = Mock(side_effect=[check, dict(success=True, data=pair)])
        self.assertEqual(api.lookup(call, "lab", ADDRESS), ("pn:" + ADDRESS, "lid:990000000077"))
        call.assert_called_with("GET", "/user/lid/" + ADDRESS)
        for wrong in (dict(pair, jid=OWN), dict(pair, lid="990000000078@lid"), {}, dict(pair, jid=lid)):
            call = Mock(side_effect=[check, dict(success=True, data=wrong)])
            with self.assertRaises(api.Invalid):
                api.lookup(call, "lab", ADDRESS)

    def test_send_captioned_media(self):
        call = Mock(return_value=dict(success=True, data={"Id": RESERVED}))
        quote = dict(ref="MSG1", text="Hello", direction="in", owner=OWNER)
        for kind, mime, field in (("pdf", "application/pdf", "Document"), ("image", "image/png", "Image"),
                                  ("video", "video/mp4", "Video"), ("file", "text/plain", "Document")):
            data = dict(kind=kind, name="file", mime=mime, base64="YQ==")
            api.send(call, "lab", "pn:" + ADDRESS, "Caption", quote, data, RESERVED, instance_id=INSTANCE)
            method, path, body = call.call_args.args
            self.assertEqual((method, path), ("POST", "/chat/send/" + field.lower()))
            self.assertEqual(body[field], "data:" + mime + ";base64,YQ==")
            self.assertEqual(body["Caption"], "Caption")
            self.assertEqual(body["ContextInfo"]["participant"], JID)
            if field == "Document":
                self.assertEqual(body["FileName"], "file")

    def test_send_reservation_quote_and_audio(self):
        call = Mock(return_value=dict(success=True, data={"Id": RESERVED}))
        quote = dict(ref="MSG1", text="Hello", direction="out", owner=OWNER)
        args = call, "lab", "lid:998877665544"
        self.assertEqual(api.send(*args, "Answer", quote, None, RESERVED, instance_id=INSTANCE), RESERVED)
        call.assert_called_once_with("POST", "/chat/send/text", dict(
            Phone="998877665544@lid", Body="Answer", Id=RESERVED,
            ContextInfo=dict(stanzaID="MSG1", participant=OWN), QuotedMessage=dict(conversation="Hello")))
        data = dict(kind="audio", name="test.mp3", mime="audio/mpeg", base64="YQ==")
        api.send(*args, "", None, data, RESERVED, instance_id=INSTANCE)
        self.assertIs(call.call_args.args[2]["ptt"], False)
        self.assertNotIn("voice", api.CAPS)
        with self.assertRaises(api.Invalid):
            api.validate("", None, "voice")
        with self.assertRaises(api.Invalid):
            api.validate("caption", None, "audio")
        call.return_value = dict(success=True, data={"Id": "DIFFERENT"})
        with self.assertRaises(api.Invalid):
            api.send(*args, "Answer", None, None, RESERVED, instance_id=INSTANCE)
        self.assertEqual(call.call_count, 3)


@tagged("post_install", "-at_install")
class TestWuzInbox(TransactionCase):
    def test_immutable_https_origin(self):
        servers = self.env["cc.server"].sudo()
        for url in ("https://example.invalid/path", "http://example.invalid", "https://app@example.invalid"):
            with self.assertRaises(ValidationError):
                servers.create({"provider": "wuzapi", "name": "Test", "url": url})
        server = servers.create({"provider": "wuzapi", "name": "Test", "url": "https://example.invalid"})
        with self.assertRaises(ValidationError):
            server.write({"url": "https://other.invalid"})

    def test_signed_delivery(self):
        agent = new_test_user(self.env, login="wuz_inbox_test", groups="contact_center.group_agent")
        box = self.env["cc.inbox"].sudo().create(dict(name="Wuz", user_ids=[(4, agent.id)]))
        server = self.env["cc.server"].sudo().create(
            dict(provider="wuzapi", name="Lab", url="https://example.invalid")
        )
        conn = self.env["cc.wuzapi.connection"].sudo().create(dict(
            box_id=box.id, server_id=server.id, owner=OWNER, session="lab",
            instance_id=INSTANCE, enabled=True, allow_send=True))
        panel = box.with_user(agent)
        with patch.dict("os.environ", {"CC_WUZAPI_SECRET_" + conn.route_id.upper(): SECRET}), patch(
            "requests.sessions.Session.request", side_effect=AssertionError("Unexpected HTTP")
        ):
            for _ in range(2):
                conn._ingest(*signed(TEXT))
            raw, headers = signed(dict(TEXT, userID="other"))
            with self.assertRaises(api.Invalid):
                conn._ingest(raw, headers)
            data = panel.get_panel(filters={})
            self.assertEqual(data["boxes"][0]["provider"], "wuzapi")
            row, = data["conversations"]
            self.assertEqual(row["destination"], "pn:" + ADDRESS)
            original, = panel.get_messages(row["id"])
            self.assertEqual(original["body"], "Hello")
            echo = dict(INFO, Sender=OWN, IsFromMe=True, ID="MSG2")
            conn._ingest(*signed(dict(BODY, event=dict(Info=echo, Message={"conversation": "Reply"}))))
            receipt = dict(BODY, type="ReadReceipt", event=dict(INFO, MessageIDs=["MSG2"]), state="Read")
            conn._ingest(*signed(receipt))
            rows = panel.get_messages(row["id"])
            self.assertEqual([r["state"] for r in rows], ["received", "read"])

    def test_download_after_commit(self):
        server = self.env["cc.server"].sudo().create(
            dict(provider="wuzapi", name="Lab", url="https://example.invalid")
        )
        box = self.env["cc.inbox"].sudo().create(dict(name="Wuz", group_policy="all"))
        conn = self.env["cc.wuzapi.connection"].sudo().create(dict(
            box_id=box.id, server_id=server.id, owner=OWNER, session="lab", instance_id=INSTANCE, enabled=True))
        original = b"<nfe>offline</nfe>"
        digest = base64.b64encode(hashlib.sha256(original).digest()).decode()
        part = dict(fileLength=len(original), mimetype="text/xml", fileName="a.xml", directPath="/o1/v/image?token=t",
                    fileSHA256=digest, fileEncSHA256=digest, mediaKey=digest, URL="https://example.invalid/a")
        def packet(info, **values):
            return dict(BODY, event=dict(Info=info, Message={"documentMessage": dict(part, **values)}))
        for path in ("/o1/v/image", "/v/a/b?foo=bar"):
            self.assertEqual(decode(packet(INFO, directPath=path))[0]["media"]["locator"]["Url"],
                             "https://mmg.whatsapp.net" + path)
        for bad in (dict(directPath="/v/../b"), dict(directPath="//test"), dict(mediaKey="!"),
                    dict(fileLength=100000001), dict(fileSHA256="!"), dict(directPath="/v/%2e%2e/a")):
            self.assertNotIn("locator", decode(packet(INFO, **bad))[0]["media"])

        def response(data):
            return dict(success=True, data=dict(Data="data:text/xml;base64," + base64.b64encode(data).decode()))
        call = Mock(return_value=response(original))
        with patch.dict("os.environ", {"CC_WUZAPI_SECRET_" + conn.route_id.upper(): SECRET}), patch.object(
            type(conn), "_client", return_value=call
        ), patch.object(recovery, "partial", wraps=recovery.partial) as after:
            conn._ingest(*signed(packet(INFO)))
            call.assert_not_called()
            cb = after.call_args.args
            mid = cb[4]
            msg = self.env["mail.message"].sudo().browse(mid)
            def fire(callback):
                recovery._capture(Mock(cursor=lambda: nullcontext(self.env.cr)), *callback[2:])
            call.return_value = response(b"x" * len(original))
            fire(cb)
            self.assertEqual(msg.cc_media_state, "unavailable")
            self.assertFalse(msg.attachment_ids)
            call.return_value = response(original)
            fire(cb)
            self.assertEqual(call.call_args.args[:2], ("POST", "/chat/downloaddocument"))
            self.assertEqual(msg.cc_media_state, "ready")
            self.assertEqual(msg.attachment_ids.raw, original)
            call.reset_mock()
            fire(cb)
            conn._ingest(*signed(packet(INFO)))
            call.assert_not_called()
            self.assertEqual(after.call_count, 1)
            conn._ingest(*signed(packet(dict(INFO, ID="MSG3"))))
            cb = after.call_args.args
            conn._revoke(self.env["mail.message"].sudo().browse(cb[4]))
            fire(cb)
            call.assert_not_called()

            group = dict(INFO, ID="MSG4", Chat="990000000003@g.us", IsGroup=True, Timestamp="2030-01-01T12:00:00Z")
            conn._ingest(*signed(packet(group)))
            cb = after.call_args.args
            group_msg = self.env["mail.message"].sudo().browse(cb[4])
            self.assertTrue(group_msg.cc_channel_id.cc_is_group)
            fire(cb)
            self.assertEqual(group_msg.attachment_ids.raw, original)
            conn._ingest(*signed(packet(dict(group, ID="MSG5"))))
            cb = after.call_args.args
            box.write({"group_policy": "none"})
            call.reset_mock()
            fire(cb)
            call.assert_not_called()
