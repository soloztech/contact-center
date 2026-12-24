# License AGPL-3.0-or-later
from odoo import _, api, models


class Inbox(models.Model):
    _inherit = "cc.inbox"

    @api.model
    def _document_types(self):
        types = super()._document_types()
        types["crm.lead"] = (
            _("Oportunidades"), "crm.crm_case_tree_view_oppor", [("type", "=", "opportunity")], None,
        )
        return types
