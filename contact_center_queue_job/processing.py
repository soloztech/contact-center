# License AGPL-3.0-or-later
from psycopg2 import OperationalError

from odoo import _, api, fields, models
from odoo.service.model import PG_CONCURRENCY_ERRORS_TO_RETRY
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.addons.queue_job.exception import FailedJobError, RetryableJobError
from odoo.addons.queue_job.utils import must_run_without_delay


FAMILIES = {
    "inbound": "Entrada",
    "outbound": "Saída",
    "media": "Mídia",
    "contacts": "Contatos",
    "groups": "Grupos",
    "avatars": "Avatares",
    "health": "Saúde",
    "automations": "Automações",
}
PRESETS = {
    "sync": frozenset(),
    "balanced": frozenset(FAMILIES) - {"inbound", "health"},
    "async": frozenset(FAMILIES),
}
PROFILES = [
    ("sync", "Síncrono"),
    ("balanced", "Equilibrado"),
    ("async", "Assíncrono"),
]
PREFIX = "contact_center_queue_job.profile."


class Processing(models.TransientModel):
    _name = "cc.processing"
    _description = "Processamento por provedor"

    @api.model
    def _providers(self):
        return {
            key: (label, set(families).intersection(FAMILIES))
            for key, (label, families) in self.env["cc.inbox"]._cc_processing_providers().items()
            if not FAMILIES.keys().isdisjoint(families)
        }

    @api.model
    def _selection_provider(self):
        return [(key, label) for key, (label, _) in self._providers().items()]

    provider = fields.Selection(
        selection="_selection_provider", required=True, string="Provedor",
        default=lambda self: next(iter(self._providers()), False),
    )
    profile = fields.Selection(
        PROFILES + [("custom", "Personalizado")], required=True, string="Perfil"
    )
    preset = fields.Selection(PROFILES, default="sync", string="Padrão")
    inbound = fields.Boolean(string=FAMILIES["inbound"])
    outbound = fields.Boolean(string=FAMILIES["outbound"])
    media = fields.Boolean(string=FAMILIES["media"])
    contacts = fields.Boolean(string=FAMILIES["contacts"])
    groups = fields.Boolean(string=FAMILIES["groups"])
    avatars = fields.Boolean(string=FAMILIES["avatars"])
    health = fields.Boolean(string=FAMILIES["health"])
    automations = fields.Boolean(string=FAMILIES["automations"])
    show_inbound = fields.Boolean(compute="_compute_available")
    show_outbound = fields.Boolean(compute="_compute_available")
    show_media = fields.Boolean(compute="_compute_available")
    show_contacts = fields.Boolean(compute="_compute_available")
    show_groups = fields.Boolean(compute="_compute_available")
    show_avatars = fields.Boolean(compute="_compute_available")
    show_health = fields.Boolean(compute="_compute_available")
    show_automations = fields.Boolean(compute="_compute_available")

    @api.depends("provider")
    def _compute_available(self):
        providers = self._providers()
        for wizard in self:
            available = providers.get(wizard.provider, (None, set()))[1]
            for family in FAMILIES:
                wizard["show_" + family] = family in available

    @api.model
    def _policy(self, provider):
        value = self.env["ir.config_parameter"].sudo().get_param(PREFIX + provider, "sync")
        if value in PRESETS:
            return value, value, PRESETS[value]
        profile, _, options = value.partition(",")
        preset, *queued = options.split(",")
        if profile != "custom" or preset not in PRESETS or not set(queued) <= FAMILIES.keys():
            raise ValidationError(_("Configuração de processamento inválida."))
        return profile, preset, set(queued)

    @api.model
    def _set_profile(self, provider, profile, queued=(), preset="sync"):
        if not self.env.is_superuser() and not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Apenas administradores podem configurar o processamento."))
        available = self._providers().get(provider)
        if not available or preset not in PRESETS or not set(queued) <= available[1]:
            raise ValidationError(_("Provedor ou recurso indisponível."))
        if profile == "custom":
            value = ",".join(["custom", preset] + sorted(set(queued)))
        elif profile in PRESETS:
            value = profile
        else:
            raise ValidationError(_("Perfil inválido."))
        self.env["ir.config_parameter"].set_param(PREFIX + provider, value)

    @api.onchange("provider")
    def _onchange_provider(self):
        if self.provider:
            self.profile, self.preset, queued = self._policy(self.provider)
            self._display_families(queued)

    @api.onchange("profile")
    def _onchange_profile(self):
        if self.profile in PRESETS:
            self.preset = self.profile
            self._display_families(PRESETS[self.profile])

    def _display_families(self, queued):
        for family in FAMILIES:
            self[family] = family in queued and self["show_" + family]

    def action_save(self):
        self.ensure_one()
        queued = [key for key in FAMILIES if self[key] and self["show_" + key]]
        self._set_profile(self.provider, self.profile, queued, self.preset)
        return {"type": "ir.actions.act_window_close"}

    def action_restore(self):
        self.ensure_one()
        self._set_profile(self.provider, self.preset)
        return {"type": "ir.actions.act_window_close"}


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _cc_uses_queue(self, provider, family):
        self.ensure_one()
        settings = self.env["cc.processing"]
        available = settings._providers().get(provider)
        return bool(available and family in available[1] and family in settings._policy(provider)[2])

    def _cc_enqueue(self, provider, family, record_id):
        if not self._cc_uses_queue(provider, family):
            return False
        if type(record_id) is not int or record_id <= 0:
            raise ValidationError(_("Referência inválida."))
        # Drop caller context, including OCA's test-only immediate execution flags.
        box = self.with_context({}).sudo(False)
        box = box.with_context(allowed_company_ids=[self.sudo().company_id.id])
        if must_run_without_delay(box.env):
            raise UserError(_("Execução assíncrona desativada no servidor."))
        box.with_delay(
            channel="root.contact_center",
            priority=5 if family == "media" else 10,
            identity_key=f"cc:{provider}:{family}:{self.id}:{record_id}",
            description=f"Central de Atendimento · {FAMILIES[family]}",
        )._cc_run_job(provider, family, record_id)
        return True

    def _cc_run_job(self, provider, family, record_id):
        """The connector checks ownership, scope and durable attempt before any effect."""
        self.ensure_one()
        if not self.exists() or not self.sudo().active:
            raise FailedJobError("Contact Center inbox unavailable")
        available = self.env["cc.processing"]._providers().get(provider)
        if not available or family not in available[1]:
            raise FailedJobError("Contact Center operation unavailable")
        # Never return business data or persist raw connector errors in queue.job.
        try:
            self._cc_execute(provider, family, record_id)
        except RetryableJobError:
            if family == "outbound":
                raise FailedJobError("Contact Center delivery requires review") from None
            raise RetryableJobError("Contact Center temporarily unavailable") from None
        except Exception as exc:
            if (family == "inbound" and isinstance(exc, OperationalError)
                    and exc.pgcode in PG_CONCURRENCY_ERRORS_TO_RETRY):
                raise RetryableJobError("Contact Center transaction conflict") from None
            raise FailedJobError("Contact Center operation failed") from None
