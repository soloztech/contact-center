# License AGPL-3.0-or-later


def migrate(cr, version):
    # Odoo validates the inherited form while loading its parent, before it
    # reads the replacement XML. Limit this rename to our own inherited view.
    cr.execute("""
        UPDATE ir_ui_view
           SET arch_db = replace(arch_db::text, 'receive_groups', 'group_policy')::jsonb
         WHERE id = (SELECT res_id FROM ir_model_data WHERE module = 'contact_center'
                     AND name = 'inbox_retention_button' AND model = 'ir.ui.view')
    """)
