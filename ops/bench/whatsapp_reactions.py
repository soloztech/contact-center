# License AGPL-3.0-or-later
"""Run via Odoo shell in a fresh, disposable cc_bench_whatsapp database without egress.
Commits synthetic records. All provider HTTP is replaced by in-process responses.
"""
import json
import os
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import requests

from odoo.tests.common import new_test_user


def run(env):
    if env.cr.dbname != "cc_bench_whatsapp" or env["cc.inbox"].sudo().search_count([]):
        raise RuntimeError("Fresh dedicated database required")
    agent = new_test_user(env, login="wa_probe", groups="contact_center.group_agent")
    panel = env["cc.inbox"].with_user(agent)
    peer = "pn:990000000099"
    jid = peer[3:] + "@s.whatsapp.net"
    for provider, owner in (("wuzapi", "990000000011"), ("evolution", "990000000012")):
        server = env["cc.server"].sudo().create(
            dict(provider=provider, name="Mock", url="https://example.invalid")
        )
        wuz = provider == "wuzapi"
        instance = "1" if wuz else str(uuid4())
        box = env["cc.inbox"].sudo().create(dict(name=provider, user_ids=[(4, agent.id)]))
        conn = env["cc.%s.connection" % provider].sudo().create(dict(
            box_id=box.id, server_id=server.id, owner=owner, session=provider,
            instance_id=instance, enabled=True, allow_send=True,
        ))
        for field, value in (("URL", server.url), ("API_KEY", "fixture")):
            os.environ[f"CC_{provider.upper()}_{field}_{conn.route_id.upper()}"] = value
        msg = conn._event(dict(action="message", peer=peer, direction="in", ref="SAMPLE", text="Test", name="Visitor"))
        cid, mid, uid = msg.cc_channel_id.id, msg.id, agent.id
        panel.perform(cid, "join")
        env.cr.commit()
        posts = []

        def request(method, url, **kwargs):
            assert url.startswith("https://example.invalid/") and not kwargs["allow_redirects"]
            path = url[len("https://example.invalid"):]
            if method == "GET":
                if wuz and path == "/session/status":
                    result = dict(success=True, data=dict(id=instance, connected=True, loggedIn=True,
                                                          name=provider, jid=owner + "@s.whatsapp.net"))
                elif path == "/instance/connectionState/evolution":
                    result = dict(instance=dict(instanceName=provider, state="open"))
                else:
                    assert path == "/instance/fetchInstances?instanceName=evolution"
                    result = [dict(id=instance, name=provider, ownerJid=owner + "@s.whatsapp.net",
                                   integration="WHATSAPP-BAILEYS", connectionStatus="open")]
            else:
                posts.append(path)
                assert method == "POST"
                assert path == ("/chat/react" if wuz else "/message/sendReaction/evolution")
                with env.registry.cursor() as cr:
                    cr.execute("""SELECT state FROM cc_whatsapp_reaction
                                   WHERE message_id=%s AND user_id=%s AND request_key=%s""", [mid, uid, key])
                    assert cr.fetchall() == [("unknown",)]
                if len(posts) == 2:
                    raise requests.Timeout()
                if wuz:
                    result = dict(success=True, data=dict(Id="SAMPLE", Timestamp=1730000000))
                else:
                    reaction = dict(key=dict(id="SAMPLE", remoteJid=jid, fromMe=False),
                                    text="👍", senderTimestampMs=1730000000000)
                    result = dict(instanceId=instance, key=dict(id="NEW", remoteJid=jid, fromMe=True),
                                  message=dict(reactionMessage=reaction))
            encoded = json.dumps(result).encode()
            return nullcontext(SimpleNamespace(status_code=200, iter_content=lambda _: [encoded]))

        with patch.object(requests.Session, "request", side_effect=request):
            for index, emoji in enumerate(("👍", "")):
                key = uuid4().hex
                args = [cid, mid, "react", emoji, key, None, provider, conn.generation]
                panel.message_action(*args)
                env.cr.rollback()
                assert len(posts) == index
                panel.message_action(*args)
                panel.message_action(*args)
                env.cr.commit()
                env.invalidate_all()
                assert len(posts) == index + 1
                assert panel.message_action(*args) == ("unknown" if index else "confirmed")
                env.cr.commit()
                assert len(posts) == index + 1
            print("CC_REACT_OK", provider, "confirmed=1 timeout=1 repeats=0", flush=True)


with patch.dict(os.environ), patch.object(requests.Session, "request", side_effect=AssertionError("No HTTP")):
    os.environ.pop("CC_SENDERS", None)
    run(env)
