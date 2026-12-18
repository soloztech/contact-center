# License AGPL-3.0-or-later
from odoo import release


def migrate(cr, version):
    table = "mail_channel" if release.version_info[0] == 16 else "discuss_channel"
    cr.execute("UPDATE " + table + " SET active = FALSE WHERE cc_box_id IS NOT NULL AND active")
