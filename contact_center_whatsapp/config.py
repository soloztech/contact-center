# License AGPL-3.0-or-later
import os
import re
import uuid
from urllib.parse import urlsplit

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .wire import Invalid, client


class Server(models.Model):
    _name = "cc.whatsapp.server"
    _description = "WhatsApp API server"

    name = fields.Char(required=True)
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    url = fields.Char(required=True)

    @api.constrains("url")
    def _check_origin(self):
        for server in self:
            origin = urlsplit(server.url)
            if (origin.scheme != "https" or not origin.hostname or origin.username is not None
                    or not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?", server.url)):
                raise ValidationError(_("Informe somente a origem HTTPS, sem caminho ou credenciais."))

    def write(self, vals):
        if {"url", "company_id"} & vals.keys():
            raise ValidationError(_("Cadastre outro servidor para alterar a origem ou empresa."))
        return super().write(vals)


class Adapter(models.AbstractModel):
    _name = "cc.whatsapp.adapter"
    _description = "Direct WhatsApp connection"
    _rec_name = "box_id"
    _check_company_auto = True
    _cc_whatsapp = True
    _cc_poll_limit = 10

    box_id = fields.Many2one("cc.inbox", required=True, ondelete="restrict", check_company=True)
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    server_id = fields.Many2one("cc.whatsapp.server", required=True, ondelete="restrict", check_company=True)
    session = fields.Char(required=True, copy=False)
    instance_id = fields.Char(required=True, copy=False)
    owner = fields.Char(required=True, copy=False)
    connection_id = fields.Many2one("cc.connection", required=True, copy=False, readonly=True, ondelete="restrict")
    enabled = fields.Boolean(default=False, copy=False)
    allow_send = fields.Boolean(default=False, copy=False)
    generation = fields.Char(required=True, copy=False, readonly=True)
    route_id = fields.Char(required=True, copy=False, readonly=True)
    webhook_path = fields.Char(compute="_paths")
    _sql_constraints = [
        ("route", "unique(route_id)", "Repeated webhook route."),
        ("link", "unique(connection_id)", "Repeated connection."),
        ("instance", "unique(server_id,instance_id)", "Instance already configured on this server."),
        ("session", "unique(server_id,session)", "Session already configured on this server."),
    ]

    @api.depends("route_id")
    def _paths(self):
        for record in self:
            record.webhook_path = "/contact-center/%s/%s" % (self._provider, record.route_id or "")

    @api.model_create_multi
    def create(self, vals_list):
        routes = []
        for vals in vals_list:
            if not re.fullmatch(r"[1-9][0-9]{7,14}", vals.get("owner") or ""):
                raise ValidationError(_("Informe o titular com DDI e apenas números."))
            if not all(re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", vals.get(k) or "") for k in ("session", "instance_id")):
                raise ValidationError(_("Identificação de instância inválida."))
            routes.append(dict(box_id=vals.get("box_id"), provider=self._provider,
                               network="whatsapp", account="pn:" + vals["owner"]))
        links = self.env["cc.connection"].sudo().with_context({}).create(routes)
        records = super().create([
            dict(vals, connection_id=link.id, route_id=uuid.uuid4().hex, generation=uuid.uuid4().hex)
            for vals, link in zip(vals_list, links)
        ])
        records._sync_outbound()
        return records

    def write(self, vals):
        if vals.keys() - {"enabled", "allow_send"}:
            raise ValidationError(_("Cadastre uma nova conexão para alterar a identidade da rota."))
        if not vals:
            return True
        vals = dict(vals, generation=uuid.uuid4().hex)
        if "enabled" in vals and not vals["enabled"]:
            vals["allow_send"] = False
        result = super().write(vals)
        self._sync_outbound()
        self.env["mail.message"].sudo().search([
            ("cc_connection_id", "in", self.connection_id.ids), ("cc_sender_id", "!=", False),
            ("cc_state", "=", "pending"), ("cc_external_id", "=", False),
        ]).write({"cc_state": "failed"})
        self.sudo().box_id._notify_agents()
        return result

    def _sync_outbound(self):
        for conn in self.sudo():
            if conn.allow_send and not conn.enabled:
                raise ValidationError(_("Habilite a recepção antes do envio."))
            conn.connection_id.outbound = conn.allow_send
            if conn.allow_send and not conn.connection_id._selected():
                raise ValidationError(_("O mapa de saída não autoriza esta conexão."))

    def _can_send(self):
        return bool(self.enabled and self.allow_send and self.connection_id.outbound
                    and self.connection_id._selected())

    def _cc_capabilities(self):
        return list(self._protocol.CAPS) if self._can_send() else []

    def _setting(self, name):
        return os.getenv(f"CC_{self._provider.upper()}_{name}_{self.route_id.upper()}")

    def _client(self):
        origin = self.server_id.url
        if self._setting("URL") != origin:
            raise Invalid()
        return client(origin, self._api_header, self._setting("API_KEY"))

    def _verify(self, call):
        self._protocol.verify(call, self.session, self.owner, instance_id=self.instance_id)

    def action_check_account(self):
        self.ensure_one()
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Acesso restrito."))
        self.check_access_rights("read")
        self.check_access_rule("read")
        try:
            self._verify(self._client())
        except (ValueError, TypeError, KeyError, OSError):
            raise ValidationError(_("Não foi possível confirmar a conta e o titular.")) from None
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"message": _("Instância conectada e titular confirmado."), "type": "success"}}


def deactivate(env, registry, provider):
    cr = env if registry is not None else env.cr
    cr.execute("UPDATE cc_connection SET outbound=false WHERE provider=%s AND outbound", [provider])
    cr.execute("""
        UPDATE mail_message m SET cc_state='failed' FROM cc_connection c
         WHERE c.id=m.cc_connection_id AND c.provider=%s AND m.cc_sender_id IS NOT NULL
           AND m.cc_state='pending' AND m.cc_external_id IS NULL
    """, [provider])
