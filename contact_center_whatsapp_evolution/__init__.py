# License AGPL-3.0-or-later
from functools import partial

from odoo import models
from odoo.addons.contact_center_whatsapp.config import deactivate
from odoo.addons.contact_center_whatsapp.evolution import protocol, recovery


class Connection(recovery.Connection, models.Model):
    _name = "cc.evolution.connection"
    _inherit = "cc.whatsapp.adapter"
    _description = "Evolution connection"
    _provider = "evolution"
    _cc_provider_label = "Evolution"
    _api_header = "apikey"
    _reserve_id = False
    _protocol = protocol


uninstall_hook = partial(deactivate, provider=Connection._provider)
