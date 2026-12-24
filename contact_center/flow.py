# License AGPL-3.0-or-later
"""Team changes belong to the interaction. Deferrals belong to one operator."""
from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from .followup import _identity
from .inbox import CHANNEL

PRIORITIES = [("normal", "Normal"), ("high", "Alta"), ("urgent", "Urgente")]


class Movement(models.Model):
    _name = "cc.movement"
    _description = "Contact Center team activity"
    _order = "id desc"

    channel_id = fields.Many2one(CHANNEL, required=True, ondelete="cascade")
    episode_id = fields.Many2one("cc.episode", required=True, ondelete="cascade")
    action = fields.Selection([
        ("join", "Entrada"), ("leave", "Saída"), ("invite", "Convite"),
        ("transfer", "Transferência"), ("resolve", "Resolução"),
        ("reopen", "Reabertura"), ("return", "Retorno"), ("priority", "Prioridade"),
    ], required=True)
    actor_id = fields.Many2one("res.users", ondelete="set null")
    target_id = fields.Many2one("res.users", ondelete="set null")
    priority = fields.Selection(PRIORITIES)

    def init(self):
        self.env.cr.execute(
            "CREATE INDEX IF NOT EXISTS cc_movement_channel_page ON cc_movement(channel_id,id)"
        )


class Channel(models.Model):
    _inherit = CHANNEL

    # Only elevated priorities are stored. Closing clears the current value.
    cc_priority = fields.Selection(PRIORITIES, copy=False)

    def _cc_move(self, action, actor=False, target=False, priority=False):
        self.ensure_one()
        self.env["cc.movement"].sudo().with_context({}).create({
            "channel_id": self.id, "episode_id": self.cc_episode_id.id,
            "action": action, "actor_id": actor, "target_id": target, "priority": priority,
        })


class Preference(models.Model):
    _inherit = "cc.preference"

    snoozed_until = fields.Datetime(groups="base.group_system")


class Inbox(models.Model):
    _inherit = "cc.inbox"

    @api.model
    def get_movements(self, channel_id, before=False):
        if not _identity(channel_id) or (before is not False and not _identity(before)):
            raise ValidationError(_("Movimentação inválida."))
        panel = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        ch = panel._checked(channel_id)
        domain = [("channel_id", "=", ch.id)]
        if before:
            domain.append(("id", "<", before))
        moves = panel.env["cc.movement"].sudo().search(domain, limit=51)
        return dict(more=len(moves) > 50, rows=[
            dict(id=m.id, action=m.action, date=fields.Datetime.to_string(m.create_date),
                 actor=m.actor_id.name or False, target=m.target_id.name or False,
                 priority=m.priority or False)
            for m in moves[:50]
        ])

    def _flow_channel(self, channel_id, episode_id):
        if not _identity(channel_id) or not _identity(episode_id):
            raise ValidationError(_("Atendimento inválido."))
        panel = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        ch = panel._checked(channel_id)
        ch.cc_box_id._lock_team_access()
        ch._cc_lock(change=True)
        if ch.cc_episode_id.id != episode_id or panel.env.user not in ch._cc_active(ch.cc_box_id._eligible()):
            raise AccessError(_("Entre no atendimento atual para fazer esta alteração."))
        return ch

    @api.model
    def set_priority(self, channel_id, episode_id, priority, previous):
        if priority not in ("normal", "high", "urgent"):
            raise ValidationError(_("Prioridade inválida."))
        ch = self._flow_channel(channel_id, episode_id)
        if previous != (ch.cc_priority or "normal"):
            raise UserError(_("A prioridade mudou. Atualize a conversa."))
        if priority != previous:
            ch.sudo().cc_priority = priority if priority != "normal" else False
            ch._cc_move("priority", self.env.uid, priority=priority)
            ch.cc_box_id._notify_agents(list_only=True)
        return True

    @api.model
    def set_snooze(self, channel_id, episode_id, latest_id, when, previous=False):
        ch = self._flow_channel(channel_id, episode_id)
        if type(latest_id) is not int or latest_id != (ch.cc_latest_id.id or 0):
            raise UserError(_("A conversa mudou. Confira antes de adiar."))
        now = fields.Datetime.now()
        until = False
        if when is not False:
            try:
                until = fields.Datetime.to_datetime(when) if isinstance(when, str) and len(when) == 19 else None
            except ValueError:
                until = None
            if not until or until <= now:
                raise ValidationError(_("Escolha uma data e hora futuras."))
        pref = ch.cc_box_id._personal_pref(ch, create=True)
        old = pref.snoozed_until
        if pref.archived or previous != (fields.Datetime.to_string(old) if old and old > now else False):
            raise UserError(_("Sua conversa mudou. Atualize a lista."))
        pref.snoozed_until = until
        ch.cc_box_id._notify_agents(ch.env.user, list_only=True)
        return True
