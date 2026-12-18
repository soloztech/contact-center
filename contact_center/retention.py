# License AGPL-3.0-or-later
"""Read-only estimates. No message bodies, binary values or stored list of IDs."""

from dateutil.relativedelta import relativedelta
from odoo import _, api, fields, models
from odoo.exceptions import AccessError
from odoo.tools import human_size

from .inbox import CHANNEL


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _check_retention_access(self):
        self.ensure_one()
        if (
            not self.env.user.has_group("contact_center.group_manager")
            or self not in self.with_context(active_test=True)._authorized()
        ):
            raise AccessError(
                _("A prévia exige acesso de configuração e participação na equipe da caixa ativa.")
            )

    def action_retention_preview(self):
        self._check_retention_access()
        return {
            "name": _("Simular retenção"),
            "type": "ir.actions.act_window",
            "res_model": "cc.retention.preview",
            "views": [(False, "form")],
            "target": "new",
            "context": {"default_box_id": self.id},
        }

    def _retention_exceptions(self):
        return []

    def _retention_counts(self, group_before, direct_before, keep_label):
        self._check_retention_access()
        channel = self.env[CHANNEL]
        label = channel._fields["cc_tag_ids"]
        message = self.env["mail.message"]
        link = message._fields["attachment_ids"]
        # This is an explicit simulation, never part of listing boxes or reading chats.
        for model in (channel, message, self.env["cc.episode"], self.env["ir.attachment"]):
            model.flush_model()
        # Table and column names are ORM metadata only. All filter values are bound.
        # Check ALL references for candidate files, including documents invisible to
        # the manager. Only aggregate sizes are returned, never their owners or names.
        self.env.cr.execute(
            f"""
            WITH scope AS (
                SELECT m.id, c.id AS channel_id, COALESCE(c.cc_is_group, FALSE) AS grp,
                    CASE
                        WHEN m.cc_revoked OR m.cc_direction IS NULL OR m.cc_direction = 'note'
                            THEN 'excluded'
                        WHEN EXISTS (SELECT 1 FROM {label.relation} t
                                     WHERE t.{label.column1}=c.id AND t.{label.column2}=%(label)s)
                            THEN 'protected'
                        WHEN m.cc_state IN ('pending','uncertain','failed','unknown')
                            OR m.cc_media_state='pending' THEN 'pending'
                        WHEN m.date IS NULL OR m.date > %(now)s THEN 'undated'
                        WHEN c.cc_is_group THEN
                            CASE WHEN m.date < %(groups)s THEN 'candidate' ELSE 'recent' END
                        WHEN e.closed_at IS NULL OR e.closed_at < m.date
                            OR e.closed_at < e.opened_at OR e.closed_at > %(now)s THEN 'undated'
                        WHEN e.closed_at < %(direct)s THEN 'candidate'
                        ELSE 'recent'
                    END AS reason
                FROM {channel._table} c
                JOIN mail_message m ON m.cc_channel_id=c.id
                LEFT JOIN cc_episode e ON e.id=m.cc_episode_id AND e.channel_id=c.id
                WHERE c.cc_box_id=%(box)s
            ), files AS (
                SELECT s.grp, a.id, a.store_fname, a.file_size
                FROM scope s
                JOIN {link.relation} r ON r.{link.column1}=s.id
                JOIN ir_attachment a ON a.id=r.{link.column2}
                WHERE s.reason='candidate' AND a.res_model=%(model)s AND a.res_id=s.channel_id
                    AND a.type='binary' AND NOT COALESCE(a.public,FALSE)
                    AND a.access_token IS NULL AND a.res_field IS NULL
                    AND NOT EXISTS (SELECT 1 FROM {link.relation} other
                                    WHERE other.{link.column2}=a.id AND other.{link.column1}<>s.id)
            ), blobs AS (
                SELECT store_fname, MIN(file_size) AS bytes, COUNT(*) AS refs
                FROM files WHERE store_fname IS NOT NULL GROUP BY store_fname
            ), exclusive_files AS (
                SELECT b.store_fname, b.bytes FROM blobs b
                JOIN ir_attachment all_refs ON all_refs.store_fname=b.store_fname
                GROUP BY b.store_fname,b.bytes,b.refs HAVING COUNT(*)=b.refs
            )
            SELECT grp, reason, COUNT(*), 0 FROM scope GROUP BY grp,reason
            UNION ALL SELECT grp,'files',COUNT(*),SUM(file_size) FROM files GROUP BY grp
            UNION ALL SELECT NULL,'exclusive',COUNT(*),SUM(bytes) FROM exclusive_files
        """,
            {
                "box": self.id,
                "model": CHANNEL,
                "label": keep_label.id or None,
                "now": fields.Datetime.now(),
                "groups": group_before,
                "direct": direct_before,
            },
        )
        result = {True: {}, False: {}, None: {}}
        for group, reason, count, size in self.env.cr.fetchall():
            result[group][reason] = count
            if size:
                result[group]["bytes"] = int(size)
        return result


class RetentionPreview(models.TransientModel):
    _name = "cc.retention.preview"
    _description = "Contact Center retention simulation"

    box_id = fields.Many2one("cc.inbox", required=True, readonly=True)
    company_id = fields.Many2one(related="box_id.company_id")
    group_days = fields.Selection(
        [("7", "7 dias"), ("30", "30 dias"), ("90", "90 dias")], default="30", required=True
    )
    direct_months = fields.Selection(
        [("12", "12 meses"), ("24", "24 meses")], default="12", required=True
    )
    keep_label_id = fields.Many2one("cc.label", domain="[('company_id','=',company_id)]")
    summary = fields.Html(compute="_compute_summary", compute_sudo=False)

    @api.depends_context("uid", "company")
    @api.depends("box_id", "group_days", "direct_months", "keep_label_id")
    def _compute_summary(self):
        for wizard in self:
            wizard.summary = False
            if not (wizard.box_id and wizard.group_days and wizard.direct_months):
                continue
            if wizard.keep_label_id and wizard.keep_label_id.company_id != self.env.company:
                raise AccessError(_("Escolha um marcador da empresa atual."))
            now = fields.Datetime.now()
            counts = wizard.box_id._retention_counts(
                now - relativedelta(days=int(wizard.group_days)),
                now - relativedelta(months=int(wizard.direct_months)),
                wizard.keep_label_id,
            )
            wizard.summary = self.env["ir.qweb"]._render(
                "contact_center.retention_report",
                {
                    "direct": counts[False],
                    "groups": counts[True],
                    "disk": counts[None],
                    "size": human_size,
                    "exceptions": wizard.box_id._retention_exceptions(),
                },
            )
