# License AGPL-3.0-or-later
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from werkzeug.wrappers import Response

from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from .. import controllers
from ..gallery import PAGE

PDF = dict(
    name="report.pdf", raw=b"%PDF-1.5\nfixture\n%%EOF", mimetype="application/pdf", kind="pdf"
)


@tagged("post_install", "-at_install")
class TestGallery(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.reader = new_test_user(cls.env, login="gallery", groups="contact_center.group_agent")
        cls.box = (
            cls.env["cc.inbox"].sudo().create(dict(name="Files", user_ids=[(4, cls.reader.id)]))
        )
        cls.first = cls.box._receive("guest", "Guest", "Start", "start")
        cls.ch = cls.first.cc_channel_id
        cls.panel = cls.box.with_user(cls.reader)
        cls.day = datetime(2026, 9, 10, 12)

    def add(self, label, when=None, content=PDF):
        msg = self.ch._cc_add(label, "in", native_id=label, occurred_at=when or self.day)
        if content:
            msg._cc_attach(content)
        return msg

    def test_original_files_recheck_both_owners_without_claiming_them(self):
        source = self.box.sudo().create(dict(name="Source", user_ids=[(4, self.reader.id)]))
        restricted = self.box.sudo().create(dict(name="Restricted"))
        File = self.env["ir.attachment"].sudo()

        def attach(owner, name, **kw):
            return File.create(dict(name=name, res_model=owner._name, res_id=owner.id, raw=PDF["raw"], **kw))

        visible = attach(source, "original.pdf")
        same = attach(self.first, "message.pdf")
        local = attach(self.ch, "channel.pdf")
        hidden = attach(restricted, "hidden.pdf")
        cross = attach(self.add("Other", content=None), "other.pdf")
        unlinked = attach(source, "unlinked.pdf")
        files = visible | same | local | hidden | cross
        self.first.write(dict(attachment_ids=[(6, 0, files.ids)]))

        def row():
            return next(m for m in self.panel.get_messages(self.ch.id) if m["id"] == self.first.id)

        self.assertNotIn("original_files", row())
        self.first.cc_media_state = "linked"
        self.assertFalse(row()["media"])
        self.assertCountEqual(row()["original_files"], [
            {"id": f.id, "name": f.name} for f in (visible | same | local)
        ])
        self.assertFalse(self.first._cc_file())
        self.assertFalse(self.panel.get_files(self.ch.id)["items"])
        req = SimpleNamespace(env=self.panel.env, not_found=lambda: Response(status=404))
        with patch.object(controllers, "request", req), patch.object(
            type(self.env["ir.binary"]), "_get_stream_from"
        ) as get_stream:
            stream = get_stream.return_value
            stream.type = "data"
            stream.get_response.return_value = Response(status=200)
            download = controllers.Media().content
            response = download(self.first.id, visible.id)
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response.headers["Cache-Control"])
            stream.get_response.assert_called_once_with(as_attachment=True, max_age=0)
            for file in (hidden, cross, unlinked):
                self.assertEqual(download(self.first.id, file.id).status_code, 404)
            source.user_ids = False
            self.assertNotIn(visible.id, [f["id"] for f in row()["original_files"]])
            self.assertEqual(download(self.first.id, visible.id).status_code, 404)
            self.box.user_ids = False
            self.assertEqual(download(self.first.id, local.id).status_code, 404)
            get_stream.assert_called_once()
        self.assertEqual((visible.res_model, visible.res_id), (source._name, source.id))
        self.assertFalse(visible.access_token or visible.public)

    def test_original_files_exclude_unsafe_sources_and_expired_history(self):
        owner = self.reader.partner_id
        values = dict(name="owner.pdf", raw=PDF["raw"], res_model=owner._name, res_id=owner.id)
        files = self.env["ir.attachment"].sudo().create([
            dict(values, public=True), dict(values, access_token="private-bearer"),
            dict(values, res_id=2147483647), dict(values, res_field="deleted_field"),
        ])
        self.first.write(dict(cc_media_state="linked", attachment_ids=[(6, 0, files.ids)]))
        self.assertNotIn("original_files", self.panel.get_messages(self.ch.id)[0])
        valid = self.env["ir.attachment"].sudo().create(values)
        self.first.write({"attachment_ids": [(4, valid.id)]})
        self.assertEqual(self.panel.get_messages(self.ch.id)[0]["original_files"],
                         [{"id": valid.id, "name": valid.name}])
        for flag in ("cc_expired", "cc_media_expired", "cc_revoked"):
            self.first.write({flag: True})
            self.assertNotIn("original_files", self.panel.get_messages(self.ch.id)[0])
            self.first.write({flag: False})

    def test_context_seeks_before_recent_page_and_preserves_read_state(self):
        ordered = [self.add(str(i), content=None) for i in range(12)]
        target = self.add("Target")
        ordered.append(target)
        ordered += [self.add("T%d" % i, content=None) for i in range(60)]
        self.ch.cc_latest_id = ordered[-1]
        before = self.panel.get_panel()
        self.assertNotIn(target.id, [r["id"] for r in self.panel.get_messages(self.ch.id)])
        result = self.panel.get_files(self.ch.id)
        self.assertEqual([m["id"] for m in result["items"]], [target.id])
        self.assertEqual(result["items"][0]["media"]["id"], target._cc_file().id)
        context = self.panel.message_context(self.ch.id, target.id)
        self.assertEqual([r["id"] for r in context], [m.id for m in ordered[2:23]])
        self.assertEqual(self.panel.get_panel(), before)
        self.assertFalse(self.ch._cc_active(self.reader))

    def test_paging_stable_when_new_arrives_and_cursor_revoked(self):
        items = [self.add("file%d" % i) for i in range(PAGE + 3)]
        oldest = self.add("late", self.day - timedelta(days=1))
        page = self.panel.get_files(self.ch.id, "document")
        self.assertTrue(page["more"])
        self.assertEqual(page["next"], items[3].id)
        self.assertEqual([m["id"] for m in page["items"]], [m.id for m in reversed(items[3:])])
        self.add("new")
        items[3]._cc_revoke_file()
        items[3].cc_revoked = True
        rest = self.panel.get_files(self.ch.id, before=page["next"])
        self.assertEqual(
            [m["id"] for m in rest["items"]], [m.id for m in items[2::-1]] + [oldest.id]
        )
        self.assertFalse(rest["more"] or rest["next"])
        with self.assertRaises(AccessError):
            self.panel.message_context(self.ch.id, items[3].id)

    def test_period_local_day_and_category(self):
        panel = self.panel.with_context(tz="America/Sao_Paulo")
        start = datetime(2026, 1, 2, 3)
        a, b, c, d = [self.add(str(i), start + timedelta(seconds=i)) for i in (-1, 0, 86399, 86400)]
        page = panel.get_files(self.ch.id, "document", "2026-01-02", "2026-01-02")
        self.assertEqual([r["id"] for r in page["items"]], [c.id, b.id])
        self.assertFalse(panel.get_files(self.ch.id, "video")["items"])
        a.cc_media_kind = "voice"
        d.cc_media_kind = "audio"
        self.assertEqual(
            [m["media"]["kind"] for m in panel.get_files(self.ch.id, "audio")["items"]],
            ["audio", "voice"],
        )

    def test_reject_invalid_filters_and_foreign_anchors(self):
        other = self.box._receive("other", "Other", "Another", "another")
        other._cc_attach(PDF)
        for params in (
            {"kind": "all"},
            {"kind": []},
            {"start": "not a date"},
            {"start": "2026-01-03", "end": "2026-01-02"},
        ):
            with self.assertRaises(ValidationError):
                self.panel.get_files(self.ch.id, **params)
        for mid in (other.id, True, "1", -1):
            with self.assertRaises(AccessError):
                self.panel.get_files(self.ch.id, before=mid)
            with self.assertRaises(AccessError):
                self.panel.message_context(self.ch.id, mid)

    def test_private_identical_bytes_no_cross_box_and_no_commercial_files(self):
        own = self.add("own")
        other = (
            self.box.sudo().create({"name": "Private"})._receive("guest", "Guest", "private", "own")
        )
        other._cc_attach(PDF)
        self.assertEqual(own._cc_file().store_fname, other._cc_file().store_fname)
        self.assertNotEqual(own._cc_file(), other._cc_file())
        self.env["ir.attachment"].sudo().create(
            dict(
                name="external.pdf",
                res_model="res.partner",
                res_id=self.reader.partner_id.id,
                raw=PDF["raw"],
            )
        )
        self.assertEqual(
            [r["media"]["id"] for r in self.panel.get_files(self.ch.id)["items"]],
            [own._cc_file().id],
        )
        with self.assertRaises(AccessError):
            self.panel.get_files(other.cc_channel_id.id)
        with self.assertRaises(AccessError):
            self.panel.message_context(self.ch.id, other.id)

    def test_company_switch_access_removal_and_archival(self):
        msg = self.add("report")
        company = self.env["res.company"].sudo().create({"name": "Elsewhere"})
        self.reader.sudo().write({"company_ids": [(4, company.id)]})

        def denied(panel):
            with self.assertRaises(AccessError):
                panel.get_files(self.ch.id)
            with self.assertRaises(AccessError):
                panel.message_context(self.ch.id, msg.id)

        denied(self.panel.with_context(allowed_company_ids=[company.id, self.env.company.id]))
        self.box.active = False
        denied(self.panel.with_context(active_test=False))
        self.box.active = True
        self.box.write({"user_ids": [(3, self.reader.id)]})
        denied(self.panel)

    def test_unavailable_or_mismatched_file_never_listed(self):
        missing = self.add("missing", content=None)
        missing.write({"cc_media_state": "ready", "cc_media_kind": "image"})
        pending = self.add("pending", content=None)
        pending.write({"cc_media_state": "pending", "cc_media_kind": "pdf"})
        self.assertEqual(self.panel.get_files(self.ch.id)["items"], [])
        for msg in (missing, pending, self.first):
            with self.assertRaises(AccessError):
                self.panel.message_context(self.ch.id, msg.id)

    def test_message_plaintext_matches_native(self):
        from odoo.tools import html2plaintext

        for idx, body in enumerate(
            ("Ação 🎉", "  dois  espaços", "1 & 2 < 3", "a\nb", "a\u2028b", "a\tb", "")
        ):
            msg = self.ch._cc_add(body, "in", native_id="T" + str(idx))
            self.assertEqual(msg._cc_text(), html2plaintext(msg.body or ""))
