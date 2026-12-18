# License AGPL-3.0-or-later
from odoo import release


def migrate(cr, version):
    channel = "mail_channel" if release.version_info[0]==16 else "discuss_channel"
    cr.execute(
        "UPDATE mail_guest g SET cc_box_id=c.cc_box_id FROM "+channel+" c "
        "WHERE g.id=c.cc_guest_id AND c.cc_box_id IS NOT NULL AND g.cc_box_id IS NULL"
    )
    # cc_history_page now also handles lookups by channel alone.
    if release.version_info[0] == 16:
        cr.execute("DROP INDEX IF EXISTS mail_message_cc_channel_id_index")
    else:
        cr.execute("DROP INDEX IF EXISTS mail_message__cc_channel_id_index")
