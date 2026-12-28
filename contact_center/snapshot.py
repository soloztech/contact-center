# License AGPL-3.0-or-later
"""Keep a private PDF version and recheck access before the external effect."""
import hashlib
from collections import defaultdict

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, MissingError, UserError


class Snapshot(models.Model):
    _name = "cc.document.snapshot"
    _description = "Private commercial document version"
    _rec_name = "stamp"

    model = fields.Char(required=True)
    record_id = fields.Integer(required=True)
    partner = fields.Integer(required=True)
    source_file_id = fields.Integer()
    stamp = fields.Char(required=True)
    checksum = fields.Char(required=True)


class Attachment(models.Model):
    _inherit = "ir.attachment"

    @api.constrains("public", "access_token", "res_model")
    def _cc_no_snapshot_link(self):
        if any(f.res_model == "cc.document.snapshot" and (f.public or f.access_token)
               for f in self.sudo()):
            raise AccessError(_("Commercial document snapshots must remain private."))


class Message(models.Model):
    _inherit = "mail.message"

    cc_snapshot_id = fields.Many2one(
        "cc.document.snapshot", groups="base.group_system", copy=False, ondelete="restrict",
    )

    def _cc_attach(self, content):
        # A provider echo can arrive on another route or under a new device alias.
        # Never recreate a private commercial PDF as a conversation attachment.
        if (self.env.su and self.cc_direction == "out" and self.cc_external_id and not self.cc_sender_id
                and content["kind"] in ("pdf", "file") and self.env["ir.attachment"].search([
                    ("checksum", "=", hashlib.sha1(content["raw"]).hexdigest()),
                    ("res_model", "=", "cc.document.snapshot"),
                ], limit=1)):
            self.cc_media_state = "unavailable"
            return
        return super()._cc_attach(content)

    def _cc_file(self):
        self.ensure_one()
        if not self.sudo().cc_snapshot_id:
            return super()._cc_file()
        return self._cc_snapshot_files()[self.id]

    def _cc_snapshot_files(self):
        """Return a file or an empty recordset for each snapshot, never a public URL."""
        messages = self.sudo().filtered(lambda m: m.cc_snapshot_id)
        if not messages:
            return {}
        files = dict.fromkeys(messages.ids, self.env["ir.attachment"])
        messages = messages.filtered(
            lambda m: not m.cc_revoked and m.cc_media_kind == "pdf" and m.cc_channel_id
        )
        if messages and not self.env.su:
            try:
                messages = self._cc_visible_snapshots(messages.ids)
            except (AccessError, MissingError):
                return files
        for msg in messages:
            snap = msg.cc_snapshot_id
            file = msg.attachment_ids
            if (len(file) == 1 and file.res_model == snap._name and file.res_id == snap.id
                    and file.type == "binary" and not file.public and not file.access_token
                    and file.checksum == snap.checksum):
                files[msg.id] = file
        return files

    def _cc_visible_snapshots(self, ids):
        # Recheck visibility as the caller even for a direct download. Only the
        # private snapshot metadata and the final file need elevated access.
        messages = self.search([("id", "in", ids)]).sudo()
        if len(messages.cc_channel_id) != 1:
            return messages.browse()
        panel = self.env["cc.inbox"].with_context({}, allowed_company_ids=[self.env.company.id])
        ch = panel._contact_channel(messages.cc_channel_id.id)
        partner = panel._linked_contacts(ch).get(ch.id)
        if not partner:
            return messages.browse()
        # The document, snapshot and conversation must share the exact contact.
        snapshots = messages.cc_snapshot_id.filtered(lambda s: s.partner == partner.id)
        by_model = defaultdict(set)
        for snap in snapshots:
            by_model[snap.model].add(snap.record_id)
        visible = set()
        for model, record_ids in by_model.items():
            try:
                docs = panel._visible_documents(model, list(record_ids))
                if docs:
                    panel._pdf_report(docs[:1])
                    visible.update((model, d.id) for d in docs if d.partner_id == partner)
            except (AccessError, MissingError):
                continue
        snapshots = snapshots.filtered(lambda s: (s.model, s.record_id) in visible)
        sources = self._cc_readable_sources({s.source_file_id for s in snapshots if s.source_file_id})
        allowed = set()
        for snap in snapshots:
            if snap.source_file_id:
                source = sources.get(snap.source_file_id)
                if (not source or source.res_model != snap.model or source.res_id != snap.record_id
                        or source.public or source.access_token or source.checksum != snap.checksum):
                    continue
            allowed.add(snap.id)
        return messages.filtered(lambda m: m.cc_snapshot_id.id in allowed)

    def _cc_readable_sources(self, ids):
        if not ids:
            return {}
        sources = self.env["ir.attachment"].browse(list(ids)).exists()
        try:
            sources.check("read")
        except (AccessError, MissingError):
            # A single inaccessible original must not hide the other documents.
            sources = sources._filter_attachment_access(sources.ids)
        return {source.id: source for source in sources}

    def _cc_document_valid(self, actor):
        """Check the original sender's authority and the exact version before delivery."""
        self.ensure_one()
        snap = self.sudo().cc_snapshot_id
        if not snap:
            return True
        ch = self.sudo().cc_channel_id
        if not actor or not ch or not self.sudo()._cc_file():
            return False
        panel = self.env["cc.inbox"].with_user(actor).sudo(False).with_context(
            {}, allowed_company_ids=[ch.cc_box_id.company_id.id]
        )
        try:
            _, _, data = panel._pdf_details(
                snap.model, snap.record_id, ch.id, snap.partner, reserve=True, bank=bool(snap.source_file_id)
            )
            return data["stamp"] == snap.stamp
        except (UserError, MissingError):
            return False
