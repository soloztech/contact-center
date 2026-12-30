# License AGPL-3.0-or-later
"""Administrator review and capability-based recovery of one existing message."""
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _cc_review(self):
        """Read the business state, even when there is no job or its work is complete."""
        boxes = self.with_context(active_test=True)._authorized()
        action = self._technical_list(
            "contact_center.view_tech_pending",
            [
                ("cc_channel_id.cc_box_id", "in", boxes.ids),
                ("cc_connection_id", "!=", False),
                ("cc_revoked", "=", False),
                "|",
                "&", ("cc_media_expired", "=", False),
                ("cc_media_state", "in", (
                    "pending", "expired", "failed", "unavailable", "too_large", "unsupported",
                )),
                "&", ("cc_direction", "=", "out"),
                "&", ("cc_sender_id", "!=", False),
                ("cc_state", "in", ("pending", "uncertain", "unknown", "failed")),
            ],
        )
        search = self.env.ref("contact_center.search_tech_pending")
        action["search_view_id"] = [search.id, search.name]
        return action

    def _cc_history_media_allowed(self, date, *, group=False):
        box = self.sudo()
        if not box.retention_enabled:
            return True
        limits = ((box.retention_group_days, box.retention_group_media_days) if group
                  else (box.retention_direct_days, box.retention_direct_media_days))
        days = min(filter(bool, limits), default=0)
        return not days or date >= fields.Datetime.now() - timedelta(days=days)


class Message(models.Model):
    _inherit = "mail.message"

    cc_review_box_id = fields.Many2one(
        related="cc_channel_id.cc_box_id", string="Caixa", compute_sudo=False, groups="base.group_system"
    )
    cc_review_minutes = fields.Integer(
        string="Idade (min)", compute="_compute_cc_review", groups="base.group_system",
        help="Minutos desde o registro local, calculados ao abrir ou atualizar a lista.",
    )
    cc_review_hint = fields.Char(
        string="Próximo passo", compute="_compute_cc_review", groups="base.group_system"
    )
    cc_retry_capture = fields.Boolean(compute="_compute_cc_review", groups="base.group_system")

    @api.depends("create_date", "cc_state", "cc_media_state", "cc_media_expired", "cc_sender_id",
                 "cc_revoked", "cc_direction", "cc_edited_at", "cc_expired", "cc_connection_id",
                 "cc_generation", "cc_external_id", "cc_media_kind", "attachment_ids", "date")
    @api.depends_context("lang", "uid", "company")
    def _compute_cc_review(self):
        now = fields.Datetime.now()
        options = self._cc_capture_options()
        for msg in self:
            msg.cc_retry_capture = msg.id in options
            seconds = (now - msg.create_date).total_seconds() if msg.create_date else 0
            msg.cc_review_minutes = max(0, int(seconds // 60))
            if msg.cc_sender_id and msg.cc_state in ("uncertain", "unknown"):
                hint = _("Conciliar pelo ID antes de qualquer novo envio")
            elif msg.cc_sender_id and msg.cc_state == "pending":
                hint = _("Conferir agendamento e autorização do autor")
            elif msg.cc_sender_id and msg.cc_state == "failed":
                hint = _("Revisar a falha de envio com o autor")
            elif msg.cc_media_expired:
                hint = False
            elif msg.cc_media_state == "pending" and msg.cc_retry_capture:
                hint = _("Captura sem conclusão. Uma nova tentativa disponível")
            elif msg.cc_media_state == "pending":
                hint = _("Conferir captura e prazo do arquivo na origem")
            elif msg.cc_retry_capture and not options[msg.id][1]:
                hint = _("Conferir e recuperar o arquivo original, se ainda disponível")
            elif msg.cc_retry_capture:
                hint = _("Falha temporária. Uma nova tentativa disponível")
            elif msg.cc_media_state in ("failed", "expired", "unavailable"):
                hint = _("Conferir se o arquivo ainda existe na origem")
            elif msg.cc_media_state in ("too_large", "unsupported"):
                hint = _("Conferir limite e formato do arquivo")
            else:
                hint = False
            msg.cc_review_hint = hint

    def _cc_recovery_capability(self):
        return "recover_group_media" if self.cc_channel_id.cc_is_group else "recover_media"

    def _cc_capture_options(self):
        """Resolve the original connection per batch, independently of today's send route."""
        options = {}
        if (not self.env.user.has_group("base.group_system")
                or not self.env.user.has_group("contact_center.group_agent")):
            return options
        rows = self.sudo().filtered(lambda m: (
            (m.cc_media_state in ("pending", "failed") or m._cc_missing_media())
            and m.cc_connection_id and m.cc_external_id and m.cc_media_kind
            and not (m.cc_media_expired or m.cc_expired or m.cc_revoked or m.cc_edited_at or m.attachment_ids)
        ))
        if not rows:
            return options
        now = fields.Datetime.now()
        boxes = self.env["cc.inbox"].with_context(active_test=True)._authorized()
        for rid, adapter in rows.mapped("cc_connection_id")._adapters().items():
            box = adapter.connection_id.box_id
            if box not in boxes:
                continue
            caps = adapter._cc_capabilities()
            batch = rows.filtered(lambda m: (
                m.cc_connection_id.id == rid and m.cc_channel_id.cc_box_id == box
                and m.cc_generation == adapter.generation
            ))
            if "capture_retry" in caps:
                retries = adapter._cc_capture_retries(batch)
                for mid in batch.ids:
                    if mid in retries:
                        options[mid] = (adapter, retries[mid])
            if not self.env.user.has_group(getattr(adapter, "_cc_config_group", "base.group_system")):
                continue
            window = getattr(adapter, "_cc_recovery_window", None)
            for msg in batch:
                if (msg._cc_missing_media() and msg._cc_recovery_capability() in caps
                        and (not window or now - window <= msg.date <= now)
                        and box._cc_history_media_allowed(msg.date, group=msg.cc_channel_id.cc_is_group)):
                    options[msg.id] = (adapter, None)
        return options

    def _cc_can_retry(self, actor):
        box = self.cc_channel_id.cc_box_id
        user = self.env["res.users"].browse(actor)
        if user not in box._eligible() or self.env.ref("base.group_system") not in user.groups_id:
            return False
        reader = self.with_user(user).with_context({}, allowed_company_ids=[box.company_id.id])
        return bool(reader.search([("id", "=", self.id)], limit=1))

    def _cc_missing_media(self):
        return (self.cc_media_state in ("unsupported", "unavailable")
                and self.cc_direction == "in" and not self.cc_edited_at and not self.cc_revoked
                and not self.cc_expired and not self.cc_media_expired)

    def action_cc_retry_capture(self):
        """Request only this file through the original adapter."""
        self.ensure_one()
        msg = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        if not msg.env.user.has_group("base.group_system"):
            raise AccessError(_("Apenas administradores podem recuperar a mídia."))
        boxes = msg.env["cc.inbox"]._authorized()
        if not msg.search([("id", "=", msg.id), ("cc_channel_id.cc_box_id", "in", boxes.ids)]):
            raise AccessError(_("Mensagem indisponível."))
        option = msg._cc_capture_options().get(msg.id)
        if not option:
            raise UserError(_("Captura indisponível, já agendada ou expirada."))
        adapter, ticket = option
        adapter._cc_recover_media(msg.sudo(), ticket)
        return {"type": "ir.actions.client", "tag": "reload"}
