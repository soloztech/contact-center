# License AGPL-3.0-or-later
from functools import partial

from odoo import models
from odoo.addons.contact_center_whatsapp.config import deactivate
from odoo.addons.contact_center_whatsapp.wuzapi import protocol, recovery


class Connection(recovery.Connection, models.Model):
    _name = "cc.wuzapi.connection"
    _inherit = "cc.whatsapp.adapter"
    _description = "WuzAPI connection"
    _provider = "wuzapi"
    _cc_provider_label = "WuzAPI"
    _api_header = "token"
    _reserve_id = True
    _protocol = protocol


uninstall_hook = partial(deactivate, provider=Connection._provider)
