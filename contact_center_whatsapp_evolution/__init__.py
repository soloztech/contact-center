# License AGPL-3.0-or-later
from odoo import api, http, models
from odoo.addons.contact_center_whatsapp.config import deactivate
from odoo.addons.contact_center_whatsapp.controllers import webhook

from . import protocol


class Route(models.Model):
    _inherit = "cc.connection"

    @api.model
    def _provider_models(self):
        return {**super()._provider_models(), "evolution": "cc.evolution.connection"}


class Connection(models.Model):
    _name = "cc.evolution.connection"
    _inherit = "cc.whatsapp.adapter"
    _description = "Evolution connection"
    _provider = "evolution"
    _api_header = "apikey"
    _reserve_id = False
    _protocol = protocol


class Webhook(http.Controller):
    @http.route("/contact-center/evolution/<string:route_id>", auth="public", type="http",
                methods=["POST"], csrf=False, save_session=False)
    def incoming(self, route_id, **kw):
        return webhook("cc.evolution.connection", route_id)


def uninstall_hook(env, registry=None):
    deactivate(env, registry, "evolution")


from . import recovery
