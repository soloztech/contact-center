# License AGPL-3.0-or-later


def migrate(cr, version):
    # init() has built cc_transport_by_sender. The old key was too broad
    # for two group participants using the same native message ID.
    cr.execute("DROP INDEX IF EXISTS cc_transport_message")
