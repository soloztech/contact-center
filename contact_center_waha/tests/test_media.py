# License AGPL-3.0-or-later
import base64
import hashlib
from unittest.mock import MagicMock, patch

from odoo.addons.contact_center.media import MAX_RECEIVE, MAX_SEND, prepare_file
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from ..transport import Client, MediaError
from .test_waha import WahaCase

PDF = b"%PDF-1.5\nexample\n%%EOF"


@tagged("post_install", "-at_install")
class TestMedia(TransactionCase):
    def setUp(self):
        super().setUp()
        self.client = Client("https://example.invalid", "fixture", "901@c.us", "test")

    def test_headers_and_limits(self):
        for raw in (b"", b"<html>", b"%PDF-1.7", b"OggS", b"abc", b"x" * (MAX_SEND + 1)):
            with self.assertRaises(ValidationError):
                prepare_file(raw, "a.pdf")
        with self.assertRaises(ValidationError):
            prepare_file(PDF, "a.jpg", expected="image/jpeg")
        with self.assertRaises(ValidationError):
            prepare_file(PDF, "a.ogg", voice=True)
        self.assertEqual(prepare_file(PDF, "../quote.html")["name"], "quote.pdf")

    def test_browser_voice_with_seek_table(self):
        raw = b"\x1aE\xdf\xa3webm\x1f\x43\xb6\x75\x86\x86A_OPUS\x63\xa2\x93OpusHead"
        self.assertEqual(prepare_file(raw, "audio", voice=True)["kind"], "voice")
        with self.assertRaises(ValidationError):
            prepare_file(raw + b"\x86\x85V_VP9", "video", voice=True)

    def test_download_bounds_before_and_during_stream(self):
        response = MagicMock(status_code=200, headers={"Content-Length": "9"})
        with patch("requests.get") as get:
            get.return_value.__enter__.return_value = response
            with self.assertRaises(MediaError):
                self.client.download("../file", "pdf", 8)
            get.assert_not_called()
            with self.assertRaisesRegex(MediaError, "too_large"):
                self.client.download("M", "pdf", 8)
            response.iter_content.assert_not_called()
            self.assertEqual(get.call_args[0][0], "https://example.invalid/api/files/fixture/M.pdf")
            self.assertFalse(get.call_args[1]["allow_redirects"])
            response.headers = {}
            response.iter_content.return_value = [b"first", b"next"]
            with self.assertRaisesRegex(MediaError, "too_large"):
                self.client.download("M", "pdf", 8)
            response.status_code = 302
            with self.assertRaisesRegex(MediaError, "failed"):
                self.client.download("M", "pdf", 8)


