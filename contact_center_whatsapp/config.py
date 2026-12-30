# License AGPL-3.0-or-later
"""One WhatsApp route lifecycle. Only concrete models installed in this database register."""
import os
import re
import uuid

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .wire import Invalid, client


class Route(models.Model):
    _inherit = "cc.connection"

    @api.model
    def _provider_models(self):
        result = dict(super()._provider_models())
        for name in self.pool.descendants(["cc.whatsapp.base"], "_inherit"):
            model = self.pool[name]
            if not model._abstract:
                if model._provider in result and result[model._provider] != name:
                    raise ValidationError(_("Provedor registrado por mais de um adaptador."))
                result[model._provider] = name
        return result


class WhatsApp(models.AbstractModel):
    _name = "cc.whatsapp.base"
    _inherit = "cc.adapter"
    _description = "WhatsApp"
    _cc_whatsapp = True
    _cc_direct = False
    _webhook_limit = 1024 * 1024
    _prefer_phone = False
    _cc_group_source = True

    @api.depends("route_id")
    def _paths(self):
        for record in self:
            record.webhook_path = "/contact-center/%s/%s" % (self._provider, record.route_id or "")

    @api.model_create_multi
    def create(self, vals_list):
        routes = []
        for vals in vals_list:
            if "connection_id" in vals:
                raise ValidationError(_("A conexão é atribuída pela caixa."))
            routes.append(dict(box_id=vals.get("box_id"), provider=self._provider,
                               network="whatsapp", account=self._account(vals)))
        links = self.env["cc.connection"].sudo().with_context({}).create(routes)
        records = super().create([
            dict(vals, connection_id=link.id, route_id=self._route_id(vals), generation=uuid.uuid4().hex)
            for vals, link in zip(vals_list, links)
        ])
        records.sudo()._sync_outbound()
        return records

    def _route_id(self, vals):
        return uuid.uuid4().hex

    def _check_changes(self, vals):
        if vals.keys() - {"enabled", "allow_send"}:
            raise ValidationError(_("Cadastre uma nova conexão para alterar a identidade da rota."))

    def write(self, vals):
        if not vals:
            return True
        self._check_changes(vals)
        if {"server_id", "session", "enabled", "allow_send"} & vals.keys():
            vals = dict(vals, generation=uuid.uuid4().hex)
            if "enabled" in vals and not vals["enabled"]:
                vals["allow_send"] = False
        result = super().write(vals)
        if "generation" in vals:
            routes = self.sudo()
            routes._sync_outbound()
            self.env["mail.message"]._cancel_whatsapp_pending([
                ("cc_connection_id", "in", routes.connection_id.ids),
            ])
            routes.box_id._notify_agents()
        return result

    def _sync_outbound(self):
        for conn in self:
            if conn.allow_send and not conn.enabled:
                raise ValidationError(_("Habilite a recepção antes do envio."))
            if conn.allow_send and not conn.connection_id._selected():
                raise ValidationError(_("O mapa de saída não autoriza esta conexão."))
            if conn.connection_id.outbound != conn.allow_send:
                conn.connection_id.outbound = conn.allow_send
        self.box_id.invalidate_recordset(["delivery_notice"])

    def _can_send(self):
        route = self.sudo().connection_id
        return bool(self.enabled and self.allow_send and route.outbound and route._selected())

    def _prefix(self):
        return "whatsapp:" + self.sudo().connection_id.account + ":"

    def _addresses(self, ch):
        prefix = self._prefix()
        keys = self.env["cc.alias"].sudo().search([
            ("channel_id", "=", ch.id), ("box_id", "=", self.box_id.id),
        ], order="id").mapped("key")
        return self._order_keys([key for key in keys if key.startswith(prefix)], prefix)

    def _order_keys(self, keys, prefix):
        if self._prefer_phone:
            keys.sort(key=lambda key: not key.startswith(prefix + "pn:"))
        return keys

    def _blocked(self, keys, blocked=None):
        # A channel may already contain conflicting addresses before the next inbound event.
        if len(keys) > 1 and len({k.rpartition(":")[0] for k in keys}) < len(set(keys)):
            return True
        if blocked is None:
            blocked = self.env["cc.address.review"]._blocked_keys(self.box_id)
        return any((self.box_id.id, key) in blocked for key in keys)

    def _setting(self, name):
        return os.getenv(f"CC_{self._provider.upper()}_{name}_{self.route_id.upper()}")

    def _accept_source(self, address):
        return address and self._setting("SOURCE") == address

    def _ingest(self, raw, headers):
        self.ensure_one()
        if not self.env.su or not self.enabled or not self.box_id.active:
            raise PermissionError
        return self._receive_webhook(raw, headers)


class Adapter(models.AbstractModel):
    _name = "cc.whatsapp.adapter"
    _description = "Direct WhatsApp connection"
    _rec_name = "box_id"
    _inherit = "cc.whatsapp.base"
    _cc_config_group = "base.group_system"
    _cc_direct = True
    _webhook_limit = 8 * 1024 * 1024
    _prefer_phone = True
    _cc_poll_limit = 10

    instance_id = fields.Char(required=True, copy=False)
    _sql_constraints = [
        ("route", "unique(route_id)", "Repeated webhook route."),
        ("link", "unique(connection_id)", "Repeated connection."),
        ("instance", "unique(server_id,instance_id)", "Instance already configured on this server."),
        ("session", "unique(server_id,session)", "Session already configured on this server."),
    ]

    def _account(self, vals):
        if not re.fullmatch(r"[1-9][0-9]{7,14}", vals.get("owner") or ""):
            raise ValidationError(_("Informe o titular com DDI e apenas números."))
        if not all(re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", vals.get(k) or "") for k in ("session", "instance_id")):
            raise ValidationError(_("Identificação de instância inválida."))
        return "pn:" + vals["owner"]

    def _cc_capabilities(self):
        return list(self._protocol.CAPS) if self._can_send() else []

    def _client(self):
        origin = self.server_id.url.rstrip("/")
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


def deactivate(env, registry=None, *, provider):
    cr = env if registry is not None else env.cr
    cr.execute("UPDATE cc_connection SET outbound=false WHERE provider=%s AND outbound", [provider])
    cr.execute("""
        UPDATE mail_message m SET cc_state='failed' FROM cc_connection c
         WHERE c.id=m.cc_connection_id AND c.provider=%s AND m.cc_sender_id IS NOT NULL
           AND m.cc_state='pending' AND m.cc_external_id IS NULL
    """, [provider])
