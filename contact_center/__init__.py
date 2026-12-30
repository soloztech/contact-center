# License AGPL-3.0-or-later
from odoo import SUPERUSER_ID, _, api
from odoo.exceptions import UserError

from . import inbox, models, contacts, media, controllers, retention, panel, gallery, quick_reply, saved_filter
from . import connection, configuration, link_preview, avatar, documents, snapshot, drafts, followup, history_search, groups, flow
from . import review


def uninstall_hook(env, registry=None):
    # Odoo 16 supplies a cursor and registry. Odoo 18 supplies an environment.
    if registry is not None:
        env = api.Environment(env, SUPERUSER_ID, {})
    # Orphaned attachments would lose the ACL of their resource model.
    if (env["cc.document.snapshot"].search([], limit=1)
            or env["ir.attachment"].search([("res_model", "=", "cc.document.snapshot")], limit=1)):
        raise UserError(_("Migre as versões privadas dos documentos antes de remover este módulo."))
