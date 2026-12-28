from . import models, events, delivery, controllers, recovery, groups, media, reactions, actions, receipts, participants
from . import group_tools, communication, interactive, processing



def uninstall_hook(env, registry=None):
    # Keep the historical route and free its outbound slot. Reserved sends stay unresolved.
    cr = env if registry is not None else env.cr
    cr.execute("UPDATE cc_connection SET outbound=false WHERE provider='waha' AND outbound")
    cr.execute("""
        UPDATE mail_message m SET cc_state='failed' FROM cc_connection c
         WHERE c.id=m.cc_connection_id AND c.provider='waha'
           AND m.cc_sender_id IS NOT NULL AND m.cc_state='pending' AND m.cc_external_id IS NULL
    """)