@tagged("post_install", "-at_install")
class TestMediaFlow(WahaCase):
    def document(self, ref="R"):
        event = self.event(ref)
        payload = event["payload"]
        payload.update(
            hasMedia=True,
            body="",
            media={"url": "https://ignored.invalid/api/files/fixture/" + ref + ".pdf"},
        )
        payload["_data"]["Message"] = {
            "documentMessage": {
                "mimetype": "application/pdf",
                "fileName": "proposal.pdf",
                "fileLength": len(PDF),
                "fileSHA256": base64.b64encode(hashlib.sha256(PDF).digest()).decode(),
            }
        }
        return event

    def test_signed_admission_once(self):
        event = self.document()
        msg = self.process(event)
        self.assertEqual(msg.cc_media_kind, "pdf")
        self.assertEqual(msg.cc_media_state, "pending")
        self.assertEqual(msg._cc_preview(), "Documento PDF")
        self.assertTrue(self.route._can_capture(msg, self.route.generation))
        self.assertFalse(self.route._can_capture(msg, "different-generation"))
        with patch.object(type(self.route), "_schedule_media") as schedule:
            self.assertEqual(self.process(event), msg)
            self.process(self.update("R"))
            self.process(event)
            self.assertTrue(msg.cc_revoked)
            schedule.assert_not_called()
        self.assertFalse(self.route._can_capture(msg, self.route.generation))
        self.assertFalse(msg._cc_media_info())

    def test_unavailable_does_not_lose_caption(self):
        for ref, status, url in (
            ("A", "unavailable", "/api/files/foreign/A.pdf"),
            ("B", "too_large", "/api/files/fixture/B.pdf"),
            ("C", "unavailable", "/api/files/fixture/C.pdf"),
            ("D", "unsupported", "/api/files/fixture/D.exe"),
        ):
            e = self.document(ref)
            p = e["payload"]
            p.update(body="caption", media={"url": url})
            attrs = p["_data"]["Message"]["documentMessage"]
            if ref == "B":
                attrs["fileLength"] = MAX_RECEIVE + 1
            if ref == "C":
                attrs.pop("fileSHA256")
            if ref == "D":
                attrs["mimetype"] = "application/octet-stream"
            msg = self.process(e)
            self.assertEqual(msg.cc_media_state, status)
            self.assertEqual(msg._cc_preview(), "caption")
            self.assertFalse(msg.attachment_ids)

    def test_temporary_and_early_revoke(self):
        for key, flag in (("viewOnce", True), ("contextInfo", {"expiration": 60})):
            e = self.document(key)
            e["payload"]["_data"]["Message"]["documentMessage"][key] = flag
            self.assertFalse(self.process(e))
        self.process(self.update("R"))
        with patch.object(type(self.route), "_schedule_media") as schedule:
            self.process(self.document())
            schedule.assert_not_called()

    def test_private_attachment_reuses_bytes_not_ownership(self):
        msg = self.process(self.document())
        original = (
            self.env["ir.attachment"]
            .sudo()
            .create(
                {
                    "name": "original.pdf",
                    "raw": PDF,
                    "res_model": "res.partner",
                    "res_id": self.agent.partner_id.id,
                }
            )
        )
        msg._cc_attach(prepare_file(PDF, "copy.pdf", expected="application/pdf"))
        private = msg._cc_file()
        self.assertNotEqual(private, original)
        self.assertEqual(private.checksum, original.checksum)
        self.assertEqual(private.store_fname, original.store_fname)
        self.assertFalse(private.public or private.access_token)
        with self.assertRaises(AccessError), self.cr.savepoint():
            private.with_user(self.agent).write({"res_model": "res.partner"})
        with self.assertRaises(AccessError), self.cr.savepoint():
            private.with_user(self.agent).unlink()
        with self.assertRaises(AccessError), self.cr.savepoint():
            private.write({"public": True})
        self.process(self.update("R"))
        self.assertFalse(private.exists())
        original.invalidate_recordset(["raw"])
        self.assertEqual(original.raw, PDF)

    def _forward_target(self, panel):
        dest = self.process(self.event("D", peer="990000000003@c.us", alt="321@lid")).cc_channel_id
        panel.perform(dest.id, "join")
        row = next(r for r in panel.get_panel()["conversations"] if r["id"] == dest.id)
        target = dict(
            id=dest.id,
            name=row["name"],
            group=False,
            box_id=self.box.id,
            box=self.box.name,
            destination=row["destination"],
        )
        return dest, target

    def test_forward_text_is_a_new_idempotent_delivery(self):
        panel, source, _ = self.prepare_send()
        self.route.allow_send = True
        dest, target = self._forward_target(panel)
        msg = source.cc_latest_id
        args = (source.id, msg.id, "Hello", False, target, "b" * 32)
        self.assertTrue(panel.get_messages(source.id)[0]["forwardable"])
        panel.forward_message(*args)
        copy = dest.cc_latest_id
        self.assertEqual(copy.author_id, self.agent.partner_id)
        self.assertEqual(copy.cc_state, "pending")
        self.assertFalse(copy.cc_quote_id)
        panel.forward_message(*args)
        self.assertEqual(dest.cc_latest_id, copy)
        self.assertEqual(source.cc_latest_id, msg)
        payload, _ = self._reserve(copy, "COPY")
        self.assertEqual(payload["text"], "Hello")
        self.assertEqual(payload["chatId"], "990000000003@c.us")
        self.assertNotIn("reply_to", payload)

    def test_forward_private_file_is_independent(self):
        panel, source, _ = self.prepare_send()
        self.route.allow_send = True
        dest, target = self._forward_target(panel)
        msg = self.process(self.document())
        msg._cc_attach(prepare_file(PDF, "a.pdf", expected="application/pdf"))
        file = msg._cc_file()
        with self.assertRaises(UserError):
            panel.forward_message(source.id, msg.id, "", file.id + 1, target, "b" * 32)
        panel.forward_message(source.id, msg.id, "", file.id, target, "b" * 32)
        copy = dest.cc_latest_id._cc_file()
        self.assertTrue(copy)
        self.assertNotEqual(file, copy)
        self.assertEqual(copy.res_id, dest.id)
        self.assertEqual(copy.checksum, file.checksum)
        self.assertFalse(copy.public or copy.access_token)
        self.process(self.update("R"))
        self.assertEqual(copy.raw, PDF)

    def test_forward_rechecks_both_participants(self):
        panel, source, _ = self.prepare_send()
        self.route.allow_send = True
        dest, target = self._forward_target(panel)
        args = (source.id, source.cc_latest_id.id, "Hello", False, target, "b" * 32)
        original = dest.cc_latest_id
        for ch in (source, dest):
            panel.perform(ch.id, "leave")
            with self.assertRaises(AccessError):
                panel.forward_message(*args)
            panel.perform(ch.id, "join")
        self.box.write({"user_ids": [(3, self.agent.id)]})
        with self.assertRaises(AccessError):
            panel.forward_message(*args)
        self.assertEqual(dest.cc_latest_id, original)

    def test_forward_rejects_note_changed_or_revoked_message(self):
        panel, source, _ = self.prepare_send()
        self.route.allow_send = True
        dest, target = self._forward_target(panel)
        msg = source.cc_latest_id
        panel.perform(source.id, "note", "Internal")
        note = source.cc_latest_id
        self.assertFalse(note._cc_controls()["forwardable"])
        with self.assertRaises(AccessError):
            panel.forward_message(source.id, note.id, "Internal", False, target, "f" * 32)
        for changes in (
            {"destination": "pn:990000009999"}, {"box_id": -1}, {"group": True},
            {"name": "Other"}, {"id": source.id},
        ):
            with self.assertRaises(UserError):
                panel.forward_message(source.id, msg.id, "Hello", False, dict(target, **changes), "c" * 32)
        self.process(self.update("native", "Changed"))
        with self.assertRaises(UserError):
            panel.forward_message(source.id, msg.id, "Hello", False, target, "c" * 32)
        self.process(self.update("native"))
        with self.assertRaises(AccessError):
            panel.forward_message(source.id, msg.id, "Changed", False, target, "c" * 32)
        self.assertEqual(dest.cc_latest_id.cc_direction, "in")

    def test_forward_rechecks_destination_and_its_box(self):
        panel, source, _ = self.prepare_send()
        self.route.allow_send = True
        dest, target = self._forward_target(panel)
        msg = source.cc_latest_id
        for changes in ({"id": False}, {"destination": False}):
            with self.assertRaises(ValidationError):
                panel.forward_message(source.id, msg.id, "Hello", False, dict(target, **changes), "d" * 32)
        self.route.allow_send = False
        with self.assertRaises(AccessError):
            panel.forward_message(source.id, msg.id, "Hello", False, target, "d" * 32)
        self.assertEqual(dest.cc_latest_id.cc_direction, "in")

    def test_forward_refuses_incomplete_media(self):
        panel, source, _ = self.prepare_send()
        self.route.allow_send = True
        dest, target = self._forward_target(panel)
        msg = self.process(self.document())
        for state in ("pending", "failed", "expired"):
            msg.cc_media_state = state
            with self.assertRaises(AccessError):
                panel.forward_message(source.id, msg.id, "", False, target, "e" * 32)
        self.assertEqual(dest.cc_latest_id.cc_direction, "in")

    def test_idempotent_file_send_and_echo(self):
        panel, ch, params = self.prepare_send()
        self.route.allow_send = True
        params.update(text="", upload={"name": "quote.pdf", "raw": PDF})
        panel.perform(ch.id, "send", params)
        msg = ch.cc_latest_id
        file = msg._cc_file()
        panel.perform(ch.id, "send", params)
        self.assertEqual(ch.cc_latest_id, msg)
        with self.assertRaises(ValidationError):
            panel.perform(
                ch.id, "send", dict(params, upload={"name": "quote.pdf", "raw": PDF + b"\n"})
            )
        body, _ = self._reserve(msg, "R")
        self.assertEqual(base64.b64decode(body["file"]["data"]), PDF)
        self.assertEqual(body["caption"], "")
        self.assertTrue(body["reply_to"])
        e = self.document()
        p = e["payload"]
        p["_data"]["Info"] = self.event("R", out=True)["payload"]["_data"]["Info"]
        p.update(fromMe=True)
        with patch.object(type(self.route), "_schedule_media") as schedule:
            self.assertEqual(self.process(e), msg)
            schedule.assert_not_called()
        self.assertEqual(msg._cc_file(), file)
