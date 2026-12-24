# License AGPL-3.0-or-later


def migrate(cr, version):
    # The core has already been upgraded. Preserve technical IDs, speakers and receipts.
    cr.execute("""
        SELECT attname FROM pg_attribute WHERE attrelid='cc_waha_group'::regclass
          AND attname IN ('mode','since','name') AND NOT attisdropped
    """)
    if not cr.fetchall():
        return
    cr.execute("""
        SELECT 1 FROM pg_attribute WHERE attrelid='cc_waha_connection'::regclass
          AND attname='group_auto_since' AND NOT attisdropped
    """)
    if cr.fetchone():
        cr.execute("""
            UPDATE cc_inbox b SET group_auto_since=c.group_auto_since
            FROM cc_waha_connection c WHERE b.id=c.box_id AND c.group_auto_since IS NOT NULL
        """)
        cr.execute("ALTER TABLE cc_waha_connection DROP COLUMN group_auto_since")
    cr.execute("ALTER TABLE cc_waha_group ADD COLUMN IF NOT EXISTS policy_id integer")
    # Same normalized address as peer_prefix(owner) + group_key(jid).
    cr.execute("""
        WITH old AS (
            SELECT g.*, c.box_id,
                   'whatsapp:pn:' || split_part(split_part(c.owner,'@',1),':',1)
                     || ':group:' || split_part(g.jid,'@',1) AS key
              FROM cc_waha_group g JOIN cc_waha_connection c ON c.id=g.connection_id
        ), created AS (
            INSERT INTO cc_group (box_id,key,name,mode,since,create_uid,create_date,write_uid,write_date)
            SELECT box_id,key,name,mode,since,create_uid,create_date,write_uid,write_date FROM old
            RETURNING id,box_id,key
        )
        UPDATE cc_waha_group g SET policy_id=p.id
          FROM old o JOIN created p ON o.box_id=p.box_id AND o.key=p.key WHERE o.id=g.id
    """)
    cr.execute("""
        SELECT 1 FROM cc_waha_group g LEFT JOIN cc_group p ON p.id=g.policy_id
         WHERE p.id IS NULL OR (p.name,p.mode,p.since) IS DISTINCT FROM (g.name,g.mode,g.since)
         LIMIT 1
    """)
    if cr.fetchone():
        raise ValueError("Incomplete group migration")
    cr.execute("ALTER TABLE cc_waha_group DROP COLUMN name, DROP COLUMN mode, DROP COLUMN since")
