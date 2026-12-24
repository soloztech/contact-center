# License AGPL-3.0-or-later
"""T26. Optional end-to-end checks on the synthetic migration fixtures only.

Use the local server and shell in ops/migration.md. This changes passwords on
three synthetic users. Discard the database immediately after verification.
"""
from hashlib import sha256
from secrets import token_hex

import requests

from odoo import api, release
from odoo.exceptions import AccessError


DB = "cc_test_migration"
ORIGIN = "http://127.0.0.1:8172"
VERSION = release.version_info[0]


def check_access(db, user, aid, warm, digest):
    with db.registry.cursor() as cr:
        file = api.Environment(cr, user.id, {})["ir.attachment"].browse(aid)
        if warm:
            assert sha256(file.sudo().raw).hexdigest() == digest
        try:
            file.check("read")
        except AccessError:
            pass
        else:
            raise AssertionError("Missing explicit file denial")
        # Odoo 18 may reuse a prior privileged read in the same environment.
        # Report this separately. It must not be the controller's only check.
        try:
            exposed = bool(file.read(["raw"])[0]["raw"])
        except AccessError:
            exposed = False
        print("MIG_ORM", VERSION, "warm", warm, "raw_access", exposed, flush=True)
        assert warm or not exposed


def run(db):
    if db.cr.dbname != DB or db["cc.waha.connection"].with_context(active_test=False).search_count([]):
        raise ValueError("Requires the disconnected migration lab")
    db.cr.execute("""
        SELECT h.source, h.target, f.target, f.digest FROM mig_history h
        JOIN mig_file f ON f.source = h.source WHERE h.source IN (1, 2)
        ORDER BY h.source
    """)
    files = db.cr.fetchall()
    if [row[0] for row in files] != [1, 2]:
        raise ValueError("Missing migration fixtures")
    password = token_hex(32)
    users = {login: db["res.users"].search([("login", "=", login)]).ensure_one()
             for login in ("mig_fin", "mig_support", "mig_other")}
    for actor in users.values():
        actor.with_context(no_reset_password=True, tracking_disable=True).password = password
    db.cr.commit()
    for sid, _, aid, digest in files:
        denied = users["mig_other" if sid == 1 else "mig_fin"]
        for warm in (False, True):
            check_access(db, denied, aid, warm, digest)
    for login, user in users.items():
        with requests.Session() as session:
            session.trust_env = False
            auth = session.post(ORIGIN + "/web/session/authenticate", timeout=15, allow_redirects=False,
                                json={"jsonrpc": "2.0", "method": "call", "params": dict(
                                    db=DB, login=login, password=password,
                                )})
            assert auth.json()["result"]["uid"] == user.id
            for sid, mid, aid, digest in files:
                ordinary_access = sid == 1 and login != "mig_other"
                for path, allowed in [
                    (f"/contact-center/media/{mid}/{aid}", login == "mig_fin" or ordinary_access),
                    (f"/web/content/{aid}?download=1", ordinary_access),
                ]:
                    reply = session.get(ORIGIN + path, allow_redirects=False, timeout=20)
                    match = sha256(reply.content).hexdigest() == digest
                    print("MIG_HTTP", VERSION, login, sid, path.split("/")[1], reply.status_code, match)
                    assert match == allowed and reply.status_code in ((200,) if allowed else (403, 404))
    print("MIG_HTTP_OK", VERSION, flush=True)


run(env)
