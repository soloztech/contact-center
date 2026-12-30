# License AGPL-3.0-or-later
from unittest.mock import Mock, call

from odoo.tests.common import BaseCase

from odoo.addons.contact_center_whatsapp.evolution import protocol as api


OWNER = "990000000001"
ADDRESS = "990000000002"
JID = ADDRESS + "@s.whatsapp.net"
TARGET = "pn:" + ADDRESS
INSTANCE = "c0240a87-6b38-47f3-9e88-02dd6aeac1a9"
KEY = dict(id="ABCD1234", remoteJid=JID, fromMe=False)
ROW = dict(key=KEY, instanceId=INSTANCE, message={"conversation": "Hello"}, messageTimestamp=1766000000)


def decode(event, row):
    body = dict(event=event, instance="lab", sender=OWNER + "@s.whatsapp.net", data=row)
    return api.decode(body, "lab", OWNER, instance_id=INSTANCE)


class TestEvolutionProtocol(BaseCase):
    def test_authenticate_and_bind_sender(self):
        api.authenticate(b"{}", {"X-CC-Webhook-Token": "test"}, "test")
        for headers in ({}, {"apikey": "test"}, {"X-CC-Webhook-Token": "other"}):
            with self.assertRaises(api.Invalid):
                api.authenticate(b'{"apikey":"test"}', headers, "test")
        for instance, sender in (("lab", JID), ("other", OWNER + "@s.whatsapp.net")):
            with self.assertRaises(api.Invalid):
                api.decode(dict(instance=instance, sender=sender, event="messages.upsert", data=ROW),
                           "lab", OWNER, instance_id=INSTANCE)

    def test_open_instance_is_not_proof_of_ownership(self):
        active = {"instance": dict(instanceName="lab", state="open")}
        row = dict(name="lab", ownerJid=OWNER + ":2@s.whatsapp.net", id=INSTANCE,
                   integration="WHATSAPP-BAILEYS", connectionStatus="open")
        client = Mock(side_effect=[active, [row]])
        api.verify(client, "lab", OWNER, instance_id=INSTANCE)
        self.assertEqual(client.call_args_list, [
            call("GET", "/instance/connectionState/lab"),
            call("GET", "/instance/fetchInstances?instanceName=lab"),
        ])
        for bad in ([], [row, row], [dict(row, ownerJid=JID)], [dict(row, id="other")],
                    [dict(row, integration="WHATSAPP-BUSINESS")], [dict(row, connectionStatus="close")]):
            with self.assertRaises(api.Invalid):
                api.verify(Mock(side_effect=[active, bad]), "lab", OWNER, instance_id=INSTANCE)

    def test_lookup(self):
        row = dict(number=ADDRESS, jid=JID, exists=True)
        client = Mock(return_value=[row])
        self.assertEqual(api.lookup(client, "lab", ADDRESS), (TARGET, None))
        client.assert_called_once_with("POST", "/chat/whatsappNumbers/lab", {"numbers": [ADDRESS]})
        for bad in (dict(row, exists=False), dict(row, jid=OWNER + "@s.whatsapp.net")):
            with self.assertRaises(api.Invalid):
                api.lookup(Mock(return_value=[bad]), "lab", ADDRESS)

    def test_batch_text_quote_and_echo(self):
        group = dict(ROW, key=dict(KEY, remoteJid="12345@g.us"))
        quoted = dict(ROW, contextInfo={"stanzaId": "ORIGINAL"}, key=dict(KEY, remoteJidAlt="12345678901@lid"))
        entry, = decode("messages.upsert", [group, quoted])
        self.assertEqual((entry["direction"], entry["text"], entry["quote"]), ("in", "Hello", "ORIGINAL"))
        self.assertEqual((entry["peer"], entry["aliases"]), (TARGET, ["lid:12345678901"]))
        echo = dict(ROW, key=dict(KEY, fromMe=True))
        self.assertEqual(decode("send.message", echo), decode("messages.upsert", echo))
        self.assertEqual(decode("send.message", echo)[0]["direction"], "out")
        for bad in (dict(ROW, instanceId="other"), dict(ROW, key=dict(KEY, fromMe=1)),
                    dict(ROW, key=dict(KEY, remoteJidAlt=OWNER + "@s.whatsapp.net"))):
            with self.assertRaises(api.Invalid):
                decode("messages.upsert", [ROW, bad])

    def test_ack_uses_native_id_and_ignores_poll_or_self_read(self):
        row = dict(keyId=KEY["id"], messageId="db-id", fromMe=True, status="READ",
                   remoteJid=JID, instanceId=INSTANCE)
        for state, expected in (("SERVER_ACK", "sent"), ("DELIVERY_ACK", "delivered"),
                                ("READ", "read"), ("PLAYED", "played")):
            entry, = decode("messages.update", dict(row, status=state))
            self.assertEqual((entry["action"], entry["state"], entry["ref"]), ("ack", expected, KEY["id"]))
        self.assertFalse(decode("messages.update", dict(row, fromMe=False)))
        self.assertFalse(decode("messages.update", dict(row, pollUpdates=[], status="SERVER_ACK")))

    def test_edit_and_revoke(self):
        edit = dict(key=KEY, type=14, timestampMs="1766000000456", editedMessage={"conversation": "Changed"})
        result, = decode("messages.edited", edit)
        self.assertEqual((result["action"], result["timestamp"], result["text"]), ("edit", 1766000000, "Changed"))
        for row in (dict(KEY, status="DELETED"), dict(ROW, status="DELETED", id="database")):
            result, = decode("messages.delete", row)
            self.assertEqual((result["action"], result["ref"]), ("revoke", KEY["id"]))
        self.assertFalse(decode("messages.edited", {"type": 3}))
        long_ms = {"low": 1766000000456 % 2**32, "high": 1766000000456 // 2**32}
        if long_ms["low"] >= 2**31:
            long_ms["low"] -= 2**32
        edit.update(timestampMs=long_ms, key=dict(KEY, fromMe=True))
        self.assertEqual(decode("send.message.update", edit)[0]["timestamp"], 1766000000)

    def test_text_send_and_response_scope(self):
        result = dict(ROW, key=dict(KEY, fromMe=True))
        client = Mock(return_value=result)
        quoted = dict(ref="PARENT", direction="in", text="Question")
        args = ("lab", TARGET, "Hello", quoted, None, False)
        self.assertEqual(api.send(client, *args, instance_id=INSTANCE), KEY["id"])
        client.assert_called_once_with("POST", "/message/sendText/lab", {
            "number": JID, "text": "Hello", "linkPreview": False,
            "quoted": {"key": dict(KEY, id="PARENT"), "message": {"conversation": "Question"}},
        })
        for bad in (ROW, dict(result, instanceId="other"), dict(result, status="ERROR"),
                    dict(result, key=dict(result["key"], remoteJid=OWNER + "@s.whatsapp.net"))):
            with self.assertRaises(api.Invalid):
                api.send(Mock(return_value=bad), *args, instance_id=INSTANCE)

    def test_media(self):
        doc = dict(mimetype="application/pdf", fileName="demo.pdf", caption="File")
        row = dict(ROW, message=dict(documentMessage=doc, base64="JVBERi0="))
        entry, = decode("messages.upsert", row)
        self.assertEqual((entry["media"]["base64"], entry["text"]), ("JVBERi0=", "File"))
        client = Mock(return_value=dict(row, key=dict(KEY, fromMe=True)))
        media = dict(kind="pdf", mime="application/pdf", name="demo.pdf", base64="JVBERi0=")
        api.send(client, "lab", TARGET, "File", None, media, False, instance_id=INSTANCE)
        client.assert_called_once_with("POST", "/message/sendMedia/lab",
                                       dict(doc, number=JID, media=media["base64"], mediatype="document"))
        for kind, mime in (("image", "image/png"), ("audio", "audio/mpeg"), ("video", "video/mp4")):
            client.reset_mock()
            item = dict(media, kind=kind, mime=mime, name="demo." + mime.split("/")[1])
            api.send(client, "lab", TARGET, "", None, item, False, instance_id=INSTANCE)
            body = dict(number=JID, mediatype=kind, media=item["base64"], caption="")
            if kind != "image":
                body.update(fileName=item["name"], mimetype=mime)
            client.assert_called_once_with("POST", "/message/sendMedia/lab", body)
        voice = dict(kind="voice", mime="audio/webm", name="demo.webm", base64="GkXfow==")
        client.reset_mock()
        with self.assertRaises(api.Invalid):
            api.send(client, "lab", TARGET, "", dict(ref="PARENT", direction="in", text="Q"),
                     voice, False, instance_id=INSTANCE)
        client.assert_not_called()
        api.send(client, "lab", TARGET, "", None, voice, False, instance_id=INSTANCE)
        client.assert_called_once_with("POST", "/message/sendWhatsAppAudio/lab",
                                       {"number": JID, "audio": voice["base64"], "encoding": True})
