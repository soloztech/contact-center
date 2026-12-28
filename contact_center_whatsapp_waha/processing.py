# License AGPL-3.0-or-later
"""Private, short-lived inputs for deferred calls. Scheduling belongs to the extension."""
from datetime import datetime, timedelta

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.addons.contact_center.inbox import AddressConflict
from odoo.exceptions import AccessError, UserError

from . import actions, delivery, group_tools, media

FAMILY = {"event": "inbound", "capture": "media", "send": "outbound",
          "action": "outbound", "group": "outbound"}
LIFETIME = timedelta(days=1)


class Work(models.Model):
    _name = "cc.waha.work"
    _description = "Private WAHA operation inputs"
    _rec_name = "operation"

    connection_id = fields.Many2one("cc.waha.connection", required=True, ondelete="cascade")
    generation = fields.Char(required=True)
    operation = fields.Char(required=True)
    target_id = fields.Integer(index=True)
    card_ref = fields.Char(index="btree_not_null")
    actor_id = fields.Many2one("res.users", required=True, ondelete="cascade")
    params = fields.Json(prefetch=False)

    @api.model
    def _capture_active(self, ticket_id, mid):
        # The worker can resume after the deadline even before autovacuum runs.
        return self.sudo().search_count([
            ("id", "=", ticket_id), ("operation", "=", "capture_retry"), ("target_id", "=", mid),
            ("create_date", ">=", fields.Datetime.now() - LIFETIME),
        ])

    @api.model
    def _capture_retries(self, messages):
        targets = messages.filtered(lambda m: m.cc_media_state in ("pending", "failed") and not m.cc_revoked)
        if not targets:
            return {}
        now = fields.Datetime.now()
        pending = set(targets.filtered(lambda m: m.cc_media_state == "pending").ids)
        rows = self.sudo().search([
            ("operation", "=", "capture_retry"), ("target_id", "in", targets.ids),
            ("params", "!=", False), ("create_date", ">=", now - LIFETIME),
        ])
        return {w.target_id: w for w in rows if w.generation == w.connection_id.generation
                and (w.target_id not in pending or w.create_date < now - timedelta(minutes=5))}

    @api.autovacuum
    def _expire_inputs(self):
        expired = self.sudo().search([("create_date", "<", fields.Datetime.now() - LIFETIME)])
        captures = expired.filtered(lambda w: w.operation == "capture_retry")
        if captures:
            self.env["mail.message"].sudo().search([
                ("id", "in", captures.mapped("target_id")), ("cc_media_state", "=", "pending"),
            ]).write({"cc_media_state": "expired"})
        expired.unlink()


class Connection(models.Model):
    _inherit = "cc.waha.connection"

    def _defer(self, operation, target=0, params=None, actor=SUPERUSER_ID):
        family = FAMILY[operation]
        box = self.box_id
        if not box._cc_uses_queue("waha", family):
            return False
        if operation == "event":
            group_id = params.get("group_jid")
            if group_id and not self._admit_group(group_id, params["occurred_at"]):
                return "ignored"
            # Direct receipts do not include a message timestamp.
            if "occurred_at" in params:
                params = dict(params, occurred_at=params["occurred_at"].isoformat())
        work = self.env["cc.waha.work"].sudo().create(dict(
            connection_id=self.id, generation=self.generation, operation=operation,
            target_id=target, actor_id=actor, params=params,
        ))
        if not box.with_user(actor)._cc_enqueue("waha", family, work.id):
            raise UserError(_("Não foi possível agendar a operação."))
        return True


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _retention_pending_sql(self):
        self.env["cc.waha.action"].flush_model(["message_id", "state"])
        self.env["cc.waha.work"].flush_model(["operation", "target_id"])
        return f"""
            ({super()._retention_pending_sql()})
            OR EXISTS (
                SELECT 1 FROM cc_waha_action a WHERE a.message_id=m.id
                  AND a.state IN ('pending', 'unknown', 'accepted')
            )
            OR EXISTS (
                SELECT 1 FROM cc_waha_work w WHERE w.target_id=m.id
                  AND w.operation IN ('capture', 'send')
            )
        """

    @api.model
    def _cc_processing_providers(self):
        providers = super()._cc_processing_providers()
        return dict(providers, waha=("WAHA", ("inbound", "outbound", "media")))

    def _cc_execute(self, provider, family, record_id):
        if provider != "waha":
            return super()._cc_execute(provider, family, record_id)
        self.ensure_one()
        self.env.cr.execute("SELECT id FROM cc_waha_work WHERE id=%s FOR UPDATE", [record_id])
        if not self.env.cr.fetchone():
            raise UserError(_("Operação indisponível ou expirada."))
        work = self.env["cc.waha.work"].sudo().browse(record_id)
        conn, op, target = work.connection_id, work.operation, work.target_id
        if (conn.box_id != self or not conn.enabled or not conn.box_id.active
                or conn.generation != work.generation or FAMILY.get(op) != family
                or work.create_date < fields.Datetime.now() - LIFETIME
                or work.actor_id.id != self.env.uid
                or (family == "outbound" and not work.actor_id.active)
                or (family != "outbound" and self.env.uid != SUPERUSER_ID)):
            raise AccessError(_("Operação fora do escopo autorizado."))
        registry = self.env.registry
        if op == "event":
            values = work.params.copy()
            if "occurred_at" in values:
                values["occurred_at"] = datetime.fromisoformat(values["occurred_at"])
            try:
                conn._apply_event(values)
            except AddressConflict:
                # Keep the same durable address hold as the direct webhook.
                pass
        elif op in ("send", "capture"):
            msg = self.env["mail.message"].sudo().browse(target).exists()
            if not msg or msg.cc_channel_id.cc_box_id != self:
                raise AccessError(_("Mensagem indisponível."))
            if op == "capture":
                media._capture(registry, conn.id, work.generation, target,
                               msg.cc_external_id, work.params)
            else:
                if msg.cc_connection_id != conn.connection_id or msg.cc_sender_id != work.actor_id:
                    raise AccessError(_("Autoria inválida."))
                delivery._send(registry, target, bool(msg.cc_media_kind))
                # The dispatcher reserves in an independent, committed transaction.
                with registry.cursor() as cr:
                    cr.execute("SELECT cc_state FROM mail_message WHERE id=%s", [target])
                    if cr.fetchone() == ("pending",):
                        raise UserError(_("Envio pendente. Confira a autorização e a conexão."))
        else:
            model = "cc.waha.action" if op == "action" else "cc.waha.group.change"
            item = self.env[model].sudo().browse(target).exists()
            if not item or item.connection_id != conn or item.user_id != work.actor_id:
                raise AccessError(_("Ação indisponível."))
            if op == "action":
                actions._dispatch(registry, target, work.params["value"])
            else:
                group_tools._dispatch_group(registry, target, work.params["text"], work.params["phone"])
        work.unlink()
