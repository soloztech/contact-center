# License AGPL-3.0-or-later
"""Preserve existing opt-ins before the obsolete WAHA field is removed."""
from odoo.tools.sql import column_exists


def migrate(cr, version):
    if (column_exists(cr, "cc_connection", "debug_level")
            and column_exists(cr, "cc_waha_connection", "debug_level")):
        cr.execute("""
            UPDATE cc_connection c SET debug_level = w.debug_level
              FROM cc_waha_connection w
             WHERE c.id = w.connection_id AND c.provider = 'waha'
               AND w.debug_level IN ('errors', 'basic', 'full')
        """)
        cr.execute("ALTER TABLE cc_waha_connection DROP COLUMN debug_level")
