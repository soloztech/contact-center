# License AGPL-3.0-or-later


def migrate(cr, version):
    cr.execute("""
        UPDATE mail_guest g SET cc_box_id=c.box_id
          FROM cc_waha_speaker s
          JOIN cc_waha_group grp ON grp.id=s.group_id
          JOIN cc_waha_connection c ON c.id=grp.connection_id
         WHERE s.guest_id=g.id AND g.cc_box_id IS NULL
    """)
