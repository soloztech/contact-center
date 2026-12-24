# License AGPL-3.0-or-later


def migrate(cr, version):
    # Databases upgrading directly from versions before 0.21 lack this column.
    cr.execute("""
        SELECT 1 FROM pg_attribute
        WHERE attrelid = 'cc_inbox'::regclass AND attname = 'receive_groups' AND NOT attisdropped
    """)
    if cr.fetchone():
        cr.execute("UPDATE cc_inbox SET group_policy = 'none' WHERE receive_groups IS NOT TRUE")
        cr.execute("ALTER TABLE cc_inbox DROP COLUMN receive_groups")
