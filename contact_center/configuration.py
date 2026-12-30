# License AGPL-3.0-or-later
"""One server catalog and one configuration form, extended by installed adapters."""
import re
from urllib.parse import urlsplit

from psycopg2.errors import UniqueViolation

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .inbox import AddressConflict


class Server(models.Model):
    _name = "cc.server"
    _description = "Central de Atendimento · Servidor"
    _order = "name, id"

    name = fields.Char(required=True, string="Nome")
    company_id = fields.Many2one(
        "res.company", required=True, default=lambda self: self.env.company, string="Empresa"
    )
    provider = fields.Selection("_providers", string="Provedor", required=True)
    url = fields.Char(required=True, string="URL", help="Origem HTTPS, sem caminho ou credenciais.")

    @api.model
    def _providers(self):
        result = []
        for key, model in self.env["cc.connection"]._provider_models().items():
            if model not in self.env:
                continue
            adapter = self.env[model]
            if getattr(adapter, "_cc_provider_label", None) and (
                self.env.uid == SUPERUSER_ID or self.env.user.has_group(adapter._cc_config_group)
            ):
                result.append((key, adapter._cc_provider_label))
        return sorted(result, key=lambda item: item[1])

    @api.model
    def _allowed_providers(self):
        return [key for key, label in self._providers()]

    @api.constrains("url")
    def _check_url(self):
        for server in self:
            if not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?/?", server.url or ""):
                raise ValidationError(_("Informe somente a origem HTTPS, sem caminho ou credenciais."))
            try:
                urlsplit(server.url).port
            except ValueError:
                raise ValidationError(_("Porta inválida.")) from None

    def write(self, vals):
        if any(
            vals.get("provider", s.provider) != s.provider
            or vals.get("company_id", s.company_id.id) != s.company_id.id
            for s in self
        ):
            raise ValidationError(_("Cadastre outro servidor para trocar de provedor ou empresa."))
        if "url" in vals:
            for server in self:
                if server.url != vals["url"]:
                    self.env[server._adapter_model()]._check_origin_change(server)
        return super().write(vals)

    def _adapter_model(self):
        self.ensure_one()
        self.read(["provider"])
        model = self.env["cc.connection"]._provider_models().get(self.provider)
        if not model or self.provider not in self._allowed_providers():
            raise AccessError(_("Provedor indisponível."))
        return model

    def action_new_connection(self):
        model = self._adapter_model()
        return {
            "type": "ir.actions.act_window", "name": _("Nova conexão"),
            "res_model": model, "views": [(False, "form")],
            "context": {"default_server_id": self.id, "default_company_id": self.company_id.id},
        }


class Adapter(models.AbstractModel):
    _name = "cc.adapter"
    _description = "Central de Atendimento · Configuração de conexão"
    _check_company_auto = True

    # The transport keeps its row and its locks. There is no second editable copy.
    connection_id = fields.Many2one("cc.connection", required=True, readonly=True, copy=False, ondelete="restrict")
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    box_id = fields.Many2one("cc.inbox", required=True, check_company=True, ondelete="restrict")
    server_id = fields.Many2one("cc.server", required=True, check_company=True, ondelete="restrict")
    provider = fields.Selection(related="server_id.provider", string="Provedor")
    session = fields.Char(required=True, copy=False)
    owner = fields.Char(required=True, copy=False)
    enabled = fields.Boolean(default=False, copy=False)
    allow_send = fields.Boolean(default=False, copy=False)
    route_id = fields.Char(required=True, readonly=True, copy=False)
    generation = fields.Char(required=True, readonly=True, copy=False)
    webhook_path = fields.Char(compute="_paths")

    def _check_changes(self, vals):
        if vals.keys() - {"enabled", "allow_send"}:
            raise ValidationError(_("Cadastre uma nova conexão para alterar a identidade da rota."))

    def _handle_webhook(self, req):
        """Called once after the connector has matched the route and checked the source."""
        try:
            with self.env.cr.savepoint():
                try:
                    self._ingest(req.get_data(), req.headers)
                except AddressConflict:
                    # Keep the address review, without associating conflicting identities.
                    return 409
        except PermissionError:
            return 403
        except (KeyError, AttributeError, TypeError, ValueError, OverflowError, OSError, RecursionError):
            return 400
        except ValidationError:
            return 409
        except UniqueViolation:
            return 503
        return 204

    def _ingest(self, raw, headers, *, trace=None):
        self.ensure_one()
        if not self.env.su or not self.enabled or not self.box_id.active:
            raise PermissionError
        return self._receive_webhook(raw, headers, trace=trace)

    def _paths(self):
        raise NotImplementedError

    @api.constrains("server_id")
    def _check_server_provider(self):
        for adapter in self:
            if adapter.server_id.provider != adapter._provider:
                raise ValidationError(_("O servidor pertence a outro provedor."))

    @api.model
    def _check_origin_change(self, server):
        raise ValidationError(_("Cadastre outro servidor para alterar a origem."))


class Connection(models.Model):
    _inherit = "cc.connection"

    company_id = fields.Many2one(related="box_id.company_id", string="Empresa")
    provider_name = fields.Char(compute="_compute_configuration", string="Provedor")
    server_id = fields.Many2one("cc.server", compute="_compute_configuration", string="Servidor")
    session = fields.Char(compute="_compute_configuration", string="Sessão")
    enabled = fields.Boolean(compute="_compute_configuration", string="Recepção")

    def _compute_configuration(self):
        adapters = self._adapters()
        for route in self:
            config = adapters.get(route.id)
            if not getattr(config, "_cc_provider_label", None):
                config = False
            route.provider_name = config._cc_provider_label if config else route.provider
            route.server_id = config and config.server_id
            route.session = config and config.session
            route.enabled = config and config.enabled

    def action_configure(self):
        self.ensure_one()
        self.read(["provider"])
        config = self._adapters().get(self.id)
        if not getattr(config, "_cc_provider_label", None):
            raise AccessError(_("Configuração indisponível para esta conexão."))
        return {
            "type": "ir.actions.act_window", "name": _("Conexão"),
            "res_model": config._name, "res_id": config.id, "views": [(False, "form")],
        }
