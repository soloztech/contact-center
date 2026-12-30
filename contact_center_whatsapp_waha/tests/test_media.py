# License AGPL-3.0-or-later
import base64
import hashlib
import os
from contextlib import nullcontext
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests
from PIL import Image
from psycopg2.errors import SerializationFailure
from werkzeug.wrappers import Request, Response

from odoo import fields
from odoo.addons.contact_center import controllers
from odoo.addons.contact_center.media import MAX_RECEIVE, MAX_SEND, prepare_file
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from odoo.addons.contact_center_whatsapp.waha import media
from odoo.addons.contact_center_whatsapp.waha.transport import Client, MediaError, TemporaryMediaError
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

    def test_history_lookup_only_retries_transient_transport_failures(self):
        descriptor = {"history": {"chat": "902@c.us"}}
        with patch.object(Client, "verify", return_value={}), patch("requests.request") as get:
            for error in (requests.Timeout(), requests.ConnectionError(),
                          requests.exceptions.ChunkedEncodingError()):
                get.side_effect = error
                with self.assertRaises(TemporaryMediaError):
                    self.client.history_extension("M", descriptor)
            get.side_effect = requests.exceptions.SSLError()
            with self.assertRaisesRegex(MediaError, "unavailable"):
                self.client.history_extension("M", descriptor)
            get.side_effect = None
            for status, headers in ((503, {"Retry-After": "30"}), (403, {}), (410, {})):
                get.return_value = SimpleNamespace(status_code=status, headers=headers)
                with self.assertRaisesRegex(MediaError, "unavailable"):
                    self.client.history_extension("M", descriptor)
            self.assertEqual(get.call_count, 7)
            self.assertTrue(all(c.args[0] == "GET" for c in get.call_args_list))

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
            response.status_code = 503
            with self.assertRaises(TemporaryMediaError):
                self.client.download("M", "pdf", 8)
            for status, error in ((302, "failed"), (410, "expired"), (413, "too_large"), (403, "failed")):
                response.status_code = status
                with self.assertRaisesRegex(MediaError, error) as caught:
                    self.client.download("M", "pdf", 8)
                self.assertNotIsInstance(caught.exception, TemporaryMediaError)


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

    def test_review_capture_age_failures_and_access(self):
        admin = self.review_admin()
        msg = self.process(self.document())
        other = self.process(self.document("other"))
        other.cc_media_state = "ready"
        # Event time can be historical. Use local admission and the actual stored state.
        with patch.object(fields.Datetime, "now", return_value=msg.create_date + timedelta(minutes=7)):
            row, = self.review_rows(admin, msg, other)
        self.assertEqual(row["id"], msg.id)
        self.assertEqual((row["cc_media_state"], row["cc_review_minutes"]), ("pending", 7))
        for state in ("failed", "expired", "unavailable", "too_large", "unsupported"):
            msg.cc_media_state = state
            row, = self.review_rows(admin, msg, other)
            self.assertEqual(row["cc_media_state"], state)
            self.assertTrue(row["cc_review_hint"])
        self.box.write({"user_ids": [(3, admin.id)]})
        self.assertFalse(self.review_rows(admin, msg))
        with self.assertRaises(AccessError):
            msg.with_user(admin).read(["cc_review_minutes"])
        self.box.write({"user_ids": [(4, admin.id)]})
        self.process(self.update("R"))
        self.assertFalse(self.review_rows(admin, msg))

    def _capture(self, msg, params, result, ticket_id=None):
        effect = result if callable(result) else [result]
        with patch.dict(os.environ, {
            self.route.api_ref: "fake", self.route.origin_ref: self.server.url,
        }), patch.object(Client, "verify"), patch.object(Client, "download", side_effect=effect) as get:
            media._capture_one(
                SimpleNamespace(cursor=lambda: nullcontext(self.env.cr)),
                self.route.id, self.route.generation, msg.id, msg.cc_external_id, params, ticket_id,
            )
            return get

    def _admit_media(self, event):
        with patch.object(type(self.route), "_defer", side_effect=[False, True]) as defer:
            msg = self.process(event)
        self.assertEqual(defer.call_args.args[:2], ("capture", msg.id))
        return msg, defer.call_args.args[-1]

    def test_signed_voice_audio_and_video(self):
        for ref, name, node, mime, kind in (
            ("PTT", "voice.ogg", "audioMessage", "audio/ogg; codecs=opus", "voice"),
            ("AUDIO", "voice.ogg", "audioMessage", "audio/ogg", "audio"),
            ("CLIP", "clip.mp4", "videoMessage", "video/mp4", "video"),
        ):
            raw = (Path(__file__).with_name("fixtures") / name).read_bytes()
            event = self.event(ref)
            data = event["payload"]
            data.update(body="", hasMedia=True, media={"url": "/api/files/fixture/" + ref + ".bin"})
            data["_data"]["Message"] = {node: dict(
                mimetype=mime, fileLength=len(raw), fileName=name,
                fileSHA256=base64.b64encode(hashlib.sha256(raw).digest()).decode(),
            )}
            if kind == "voice":
                data["_data"]["Message"][node]["PTT"] = True
            msg, params = self._admit_media(event)
            self._capture(msg, params, raw).assert_called_once_with(ref, "bin", MAX_RECEIVE)
            self.assertEqual((msg.cc_media_state, msg.cc_media_kind), ("ready", kind))
            file = msg._cc_file()
            self.assertEqual((file.raw, file.mimetype), (raw, mime.split(";")[0]))
            self.assertFalse(file.public or file.access_token)
            with self.assertRaises(AccessError):
                file.with_user(self.tech).check("read")

            # A valid header and length cannot compensate for an altered digest.
            data["_data"]["Info"]["ID"] = ref + "BAD"
            data["media"]["url"] = "/api/files/fixture/" + ref + "BAD.bin"
            bad, params = self._admit_media(event)
            changed = raw[:-1] + bytes([raw[-1] ^ 1])
            self._capture(bad, params, changed).assert_called_once()
            self.assertEqual(bad.cc_media_state, "failed")
            self.assertFalse(bad.attachment_ids or self.env["cc.waha.work"]._capture_retries(bad))

    def _interrupted(self, ref):
        msg, params = self._admit_media(self.document(ref))
        self._capture(msg, params, TemporaryMediaError("failed")).assert_called_once()
        self.assertEqual(msg.cc_media_state, "failed")
        ticket = self.env["cc.waha.work"]._capture_retries(msg)[msg.id]
        self.assertEqual(ticket.params, dict(params, ref=ref))
        self.assertNotIn("url", ticket.params)
        return msg, ticket

    def _retry(self, msg, admin):
        with patch.object(type(self.route), "_defer", return_value=True) as defer:
            msg.with_user(admin).action_cc_retry_capture()
        self.assertEqual(msg.cc_media_state, "pending")
        self.assertEqual(defer.call_args.args[:2], ("capture", msg.id))
        return defer.call_args.args[-1]

    def test_direct_capture_timeout_and_replacement(self):
        admin = self.review_admin()
        event = self.document("LOST")
        msg = self.process(event)
        work = self.env["cc.waha.work"].sudo()
        tickets = [("target_id", "=", msg.id), ("operation", "=", "capture_retry")]
        ticket = work.search(tickets).ensure_one()
        params = ticket.params
        self.assertNotIn("url", params)
        self.assertNotIn("body", params)
        self.assertEqual(self.process(event), msg)
        self.assertEqual(work.search(tickets), ticket)
        retry = msg.with_user(admin).action_cc_retry_capture
        with self.assertRaises(UserError):
            retry()
        with patch.object(fields.Datetime, "now", return_value=ticket.create_date + timedelta(minutes=6)):
            self.assertEqual(msg._cc_media_info()["state"], "unavailable")
            with self.assertRaises(AccessError):
                msg.with_user(self.agent).action_cc_retry_capture()
            self.box.write({"user_ids": [(3, admin.id)]})
            with self.assertRaises(AccessError):
                retry()
            self.box.write({"user_ids": [(4, admin.id)]})

            def late_response(*args):
                retry()  # The original GET has not returned yet.
                return PDF

            self._capture(msg, params, late_response, ticket.id).assert_called_once()
            self.assertFalse(ticket.exists() or msg.attachment_ids)
            self.assertEqual(msg.cc_media_state, "pending")
            self._capture(msg, params, PDF, ticket.id).assert_not_called()
            last = work.search(tickets).ensure_one()
            self.assertFalse(last.params)
            with self.assertRaises(UserError):
                retry()
            self._capture(msg, dict(params, retry_actor=admin.id), PDF, last.id).assert_called_once()
            self.assertFalse(last.exists())
            self.assertEqual(msg._cc_file().raw, PDF)
            self.assertEqual(self.process(event), msg)
            self.assertFalse(work.search(tickets))

    def test_direct_capture_declared_size_and_terminal_failure(self):
        work = self.env["cc.waha.work"].sudo()
        event = self.document("LIMIT")
        document = event["payload"]["_data"]["Message"]["documentMessage"]
        document["fileLength"] = MAX_RECEIVE + 1
        msg = self.process(event)
        self.assertEqual(msg.cc_media_state, "too_large")
        self.assertFalse(work.search_count([("target_id", "=", msg.id)]))
        for ref, result, state in (
            ("STREAM", MediaError("too_large"), "too_large"),
            ("GONE", MediaError("expired"), "expired"),
            ("BAD", PDF.replace(b"1.5", b"1.6"), "failed"),
        ):
            msg = self.process(self.document(ref))
            ticket = work.search([("target_id", "=", msg.id)]).ensure_one()
            self._capture(msg, ticket.params, result, ticket.id).assert_called_once()
            self.assertEqual(msg.cc_media_state, state)
            self.assertFalse(ticket.exists() or msg.attachment_ids)

    def test_direct_capture_revoked_or_expired(self):
        work = self.env["cc.waha.work"].sudo()
        for ref in ("REVOKE", "TTL"):
            msg = self.process(self.document(ref))
            ticket = work.search([("target_id", "=", msg.id)]).ensure_one()
            params = ticket.params
            if ref == "REVOKE":
                def revoke(*args):
                    self.process(self.update(ref))
                    return PDF
                self._capture(msg, params, revoke, ticket.id).assert_called_once()
                self.assertTrue(msg.cc_revoked)
            else:
                expired = ticket.create_date + timedelta(days=1, seconds=1)
                with patch.object(fields.Datetime, "now", return_value=expired):
                    self.assertFalse(work._capture_retries(msg))
                    self._capture(msg, params, PDF, ticket.id).assert_not_called()
                    work._expire_inputs()
                self.assertEqual(msg.cc_media_state, "expired")
            self.assertFalse(ticket.exists() or msg.attachment_ids)
            self._capture(msg, params, PDF, ticket.id).assert_not_called()

    def test_manual_capture_once_and_local_conflict(self):
        admin = self.review_admin()
        msg, ticket = self._interrupted("FIX")
        self.assertTrue(msg.with_user(admin).cc_retry_capture)
        with self.assertRaises(AccessError):
            msg.with_user(self.agent).action_cc_retry_capture()
        self.box.write({"user_ids": [(3, admin.id)]})
        with self.assertRaises(AccessError):
            msg.with_user(admin).action_cc_retry_capture()
        self.box.write({"user_ids": [(4, admin.id)]})
        params = self._retry(msg, admin)
        self.assertFalse(ticket.exists())
        with self.assertRaises(UserError):
            msg.with_user(admin).action_cc_retry_capture()
        original = type(msg)._cc_attach
        attempts = []

        def attach(record, content):
            original(record, content)
            attempts.append(record.id)
            if len(attempts) == 1:
                raise SerializationFailure()

        with patch.object(type(msg), "_cc_attach", attach):
            self._capture(msg, params, PDF).assert_called_once_with("FIX", "pdf", MAX_RECEIVE)
        self.assertEqual(attempts, [msg.id, msg.id])
        self.assertEqual(msg.cc_media_state, "ready")
        file = msg._cc_file()
        self.assertEqual(file.raw, PDF)
        self.assertFalse(file.public or file.access_token)
        self._capture(msg, params, PDF).assert_not_called()
        self.assertEqual(self.process(self.document("FIX")), msg)
        self.assertEqual(msg.attachment_ids, file)

    def test_manual_capture_refuses_stale_inputs(self):
        admin = self.review_admin()
        msg, ticket = self._interrupted("GONE")
        self.process(self.update("GONE"))
        self.assertFalse(ticket.exists())
        with self.assertRaises(UserError):
            msg.with_user(admin).action_cc_retry_capture()
        msg, ticket = self._interrupted("OLD")
        self.env.cr.execute(
            "UPDATE cc_waha_work SET create_date=%s WHERE id=%s",
            [fields.Datetime.now() - timedelta(days=2), ticket.id],
        )
        with self.assertRaises(UserError):
            msg.with_user(admin).action_cc_retry_capture()
        ticket._expire_inputs()
        self.assertFalse(ticket.exists())
        msg, ticket = self._interrupted("MOVED")
        self.route.enabled = False
        self.route.session = "replacement"
        self.route.enabled = True
        with self.assertRaises(UserError):
            msg.with_user(admin).action_cc_retry_capture()

    def test_manual_capture_rechecks_access_and_bytes(self):
        admin = self.review_admin()
        msg, _ = self._interrupted("AUTH")
        params = self._retry(msg, admin)
        self.box.write({"user_ids": [(3, admin.id)]})
        self._capture(msg, params, PDF).assert_not_called()
        self.assertFalse(msg.attachment_ids)
        self.box.write({"user_ids": [(4, admin.id)]})
        for ref, response, expected in (
            ("DIGEST", PDF.replace(b"1.5", b"1.6"), "failed"),
            ("SIZE", PDF[:-1], "failed"),
            ("GATEWAY", TemporaryMediaError("failed"), "failed"),
            ("EXPIRED", MediaError("expired"), "expired"),
        ):
            msg, _ = self._interrupted(ref)
            self._capture(msg, self._retry(msg, admin), response).assert_called_once()
            self.assertEqual(msg.cc_media_state, expected)
            self.assertFalse(msg.attachment_ids or msg.cc_retry_capture)
            with self.assertRaises(UserError):
                msg.with_user(admin).action_cc_retry_capture()

    def test_retention_expires_media_without_late_download_or_false_alarm(self):
        admin = self.review_admin()
        event = self.document()
        event["payload"]["body"] = "Caption"
        with patch.object(type(self.route), "_defer", side_effect=[False, True]) as defer:
            msg = self.process(event)
        params = defer.call_args.args[-1]
        self._capture(msg, params, PDF).assert_called_once()
        self.assertEqual(msg.cc_media_state, "ready")
        work = self.env["cc.waha.work"].sudo().create(dict(
            connection_id=self.route.id, generation=self.route.generation, operation="capture",
            target_id=msg.id, actor_id=self.env.uid, params=params,
        ))
        self.box.write({"retention_enabled": True, "retention_direct_media_days": 1})
        self.box._run_retention_batch()
        self.assertTrue(msg._cc_file())
        work.unlink()
        self.box._run_retention_batch()
        self.assertTrue(msg.cc_media_expired)
        self.assertEqual(self.process(event), msg)
        self.route._schedule_media(msg, params)
        self._capture(msg, params, PDF).assert_not_called()
        self.assertEqual(msg.cc_media_state, "expired")
        self.assertEqual(msg._cc_text(), "Caption")
        self.assertFalse(msg.attachment_ids or msg.cc_revoked)
        self.assertFalse(self.review_rows(admin, msg))
        with self.assertRaises(UserError):
            msg.with_user(admin).action_cc_retry_capture()

    def test_received_jfxx_and_private_fallback(self):
        image = BytesIO()
        Image.new("RGB", (32, 24), "green").save(image, format="JPEG")
        jpeg = image.getvalue()
        footer = b"\xff\xe0\x00\x12JFXX\0" + bytes(11)
        with self.assertRaises(ValidationError):
            prepare_file(jpeg + footer[:-1], "out.jpg")
        panel, source, _ = self.prepare_send()
        self.route.allow_send = True
        dest, target = self._forward_target(panel)
        for ref, mime, raw, expected in (
            ("J1", "image/jpeg", jpeg + footer, "image"),
            ("J2", "image/jpeg", jpeg + footer[:-1], "file"),
            ("J3", "image/jpeg", jpeg + b"unknown", "file"),
            ("J4", "image/heic", b"\x00\x00\x00\x18ftypheic", "file"),
            ("J5", "image/gif", b"unrecognized", "file"),
            ("J6", "image/jpeg", jpeg[:-2], "file"),
        ):
            e = self.document(ref)
            payload = e["payload"]
            payload["media"]["url"] = "/api/files/fixture/" + ref + ".bin"
            payload["_data"]["Message"] = {"imageMessage": dict(
                mimetype=mime, fileLength=len(raw), fileName="image.jpg",
                fileSHA256=base64.b64encode(hashlib.sha256(raw).digest()).decode(),
            )}
            msg, params = self._admit_media(e)
            self._capture(msg, params, raw)
            msg.invalidate_recordset()
            f = msg._cc_file()
            self.assertEqual((msg.cc_media_state, msg.cc_media_kind, f.raw), ("ready", expected, raw))
            self.assertFalse(f.public or f.access_token)
            if expected == "file":
                self.assertTrue(f.name.endswith(".bin"))
                self.assertEqual(f.mimetype, "application/octet-stream")
                self.assertFalse(msg._forwardable_media())
            else:
                panel.forward_message(source.id, msg.id, "", f.id, target, "a" * 32)
                self.assertEqual(dest.cc_latest_id._cc_file().raw, raw)
            with self.assertRaises(AccessError):
                f.with_user(self.tech).check("read")
            self.assertEqual(self.process(e), msg)
            self.assertEqual(len(msg.attachment_ids), 1)
            self.process(self.update(ref))
            self.assertFalse(msg._cc_file())

    def test_private_document_download_only(self):
        for ref, name, mime, raw, expected in (
            ("X1", "../nota.xml", "text/xml", b'<?xml version="1.0"?><nfe/>', "nota.xml"),
            ("X2", "sample.dat", "application/x-test", b"opaque", "sample_dat.bin"),
        ):
            e = self.document(ref)
            e["payload"]["media"]["url"] = "/api/files/fixture/" + ref + ".bin"
            e["payload"]["_data"]["Message"]["documentMessage"].update(
                fileName=name, mimetype=mime, fileLength=len(raw),
                fileSHA256=base64.b64encode(hashlib.sha256(raw).digest()).decode(),
            )
            msg, params = self._admit_media(e)
            self.assertTrue(params["download_only"])
            self._capture(msg, params, raw)
            msg.invalidate_recordset()
            self.assertEqual(msg.cc_media_state, "ready")
            f = msg._cc_file()
            self.assertEqual((f.name, f.mimetype, f.raw), (expected, "application/octet-stream", raw))
            self.assertFalse(f.public or f.access_token or msg._forwardable_media())
            self.assertEqual(self.process(e), msg)
            self.assertEqual(len(msg.attachment_ids), 1)
            with self.assertRaises(ValidationError):
                prepare_file(raw, name)

    def test_download_rejects_unsafe_file_and_changed_bytes(self):
        for i, (name, raw) in enumerate((
            ("hidden.xml", b"<!--" + b"x"*4096 + b"--><svg/>"),
            ("x.xml", b"<svg/>"), ("x.xml", b"MZbinary"), ("payload.exe", b"binary"),
            ("x.xml", b"<html/>"), ("x.pdf", b"<notpdf/>"), ("x.xml", b"<changed/>"),
        )):
            ref = "X" + str(i)
            e = self.document(ref)
            e["payload"]["media"]["url"] = "/api/files/fixture/" + ref + ".bin"
            e["payload"]["_data"]["Message"]["documentMessage"].update(
                fileName=name, mimetype="text/xml", fileLength=len(raw),
                fileSHA256=base64.b64encode(hashlib.sha256(b"other" if raw == b"<changed/>" else raw).digest()).decode(),
            )
            msg, params = self._admit_media(e)
            self._capture(msg, params, raw)
            self.assertIn(msg.cc_media_state, ("unsupported", "failed"))
            self.assertFalse(msg.attachment_ids)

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
            source_revision=self.route.generation,
            route_revision=self.route.generation,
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
        row = next(r for r in panel.get_messages(source.id) if r["id"] == note.id)
        self.assertFalse(row["forwardable"])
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
        for field in ("source_revision", "route_revision"):
            stale = dict(target, **{field: "stale"})
            with self.assertRaises(UserError):
                panel.forward_message(source.id, msg.id, "Hello", False, stale, "d" * 32)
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

    def test_upload_requires_current_route_revision(self):
        self.route.allow_send = True
        panel, ch, params = self.prepare_send()
        req = SimpleNamespace(
            env=panel.env, make_json_response=lambda data, status=200: Response(status=status),
        )
        with patch.object(controllers, "request", req), patch.object(type(ch.cc_latest_id), "_after_commit") as send:
            for revision, status in ((None, 400), ("stale", 400), (self.route.generation, 200)):
                form = dict(channel_id=str(ch.id), key=params["key"], destination="pn:990000000002",
                            provider="waha", file=(BytesIO(PDF), "quote.pdf"))
                if revision:
                    form["route_revision"] = revision
                with Request.from_values(method="POST", data=form) as req.httprequest:
                    self.assertEqual(controllers.Media().upload().status_code, status)
                if status == 400:
                    send.assert_not_called()
            send.assert_called_once()
            self.assertEqual(ch.cc_latest_id._cc_file().raw, PDF)

    def test_png_caption_limit_and_quoted_delivery(self):
        self.route.allow_send = True
        panel, ch, params = self.prepare_send()
        data = BytesIO()
        Image.new("RGBA", (2, 2), (10, 20, 30, 128)).save(data, "PNG")
        caption = params["text"].ljust(1024, "á")
        params.update(text=caption, upload={"name": "image.png", "raw": data.getvalue()})
        with patch.object(type(ch.cc_latest_id), "_after_commit") as schedule:
            with self.assertRaises(ValidationError):
                panel.perform(ch.id, "send", dict(params, text=caption + "!"))
            schedule.assert_not_called()
            panel.perform(ch.id, "send", params)
            msg = ch.cc_latest_id
            panel.perform(ch.id, "send", params)
            schedule.assert_called_once()
            self.assertEqual(ch.cc_latest_id, msg)
        self.assertEqual(msg._cc_file().res_id, ch.id)
        packet, peers = self._reserve(msg)
        self.assertEqual(packet["caption"], caption)
        self.assertEqual(packet["reply_to"], "false_990000000002@c.us_native")
        self.assertEqual(packet["file"]["mimetype"], "image/png")
        self.assertEqual(base64.b64decode(packet["file"]["data"]), data.getvalue())
        client = Client(self.server.url, "fixture", self.owner, "test")
        with patch.object(Client, "request", return_value={"id": "true_990000000002@c.us_R"}) as post:
            client.deliver(packet, peers, False)
            post.assert_called_once_with("/api/sendImage", packet)

    def test_idempotent_file_send_and_echo(self):
        self.route.allow_send = True
        panel, ch, params = self.prepare_send()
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

    def test_new_media_types_and_caption_policy(self):
        self.route.allow_send = True
        panel, ch, params = self.prepare_send()
        client = Client(self.server.url, "fixture", self.owner, "test")
        def image(fmt):
            data = BytesIO()
            Image.new("RGB", (32, 32), (1, 2, 3)).save(data, fmt)
            return data.getvalue()

        video = b"\0\0\0\x18ftypisom\0\0\0\x01mp41isom\0\0\0\x10moovabcdvide"
        cases = [
            ("filme.mp4", video, "video", "sendVideo"),
            ("nota.mp4", video, "ptv", "sendVideo"),
            ("reacao.gif", image("GIF"), "gif", "sendVideo"),
            ("sorriso.webp", base64.b64decode("UklGRjIAAABXRUJQVlA4ICYAAADQAgCdASogACAAPm00lkekIyIhKAgAgA2JaQAAPaOgAP77eMAAAA=="), "sticker", "sendSticker"),
            ("tabela.csv", b"produto,total\nabc,1\n", "file", "sendFile"),
        ]
        for i, (name, raw, kind, method) in enumerate(cases):
            upload = dict(name=name, raw=raw, note=kind == "ptv")
            params.update(text="Legenda", key=str(i) * 32, upload=upload)
            if kind in ("ptv", "sticker"):
                with self.assertRaises(ValidationError):
                    panel.perform(ch.id, "send", params)
                params["text"] = ""
            panel.perform(ch.id, "send", params)
            msg = ch.cc_latest_id
            self.assertEqual(msg.cc_media_kind, kind)
            self.assertEqual(msg._cc_file().raw, raw)
            ref = "M" + str(i)
            packet, peers = self._reserve(msg, ref)
            if method == "sendVideo":
                self.assertEqual(packet["asNote"], kind == "ptv")
                self.assertEqual(packet["convert"], kind == "gif")
            with patch.object(Client, "request", return_value={"id": "true_990000000002@c.us_" + ref}) as post:
                client.deliver(packet, peers, False)
            post.assert_called_once_with("/api/" + method, packet)

    def test_document_signatures_and_names(self):
        from zipfile import ZipFile

        for ext in ("zip", "doc", "7z", "docx", "odt", "rar", "txt"):
            with self.assertRaises(ValidationError):
                prepare_file(b"MZ\x00fake", "a." + ext)
        data = BytesIO()
        with ZipFile(data, "w") as z:
            z.writestr("[Content_Types].xml", "<Types/>")
            z.writestr("word/document.xml", "<document/>")
        file = prepare_file(data.getvalue(), "../minuta.docx")
        self.assertEqual(file["name"], "minuta.docx")
        self.assertEqual(file["kind"], "file")
        with self.assertRaises(ValidationError):
            prepare_file(data.getvalue(), "minuta.xlsx")
        with self.assertRaises(ValidationError):
            prepare_file(PDF, "video.mp4", note=True)

    def test_inbound_gif_ptv_and_sticker(self):
        for i, (node, mime, kind) in enumerate([
            ("videoMessage", "video/mp4", "gif"), ("ptvMessage", "video/mp4", "ptv"),
            ("stickerMessage", "image/webp", "sticker"), ("documentMessage", "text/plain", "file"),
        ]):
            event = self.document("I" + str(i))
            payload = event["payload"]
            data = payload["_data"]["Message"]
            media = data.pop("documentMessage")
            media.update(mimetype=mime, gifPlayback=kind == "gif", fileLength=MAX_RECEIVE)
            data[node] = media
            with patch.object(type(self.route), "_schedule_media") as schedule:
                self.process(event)
                self.assertEqual(schedule.call_args[0][-1]["kind"], kind)
                self.assertNotIn("error", schedule.call_args[0][-1])
