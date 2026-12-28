# License AGPL-3.0-or-later
"""Run with python3 -B -m unittest discover -s ops -p test_relay_policy.py."""

import time
import unittest
from unittest.mock import MagicMock, Mock
from urllib.parse import quote

import relay_policy as policy

PN = "990000000002@c.us"
GROUP = "12077701@g.us"
LID = "00123@lid"
CHAT = quote(PN, safe="")
ROOT = "/api/demo"
TEAM = ROOT + "/groups/" + quote(GROUP, safe="")
LABELS = ROOT + "/labels/chats/" + CHAT
BASE = dict(session="demo", chatId=PN)
FLAGS = ["actions", "participants", "photos", "mentions", "group_admin", "interactive",
         "presence", "signal", "seen", "labels", "labels_add"]


class TestPolicy(unittest.TestCase):
    def setUp(self):
        self.route = dict(send=True, features=FLAGS)
        self.session = Mock()
        self.query = Mock()
        self.send = Mock(side_effect=self.reserved)
        self.remote = Mock()
        self.fetch = MagicMock()
        self.ids = {"R"}

    def call(self, method, path, body=None):
        return policy.dispatch("demo", self.route, method, path, body,
                               self.session, self.query, self.send, self.remote, self.fetch)

    def reserved(self, name, path, body):
        # Simulate the original send() reservation gate, never load the active relay.
        result = policy.reserved(self.route, path, body)
        if body["id"] not in self.ids:
            raise PermissionError()
        self.ids.remove(body["id"])
        return result

    def rejected(self, method, path, body=None):
        previous = self.remote.call_count
        with self.assertRaises(PermissionError):
            self.call(method, path, body)
        self.assertEqual(self.remote.call_count, previous)

    def test_allowed_queries_and_reserved_text(self):
        for path in ("/api/sessions/demo", ROOT + "/new-message-id", ROOT + "/lids/pn/990000000002",
                     ROOT + "/groups?exclude=participants&sortBy=id&sortOrder=asc&limit=100&offset=0",
                     "/api/contacts/check-exists?phone=990000000002&session=demo",
                     ROOT + "/chats/" + CHAT + "/messages/A%3A1?downloadMedia=false",
                     ROOT + "/chats/all/messages?filter.timestamp.gte=1&filter.timestamp.lte=2"
                     "&sortOrder=asc&limit=100&downloadMedia=false&merge=true"):
            self.call("GET", path)
            self.query.assert_called_with("demo", path)
        self.route.pop("features")
        body = dict(BASE, id="R", text="texto", linkPreview=False)
        self.assertEqual(self.call("POST", "/api/sendText", body), dict(text="texto", linkPreview=False))
        self.rejected("POST", "/api/sendText", body)
        self.remote.assert_not_called()

    def test_single_history_media_is_bound_to_its_inbound_chat(self):
        self.route.update(send=False, owner="990000000001@c.us", lid=LID)
        ref = "A_B-2"
        key = "false_" + PN + "_" + ref
        path = ROOT + "/chats/" + CHAT + "/messages/" + quote(key, safe="") + "?downloadMedia=true"
        for invalid in (
            path.replace("demo", "other"), path.replace("false_", "true_"),
            path.replace(CHAT, quote(GROUP), 2), path.replace(CHAT, quote(LID)),
            path.replace(CHAT, "990000000001%40c.us"), path.replace(CHAT, quote(LID), 1),
            path.replace("%40", "@"), path.replace(ref, "%2F"), path.replace(ref, "x" * 201),
            path + "&other=true", ROOT + "/chats/all/messages?downloadMedia=true",
        ):
            self.rejected("GET", invalid)
        self.rejected("POST", path, {})
        self.rejected("GET", path, {})
        info = dict(Chat=PN, IsFromMe=False, ID=ref, IsGroup=False)
        row = {"id": key, "from": PN, "fromMe": False, "hasMedia": True, "_data": {"Info": info}}
        self.remote.return_value = row
        self.assertEqual(self.call("GET", path), row)
        self.session.assert_called_once_with("demo")
        self.remote.assert_called_once_with("demo", path, None, method="GET", status_only=False)
        self.query.assert_not_called()
        for changed in (dict(id="false_" + LID + "_" + ref), dict(fromMe=True),
                        {"from": LID}, dict(hasMedia=False), dict(_data=None),
                        dict(_data=dict(Info=dict(info, ID="x"))),
                        dict(_data=dict(Info=dict(info, Chat=LID)))):
            self.remote.return_value = dict(row, **changed)
            with self.assertRaises(PermissionError):
                self.call("GET", path)

    def test_own_document_requires_metadata_before_download(self):
        identity = "true_" + PN + "_A"
        path = ROOT + "/chats/" + CHAT + "/messages/" + quote(identity, safe="") + "?downloadMedia=true"
        row = {"id": identity, "from": PN, "fromMe": True, "hasMedia": True,
               "_data": {"Info": dict(Chat=PN, ID="A", IsFromMe=True, IsGroup=False), "IsReal": True,
                         "Message": {"documentMessage": dict(fileSHA256="digest", fileLength=12)}}}
        for changed in (dict(fromMe=False), {"from": LID}, dict(id="wrong"),
                        dict(_data=dict(row["_data"], IsEphemeral=True)),
                        dict(_data=dict(row["_data"], Message={"imageMessage": {}}))):
            self.remote.reset_mock()
            self.remote.return_value = dict(row, **changed)
            with self.assertRaises(PermissionError):
                self.call("GET", path)
            self.remote.assert_called_once_with("demo", path.replace("=true", "=false"), method="GET")
        self.remote.side_effect = [row, dict(row, id="other")]
        with self.assertRaises(PermissionError):
            self.call("GET", path)
        other = dict(documentMessage=dict(fileSHA256="changed", fileLength=12))
        self.remote.side_effect = [row, dict(row, _data=dict(row["_data"], Message=other))]
        with self.assertRaises(PermissionError):
            self.call("GET", path)
        self.remote.side_effect = [row, row]
        self.assertEqual(self.call("GET", path), row)

    def test_disabled_and_wrong_session_or_method(self):
        self.route["features"] = None
        for method, path, body in (
            ("GET", TEAM + "/picture", None), ("GET", TEAM + "/participants/v2", None),
            ("GET", LABELS, None), ("GET", ROOT + "/presence/" + CHAT, None),
            ("POST", ROOT + "/presence", dict(chatId=PN, presence="paused")),
            ("POST", "/api/sendPoll", dict(BASE, id="R", poll=dict(
                name="Café?", options=["A", "B"], multipleAnswers=False))),
            ("POST", "/api/sendText", dict(BASE, id="R", text="@990000000002", mentions=[PN], chatId=GROUP)),
        ):
            self.rejected(method, path, body)
        self.route["features"] = FLAGS
        for path in ("/api/sessions/other", "/api/other/labels", "/api/demo/labels?session=other",
                     "/api/demo/groups/../labels", TEAM + "/participants/v2?offset=200",
                     "/api/contacts/profile-picture?contactId=" + CHAT + "&session=other",
                     ROOT + "/labels/chats/%2F" + CHAT, LABELS + "#fragment",
                     ROOT + "/presence/%2540", ROOT + "/chats/all/messages?limit=1"):
            self.rejected("GET", path)
        self.rejected("PUT", ROOT + "/presence", dict(chatId=PN, presence="typing"))
        self.rejected("POST", "/api/sendText", dict(BASE, session="other", id="R", text="ok"))
        self.rejected("POST", "/api/sendList", dict(BASE, session="other"))
        self.rejected("POST", ROOT + "/events", dict(BASE, event={}))
        self.rejected("POST", "/api/other/groups", dict(name="A", participants=[dict(id=PN)]))
        self.route["send"] = False
        self.rejected("POST", "/api/sendText", dict(BASE, id="R", text="ok"))
        self.rejected("POST", ROOT + "/presence", dict(chatId=PN, presence="typing"))
        self.rejected("DELETE", LABELS)
        self.assertEqual(self.ids, {"R"})
        self.query.assert_not_called()

    def test_media_shape_and_opt_in(self):
        body = dict(BASE, id="R", file=dict(filename="sample.mp4", mimetype="video/mp4", data="..."))
        policy.media(self.route, "/api/sendFile", dict(body, caption="Teste"))
        note = dict(body, caption="", asNote=True, convert=False)
        for path, payload in (("/api/sendVideo", note), ("/api/sendSticker", body)):
            with self.assertRaises(PermissionError):
                policy.media(self.route, path, payload)
            policy.media(dict(features=["media_extra"]), path, payload)
        for wrong in (dict(note, caption="Teste"), dict(note, convert=True),
                      dict(note, asNote=1), dict(note, url="external")):
            with self.assertRaises(PermissionError):
                policy.media(dict(features=["media_extra"]), "/api/sendVideo", wrong)

    def test_reserved_sends_with_validation_and_single_consumption(self):
        mention = dict(BASE, id="R", chatId=GROUP, text="Oi @990000000002", mentions=[PN])
        self.rejected("POST", "/api/sendText", dict(mention, chatId=PN))
        self.rejected("POST", "/api/sendText", dict(mention, text="Oi @9900000000021"))
        self.rejected("POST", "/api/sendText", dict(mention, mentions=[PN, PN]))
        self.rejected("POST", "/api/sendPoll", dict(BASE, id="R", poll=dict(
            name="A", options=["B", "B"], multipleAnswers=False)))
        self.rejected("POST", "/api/sendLocation", dict(BASE, id="R", title="A", latitude=91, longitude=4))
        self.rejected("POST", "/api/sendContactVcard", dict(BASE, id="R", contacts=[dict(
            fullName="A", phoneNumber="+990000000001", whatsappId="990000000002")]))
        for path, body in (
            ("/api/sendText", mention),
            ("/api/sendPoll", dict(BASE, id="R", poll=dict(name="A", options=["B", "C"], multipleAnswers=True))),
            ("/api/sendLocation", dict(BASE, id="R", title="A", latitude=-23.1, longitude=10)),
            ("/api/sendContactVcard", dict(BASE, id="R", contacts=[dict(
                fullName="A", phoneNumber="+990000000002", whatsappId="990000000002")])),
        ):
            self.ids.add("R")
            self.rejected("POST", path, dict(body, extra="invalid"))
            self.assertTrue(self.call("POST", path, body))
            self.rejected("POST", path, body)
        self.remote.assert_not_called()

    def test_presence_and_explicit_read(self):
        path = ROOT + "/presence"
        self.remote.return_value = dict(id=PN, presences=[
            dict(participant=PN, lastKnownPresence="typing", lastSeen=12345)
        ])
        self.assertNotIn("lastSeen", self.call("GET", path + "/" + CHAT)["presences"][0])
        self.rejected("GET", path)
        for value in ("online", "offline"):
            self.rejected("POST", path, dict(chatId=PN, presence=value))
        for value in ("typing", "recording", "paused"):
            self.assertTrue(self.call("POST", path, dict(chatId=GROUP, presence=value)))
        path = "/api/sendSeen"
        receipt = dict(BASE, type="read", messageIds=["false_" + PN + "_A_1"])
        for bad in ([], ["true_" + PN + "_A"], ["false_" + LID + "_A"], ["A", "B"]):
            self.rejected("POST", path, dict(receipt, messageIds=bad))
        self.rejected("POST", path, dict(receipt, type="played"))
        self.assertTrue(self.call("POST", path, receipt))
        group = dict(receipt, chatId=GROUP, participant=LID, messageIds=[f"false_{GROUP}_A_{LID}"])
        self.rejected("POST", path, dict(group, participant=PN))
        self.assertTrue(self.call("POST", path, group))

    def test_label_addition_never_removes_an_existing_label(self):
        self.remote.return_value = [dict(id="1", name="A", private=True)]
        self.assertEqual(self.call("GET", LABELS), [dict(id="1", name="A")])
        self.route["features"] = ["labels"]
        desired = dict(labels=[dict(id="1"), dict(id="2")])
        self.rejected("PUT", LABELS, desired)
        self.route["features"] = FLAGS
        self.rejected("PUT", LABELS, dict(labels=[]))
        self.rejected("PUT", LABELS, dict(labels=[dict(id="1"), dict(id="1")]))
        with self.assertRaises(PermissionError):
            self.call("PUT", LABELS, dict(labels=[dict(id="2")]))
        self.assertEqual(self.remote.call_args.args, ("demo", LABELS))
        self.assertTrue(self.call("PUT", LABELS, desired))
        self.remote.assert_called_with("demo", LABELS, desired, method="PUT", status_only=True)

    def test_group_tools_and_response_fields(self):
        self.remote.return_value = [dict(id=LID, pn=PN, role="admin", other=5)]
        self.assertNotIn("other", self.call("GET", TEAM + "/participants/v2")[0])
        self.remote.return_value = dict(JID=GROUP, Name="A", Topic="B", Participants=[PN])
        self.assertNotIn("Participants", self.call("GET", TEAM))
        self.assertEqual(self.call("POST", ROOT + "/groups", dict(name="A", participants=[dict(id=PN)])),
                         dict(JID=GROUP))
        self.assertTrue(self.call("PUT", TEAM + "/subject", dict(subject="Novo")))
        self.assertTrue(self.call("PUT", TEAM + "/description", dict(description="Teste")))
        self.remote.return_value = [dict(Error=0, private=True)]
        for suffix in ("participants/add", "participants/remove", "admin/promote", "admin/demote"):
            path = TEAM + "/" + suffix
            params = dict(participants=[dict(id=PN)])
            self.assertEqual(self.call("POST", path, params), [dict(Error=0)])
            self.rejected("POST", path, dict(participants=[dict(id=PN), dict(id=LID)]))
        self.rejected("POST", TEAM + "/create", dict(name="A", participants=[dict(id=PN)]))

    def test_isolated_photo_delivery(self):
        path = "/api/contacts/profile-picture?contactId=" + CHAT + "&session=demo"
        for bad in (None, "http://pps.whatsapp.net/img", "https://pps.whatsapp.net.e.invalid/",
                    "https://pps.whatsapp.net@e.invalid/", "https://pps.whatsapp.net:443/"):
            self.remote.return_value = dict(profilePictureURL=bad)
            self.assertEqual(self.call("GET", path), dict(cc_photo=False))
        self.fetch.assert_not_called()
        url = "https://pps.whatsapp.net/img"
        self.remote.return_value = dict(profilePictureURL=url, url=url)
        response = self.fetch.return_value.__enter__.return_value
        response.status_code, response.headers = 200, {}
        response.iter_content.return_value = [b"\xff\xd8\xff\xd9"]
        for endpoint in (path, TEAM + "/picture"):
            self.assertEqual(self.call("GET", endpoint), dict(cc_photo="/9j/2Q=="))
            self.fetch.assert_called_with(url, timeout=(3, 5), stream=True, allow_redirects=False,
                                          headers={"Accept-Encoding": "identity"})
        for chunks in ([b"not a photo"], [b"\xff\xd8\xff", b"x" * (1024*1024), b"\xff\xd9"]):
            response.iter_content.return_value = chunks
            self.assertEqual(self.call("GET", path), dict(cc_photo=False))
        response.status_code = 302
        response.iter_content.return_value = [b"\xff\xd8\xff\xd9"]
        self.assertEqual(self.call("GET", path), dict(cc_photo=False))
        self.fetch.side_effect = TimeoutError()
        self.assertEqual(self.call("GET", path), dict(cc_photo=False))

    def test_actions_and_interactive(self):
        self.remote.return_value = dict(id="operation", details="hidden")
        target = "true_" + PN + "_A_1"
        path = ROOT + "/chats/" + CHAT + "/messages/" + quote(target, safe="")
        self.assertEqual(self.call("PUT", path, dict(text="Novo", linkPreview=False)), dict(id="operation"))
        self.assertEqual(self.call("DELETE", path), dict(id="operation"))
        self.rejected("DELETE", path.replace("true_", "false_"))
        self.rejected("DELETE", path.replace("/messages/true_", "/messages/true_9"))
        self.rejected("PUT", path, dict(text="Novo", linkPreview=True))
        reaction = dict(session="demo", messageId=target, reaction="👍")
        self.assertEqual(self.call("PUT", "/api/reaction", reaction), dict(id="operation"))
        self.rejected("PUT", "/api/reaction", dict(reaction, reaction="text"))
        msg = dict(title="Lista", button="Escolher", description="Teste",
                   sections=[dict(title="Lista", rows=[dict(title="Opção", rowId="1")])])
        self.call("POST", "/api/sendList", dict(BASE, message=msg))
        self.rejected("POST", "/api/sendList", dict(BASE, message=msg, chatId=GROUP))
        self.call("POST", "/api/sendPollVote", dict(BASE, votes=["Sim"], pollMessageId="A"))
        event = dict(name="Evento", description="", startTime=int(time.time())+3600)
        self.call("POST", ROOT + "/events", dict(chatId=PN, event=event))
        self.rejected("POST", ROOT + "/events", dict(chatId=PN, event=dict(event, endTime=1)))
        url = "https://example.invalid"
        preview = dict(url=url, title="Site", description="",
                       image=dict(filename="preview.jpg", mimetype="image/jpeg", data="/9j/2Q=="))
        self.call("POST", policy.PREVIEW, dict(BASE, text=url, preview=preview))
        self.call("POST", policy.PREVIEW, dict(BASE, text="Veja a proposta " + url, preview=preview))
        for invalid in ("outro", url + "/outro", url + " " + url):
            self.rejected("POST", policy.PREVIEW, dict(BASE, text=invalid, preview=preview))
        self.rejected("POST", policy.PREVIEW, dict(BASE, text=url, preview=dict(preview, image=dict(url=url))))
        self.send.assert_not_called()
