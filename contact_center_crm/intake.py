# License AGPL-3.0-or-later
import logging
from contextlib import contextmanager

from psycopg2 import InterfaceError, OperationalError

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from odoo.addons.contact_center.inbox import CHANNEL

_logger = logging.getLogger(__name__)


@contextmanager
def _optional_crm(channel, operation):
    """A failed CRM rule must not reject a message or prevent joining."""
    # Odoo flushes earlier work when opening the savepoint. Errors from that
    # flush belong to the caller, before the optional CRM operation starts.
    savepoint = channel.env.cr.savepoint()
    try:
        with savepoint:
            yield
    except (InterfaceError, OperationalError, MemoryError):
        # Keep connection failures and PostgreSQL retries in Odoo's hands.
        raise
    except Exception as error:
        if operation == "assign" and isinstance(error, AccessError):
            return  # Joining without access to the lead is normal.
        _logger.warning("CRM %s skipped on channel %s (%s)", operation, channel.id, type(error).__name__)


class Inbox(models.Model):
    _inherit = "cc.inbox"

    crm_intake_user_id = fields.Many2one(
        "res.users", string="Criar leads como", groups="base.group_system",
        check_company=True, copy=False,
        help="Deixe vazio para desativar. Escolha um atendente com acesso de criação no CRM.",
    )
    crm_intake_since = fields.Datetime(
        compute="_compute_crm_intake_since", store=True, copy=False, groups="base.group_system",
    )

    @api.depends("crm_intake_user_id")
    def _compute_crm_intake_since(self):
        for box in self:
            box.crm_intake_since = fields.Datetime.now() if box.crm_intake_user_id else False

    @api.constrains("crm_intake_user_id")
    def _check_crm_intake_user(self):
        for box in self:
            user = box.crm_intake_user_id
            if not user:
                continue
            access = box.with_user(user).env["ir.model.access"]
            if (user.id == SUPERUSER_ID or user not in box._eligible()
                    or not access.check("crm.lead", "create", raise_exception=False)):
                raise ValidationError(_("Escolha um atendente ativo da caixa que possa criar leads."))

    def write(self, vals):
        # Do not carry pending assignments across a change of policy.
        reset = self if vals.get("active") is False else self.browse()
        if "crm_intake_user_id" in vals and not reset:
            reset = self.sudo().filtered(lambda b: b.crm_intake_user_id.id != vals["crm_intake_user_id"])
        result = super().write(vals)
        if reset:
            self.env["cc.crm.link"].sudo().search([
                ("channel_id.cc_box_id", "in", reset.ids), ("pending_episode_id", "!=", False),
            ]).write({"pending_episode_id": False})
        return result

    def _on_inbound_open(self, msg):
        super()._on_inbound_open(msg)
        user = self.crm_intake_user_id
        if not user or not self.crm_intake_since or msg.date < self.crm_intake_since:
            return
        route = msg.cc_connection_id
        ch = msg.cc_channel_id
        if not route.outbound or not route._selected():
            return
        with _optional_crm(ch, "intake"):
            # The inbox has serialized this channel. Existing links count even
            # if they point outside the executor's portfolio.
            if self._crm_links(ch) or user.id == SUPERUSER_ID or user not in self._eligible():
                return
            box = self.with_user(user).with_context(
                {}, allowed_company_ids=[self.company_id.id], tracking_disable=True,
                mail_notify_force_send=False,
            )
            box._lock_team_access()
            lead = box.env["crm.lead"].create({
                "name": _("Atendimento #%s", ch.id), "type": "lead",
                "company_id": self.company_id.id, "user_id": False, "partner_id": False,
            })
            box._crm_record(lead.id)
            self.env["cc.crm.link"].create({
                "channel_id": ch.id, "lead_id": lead.id, "pending_episode_id": ch.cc_episode_id.id,
            })


class Channel(models.Model):
    _inherit = CHANNEL

    def _cc_join(self, uid, action="join"):
        result = super()._cc_join(uid, action)
        if (action != "join" or uid != self.env.uid or uid == SUPERUSER_ID
                or self.cc_is_group or not self.cc_episode_id or not self.cc_box_id.sudo().crm_intake_user_id):
            return result
        link = self.env["cc.crm.link"].sudo().search([
            ("channel_id", "=", self.id), ("pending_episode_id", "=", self.cc_episode_id.id),
        ], limit=1)
        if link:
            with _optional_crm(self, "assign"):
                box = self.cc_box_id.sudo(False).with_context(
                    {}, allowed_company_ids=[self.cc_box_id.company_id.id],
                    mail_notify_force_send=False, mail_auto_subscribe_no_notify=True,
                )
                lead = box._crm_record(link.lead_id.id, write=True)
                if not lead.user_id and lead.type == "lead":
                    lead.write({"user_id": uid})
                link.pending_episode_id = False
        return result
