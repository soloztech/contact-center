# License AGPL-3.0-or-later
"""T25. Run once via odoo shell --no-http in an isolated cc_bench_outage.
Install contact_center_whatsapp_waha (sync). Drop this DB after use: real commits, real
postcommit callbacks. Signed fixtures only. All provider HTTP is intercepted.
Simulated sender, restarts, history, TTL and file replies. A: retries survive
a 30 min outage. B: queue lost halfway through, history incomplete. C: 6 h
outage exhausts retries for the first 30 min of messages.
Optional: CC_PHASE=interrupt exits this shell with status 91 after the last
admission commit, before the file GET. Restore the dump and filestore to
cc_bench_outage_restored, then run CC_PHASE=resume in a new isolated shell.
Only the restored copy may resume. Do not run either copy as an HTTP server.
"""
import base64
import hashlib
import hmac
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
from random import Random
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests

from psycopg2.errors import SerializationFailure
from odoo import api, fields, release
from odoo.exceptions import UserError

sys.path.insert(0, "/cc/ops")
import relay_policy

OWNER, PEER = "990000000001@c.us", "990000000002@c.us"
ORIGIN = "https://fixture.invalid"
START = 1700000000
PDF = b"%PDF-1.5\nfixture\n%%EOF"


def check(ok, detail):
    if not ok:
        raise AssertionError(detail)


def response(data, status=200):
    result = requests.Response()
    result.status_code = status
    result._content = data if isinstance(data, bytes) else json.dumps(data).encode()
    result._content_consumed = True
    return result


def rejected(db, action):
    try:
        with db.cr.savepoint():
            action()
    except UserError:
        return
    raise AssertionError("Unsafe operation accepted")


def report(**values):
    print("CC_OUTAGE", json.dumps(dict(series=release.version, **values)), flush=True)


def payload(ref, stamp, pdf=False):
    info = dict(Chat=PEER, Sender=PEER, ID=ref, IsGroup=False, IsFromMe=False)
    data = dict(Info=info, Message=dict(conversation=ref), IsReal=True)
    row = {"from": PEER, "fromMe": False, "timestamp": stamp, "body": ref,
           "id": "false_" + PEER + "_" + ref, "_data": data}
    if pdf:
        url = ORIGIN + "/api/files/fixture/" + ref + ".pdf"
        row.update(body="", hasMedia=True, media=dict(url=url))
        data["Message"] = dict(documentMessage=dict(
            mimetype="application/pdf", fileName="test.pdf", fileLength=len(PDF),
            fileSHA256=base64.b64encode(hashlib.sha256(PDF).digest()).decode(),
        ))
    return row


def ingest(conn, row):
    event = dict(session="fixture", engine="GOWS", event="message.any", me=dict(id=OWNER),
                 timestamp=row["timestamp"] * 1000, payload=row)
    raw = json.dumps(event).encode()
    return conn._ingest(raw, {"X-Webhook-Hmac-Algorithm": "sha512",
                             "X-Webhook-Hmac": hmac.digest(b"fixture", raw, "sha512").hex()})


def delivery(stamp, resume, rng):
    # Original + 13 exponential retries; no Retry-After or network costs.
    for retry in range(1, 14):
        if stamp >= resume:
            break
        stamp += 2 ** retry * (1 + .2 * rng.random())
    return stamp if stamp >= resume else None


def outage(db, conn, user, prefix, start, down, step, restart=None):
    rng = Random(20261221)
    rows, pending = {}, []
    for i, offset in enumerate(range(0, 1801, step)):
        ref = prefix + str(i)
        rows[ref] = payload(ref, start + offset, pdf=ref == "B2")
        at = delivery(offset, down, rng)
        # A volatile sender loses every outstanding event at restart.
        if at is not None and (restart is None or offset >= restart):
            pending.append((at, ref))
    pending.sort()
    expected = set(rows)
    messages = db["mail.message"]

    def gaps():
        ids = messages.search([("cc_channel_id.cc_box_id", "=", conn.box_id.id),
                               ("cc_external_id", "=like", prefix + "%")]).mapped("cc_external_id")
        check(len(ids) == len(set(ids)) and set(ids) <= expected, ("unexpected or duplicate", ids))
        return expected - set(ids)

    if pending:
        # Request aborted before commit, followed by a successful retry.
        first = rows[pending[0][1]]
        ingest(conn, first)
        db.cr.rollback()
        check(gaps() == expected, "rolled-back event visible")
        for _, ref in pending:
            ingest(conn, rows[ref])
        db.cr.commit()
        # Lost acknowledgement after commit; deliver the same signed body again.
        ingest(conn, first)
        db.cr.commit()
    before = gaps()
    missing = {"A": set(), "B": {"B" + str(i) for i in range(60)}, "C": expected}[prefix]
    check(before == missing, ("unexpected gaps", before ^ missing))
    # B1 is absent at the provider. The history lists B2 without a download URL.
    history = [dict(r, media={"url": None}) if key == "B2" else r
               for key, r in rows.items() if key != "B1"]
    reads = []

    def window(lo, hi):
        def utc(offset):
            return datetime.fromtimestamp(start + offset, timezone.utc).replace(tzinfo=None)
        return db["cc.waha.recovery"].with_user(user).create(dict(
            connection_id=conn.id, start=utc(lo), stop=utc(hi),
        ))

    def lookup(method, url, **kw):
        check(method.lower() == "get", "non-GET")
        if url == ORIGIN + "/api/sessions/fixture":
            return response(dict(name="fixture", status="WORKING", me=dict(id=OWNER)))
        if prefix == "B":
            chat = PEER.replace("@", "%40")
            if url == ORIGIN + f"/api/fixture/chats/{chat}/messages/false_{chat}_B2?downloadMedia=true":
                reads.append("id")
                return response(relay_policy.dispatch(
                    "fixture", {"owner": OWNER}, "GET", url[len(ORIGIN):], None,
                    lambda name: None, None, None, lambda *a, **kw: rows["B2"], None,
                ))
            if url == ORIGIN + "/api/files/fixture/B2.pdf":
                reads.append("pdf")
                return response(PDF)
        q = parse_qs(urlsplit(url).query)
        check(url.startswith(ORIGIN + "/api/fixture/chats/all/messages?")
              and q["downloadMedia"] == ["false"],
              "unexpected history query")
        lo, hi = (int(q["filter.timestamp." + op][0]) for op in ("gte", "lte"))
        return response([r for r in history if lo <= r["timestamp"] <= hi][:int(q["limit"][0])])

    with patch.object(requests.Session, "request", side_effect=lookup):
        if prefix == "B":
            rejected(db, window(0, 1800).action_preview)  # >=100 rows
        for lo, hi in ((900, 1800), (0, 900)):
            wiz = window(lo, hi)
            wiz.action_preview()
            if prefix == "C" and lo == 900:
                with patch.object(requests.Session, "request", side_effect=requests.Timeout):
                    rejected(db, wiz.action_apply)
                check(gaps() == before, "partial import on timeout")
            wiz.action_apply()
            check(not reads, "media before commit")
            db.cr.commit()
        if prefix == "B":
            db.invalidate_all()
            msg = messages.search([("cc_external_id", "=", "B2")])
            check(msg.cc_media_state == "ready", "missing PDF")
            file = msg._cc_file()
            check(file.raw == PDF and not file.public and not file.access_token, "unsafe PDF")
            ingest(conn, rows["B2"])
            wiz.action_preview()
            wiz.action_apply()
            db.cr.commit()
            db.invalidate_all()
            check(reads == ["id", "pdf"] and msg.attachment_ids == file
                  and file.raw == PDF, "repeated capture or changed file")
    after = gaps()
    check(after == (expected & {"B1"}), ("unexplained loss", after))
    if before - after:
        ingest(conn, rows[min(before - after)])  # live event after assisted recovery
        db.cr.commit()
        check(gaps() == after, "late duplicate")
    report(scenario=prefix, down_s=down, restart_s=restart, total=len(rows), live=len(pending),
           last_after_resume_s=round(pending[-1][0] - down, 2) if pending else None,
           missing_before=sorted(before), missing_after=sorted(after), duplicates=0,
           verified_pdfs=reads.count("pdf"))

    if prefix == "B":
        # A later provider snapshot finally contains B1. The old preview
        # must not silently authorize the new row. No polling or second PDF.
        with patch.object(requests.Session, "request", side_effect=lookup):
            wiz.action_preview()
            history.insert(1, rows["B1"])
            rejected(db, wiz.action_apply)
            check(gaps() == {"B1"}, "stale preview imported a new row")
            wiz.action_preview()
            wiz.action_apply()
            db.cr.commit()
            check(not gaps(), "missing after provider recovery")
            ingest(conn, rows["B1"])
            db.cr.commit()
            check(not gaps() and reads == ["id", "pdf"], "duplicate or repeated download")
        report(scenario="B-late", stale_preview_rejected=True, recovered=len(expected),
               duplicates=0, additional_downloads=0)


def retry_lookup(db, conn, user):
    stamp = START + 91000
    row = payload("LOOKUP", stamp, pdf=True)
    calls = []

    def request(method, url, **kw):
        check(method.lower() == "get", "non-GET")
        if url == ORIGIN + "/api/sessions/fixture":
            return response(dict(name="fixture", status="WORKING", me=dict(id=OWNER)))
        if url.startswith(ORIGIN + "/api/fixture/chats/all/messages?"):
            return response([dict(row, media={"url": None})])
        if url == ORIGIN + "/api/files/fixture/LOOKUP.pdf":
            calls.append("bytes")
            return response(PDF)
        check(url.endswith("/messages/false_990000000002%40c.us_LOOKUP?downloadMedia=true"), "unexpected GET")
        calls.append("detail")
        return response(None, 503) if len(calls) == 1 else response(row)

    when = datetime.fromtimestamp(stamp, timezone.utc).replace(tzinfo=None)
    with patch.object(requests.Session, "request", side_effect=request):
        wiz = db["cc.waha.recovery"].with_user(user).create(dict(
            connection_id=conn.id, start=when, stop=when,
        ))
        wiz.action_preview()
        wiz.action_apply()
        db.cr.commit()
        db.invalidate_all()
        msg = db["mail.message"].search([("cc_external_id", "=", "LOOKUP")]).ensure_one()
        check(msg.cc_media_state == "failed" and calls == ["detail"], "automatic retry")
        registry, uid, mid = db.registry, user.id, msg.id
        check(len(db["cc.waha.work"]._capture_retries(msg)) == 1, "missing retry")
        db.cr.rollback()
        gate = Barrier(2, timeout=25)

        def retry(_):
            for attempt in (0, 1):
                try:
                    with registry.cursor() as cr:
                        record = api.Environment(cr, uid, {})["mail.message"].browse(mid)
                        if not attempt:
                            cr.execute("SELECT id FROM mail_message WHERE id=%s", [mid])
                            gate.wait()
                        record.action_cc_retry_capture()
                    return True
                except SerializationFailure:
                    if attempt:
                        raise
                except UserError:
                    return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            check(sum(pool.map(retry, range(2))) == 1, "nonexclusive retry")
        db.cr.rollback()
        rejected(db, msg.with_user(user).action_cc_retry_capture)
        file = msg._cc_file()
        check(calls == ["detail", "detail", "bytes"] and msg.attachment_ids == file
              and file.raw == PDF and not file.public and not file.access_token, "manual retry")
    report(lookup_503=1, concurrent_attempts=2, manual_retry=1, verified_retry_pdf=1)


def delayed_media(db, conn, user, kind, filename, mime):
    """History contains no media URL. The file service comes back just before expiry."""
    raw = (Path("/cc/contact_center_whatsapp_waha/tests/fixtures") / filename).read_bytes()
    ref = kind.upper()
    row = payload(ref, START + (92000 if kind == "voice" else 92001))
    file_url = ORIGIN + "/api/files/fixture/" + ref + ".bin"
    row.update(body="", hasMedia=True, media={"url": file_url})
    node = dict(mimetype=mime, fileLength=len(raw), fileName=filename,
                fileSHA256=base64.b64encode(hashlib.sha256(raw).digest()).decode())
    if kind == "voice":
        node["ptt"] = True
    row["_data"]["Message"] = {"audioMessage" if kind == "voice" else "videoMessage": node}
    chat = PEER.replace("@", "%40")
    detail = f"/api/fixture/chats/{chat}/messages/false_{chat}_{ref}?downloadMedia=true"
    calls = []

    def request(method, url, **kw):
        check(method.upper() == "GET", "non-GET")
        if url == ORIGIN + "/api/sessions/fixture":
            return response(dict(name="fixture", status="WORKING", me=dict(id=OWNER)))
        if url.startswith(ORIGIN + "/api/fixture/chats/all/messages?"):
            check(parse_qs(urlsplit(url).query)["downloadMedia"] == ["false"], "bulk download")
            return response([dict(row, media={"url": None})])
        if url == ORIGIN + detail:
            calls.append("detail")
            return response(relay_policy.dispatch(
                "fixture", {"owner": OWNER}, "GET", detail, None,
                lambda name: None, None, None, lambda *a, **kw: row, None,
            ))
        check(url == file_url and kw.get("allow_redirects") is False, "unexpected file request")
        calls.append("file")
        return response(None, 503) if calls.count("file") == 1 else response(raw)

    when = datetime.fromtimestamp(row["timestamp"], timezone.utc).replace(tzinfo=None)
    with patch.object(requests.Session, "request", side_effect=request):
        wiz = db["cc.waha.recovery"].with_user(user).create(dict(
            connection_id=conn.id, start=when, stop=when,
        ))
        wiz.action_preview()
        wiz.action_apply()
        check(not calls, "download before admission")
        db.cr.commit()
        db.invalidate_all()
        msg = db["mail.message"].search([("cc_external_id", "=", ref)]).ensure_one()
        check(msg.cc_media_state == "failed" and not msg.attachment_ids
              and calls == ["detail", "file"], "503 should leave an explicit failure")
        ticket = db["cc.waha.work"]._capture_retries(msg)[msg.id]
        retry = msg.with_user(user).action_cc_retry_capture
        delay = timedelta(days=1, seconds=-1)
        with patch.object(fields.Datetime, "now", return_value=ticket.create_date + delay):
            retry()
            db.cr.commit()
        db.invalidate_all()
        file = msg._cc_file()
        check(msg.cc_media_state == "ready" and msg.cc_media_kind == kind
              and file.raw == raw and file.mimetype == mime.split(";")[0]
              and not file.public and not file.access_token, "late capture missing or unsafe")
        rejected(db, retry)
        check(ingest(conn, row) == msg, "duplicate after recovery")
        db.cr.commit()
        db.invalidate_all()
        check(not ticket.exists() and msg.attachment_ids == file
              and calls == ["detail", "file"] * 2, "repeat download or stale ticket")
    report(media=kind, file_503=1, retry_after_s=int(delay.total_seconds()),
           verified_private_bytes=len(raw), downloads=calls.count("file"))


def expired_media(db, conn, user):
    work = db["cc.waha.work"]
    calls = []

    def download(method, url, **kw):
        check(method.lower() == "get", "non-GET")
        if url == ORIGIN + "/api/sessions/fixture":
            return response(dict(name="fixture", status="WORKING", me=dict(id=OWNER)))
        check(url.startswith(ORIGIN + "/api/files/fixture/"), "non-file")
        calls.append(url.rsplit("/", 1)[1])
        if len(calls) in (1, 3):
            raise requests.Timeout()
        return response(None, 410)

    with patch.object(requests.Session, "request", side_effect=download):
        for ref in ("RETRY", "TTL"):
            row = payload(ref, START + 90000, pdf=True)
            msg = ingest(conn, row)
            db.cr.commit()
            db.invalidate_all()
            check(msg.cc_media_state == "failed", "timeout must be visible")
            ticket = work._capture_retries(msg)[msg.id]
            retry = msg.with_user(user).action_cc_retry_capture
            if ref == "RETRY":
                retry()
                db.cr.commit()
                db.invalidate_all()
                check(msg.cc_media_state == "expired", "410 must be final")
                ingest(conn, row)
                db.cr.commit()
                rejected(db, retry)
            else:
                expired = ticket.create_date + timedelta(days=1, seconds=1)
                with patch.object(fields.Datetime, "now", return_value=expired):
                    rejected(db, retry)
                    work._expire_inputs()
            db.cr.commit()
            check(not ticket.exists() and not msg.attachment_ids, "stale retry or attachment")
    check(not work.search_count([]), "unresolved ticket")
    check(calls == ["RETRY.pdf", "RETRY.pdf", "TTL.pdf"], calls)
    report(media_timeout=2, retry_http_410=1, ticket_expired=1, downloads=len(calls))


def resume(db, conn, user):
    """Reconcile a backup made between admission and the first media callback."""
    rows = db["mail.message"].search([
        ("cc_channel_id.cc_box_id", "=", conn.box_id.id), ("cc_external_id", "!=", False),
    ])
    refs = {m.cc_external_id: m for m in rows}
    expected = {prefix + str(i) for prefix, n in (("A", 31), ("B", 121), ("C", 31)) for i in range(n)}
    expected.update(("LOOKUP", "VOICE", "VIDEO", "RETRY", "TTL", "INTERRUPTED"))
    check(len(rows) == len(expected) and set(refs) == expected, "missing or duplicate after restart")
    texts = expected - {"B2", "LOOKUP", "VOICE", "VIDEO", "RETRY", "TTL", "INTERRUPTED"}
    check(all(refs[ref]._cc_text() == ref for ref in texts), "restored text differs")
    fixtures = Path("/cc/contact_center_whatsapp_waha/tests/fixtures")
    for ref, raw in (("B2", PDF), ("LOOKUP", PDF), ("VOICE", (fixtures / "voice.ogg").read_bytes()),
                     ("VIDEO", (fixtures / "clip.mp4").read_bytes())):
        file = refs[ref]._cc_file()
        check(file.raw == raw and not file.public and not file.access_token, "unsafe or missing restored file")
    calls = []

    def lookup(method, url, **kw):
        check(method.upper() == "GET", "unexpected outbound action")
        if url == ORIGIN + "/api/sessions/fixture":
            return response(dict(name="fixture", status="WORKING", me=dict(id=OWNER)))
        check(url == ORIGIN + "/api/files/fixture/INTERRUPTED.pdf", "unexpected file")
        calls.append(url)
        return response(PDF)

    msg = refs["INTERRUPTED"]
    event = payload("INTERRUPTED", START + 93000, pdf=True)
    work = db["cc.waha.work"]
    ticket = work.search([]).ensure_one()
    check(msg.cc_media_state == "pending" and not msg.attachment_ids
          and ticket.target_id == msg.id and ticket.operation == "capture_retry", "missing interrupted GET")
    check(ingest(conn, event) == msg, "duplicate on replay")
    db.cr.commit()
    retry = msg.with_user(user).action_cc_retry_capture
    with patch.object(fields.Datetime, "now", return_value=ticket.create_date + timedelta(hours=1)), \
            patch.object(requests.Session, "request", side_effect=lookup):
        retry()
        db.cr.rollback()
        check(not calls and ticket.exists(), "rollback consumed retry")
        retry()
        db.cr.commit()
        db.invalidate_all()
        rejected(db, retry)
        check(ingest(conn, event) == msg, "duplicate after retry")
        db.cr.commit()
    db.invalidate_all()
    file = msg._cc_file()
    check(msg.cc_media_state == "ready" and msg.attachment_ids == file and file.raw == PDF
          and not file.public and not file.access_token and len(calls) == 1
          and not work.search_count([]), "interrupted GET not reconciled")
    report(scenario="restart", messages=len(rows), verified_texts=len(texts), duplicates=0, restored_private_files=4,
           recovered_private_files=1, downloads=len(calls), outstanding=0)


def fixture(db, phase):
    if phase == "resume":
        check(db.cr.dbname == "cc_bench_outage_restored", "offline restore only")
        conn = db["cc.waha.connection"].search([]).ensure_one()
        user = conn.box_id.user_ids.ensure_one()
        check(conn.owner == OWNER and conn.session == "fixture" and conn.server_id.url == ORIGIN
              and not conn.allow_send and user.login == "outage", "wrong fixture")
        return conn, user
    check(db.cr.dbname == "cc_bench_outage" and
          not db["cc.inbox"].with_context(active_test=False).search_count([]), "fresh lab DB only")
    groups = ["base.group_system", "contact_center.group_agent", "contact_center.group_manager"]
    user = db["res.users"].with_context(no_reset_password=True).create(dict(
        name="Outage", login="outage", groups_id=[(6, 0, [db.ref(g).id for g in groups])],
    ))
    box = db["cc.inbox"].create(dict(name="Fixture", user_ids=[(4, user.id)]))
    server = db["cc.server"].create(dict(provider="waha", name="Fake", url=ORIGIN))
    conn = db["cc.waha.connection"].create(dict(
        owner=OWNER, session="fixture", server_id=server.id, box_id=box.id, enabled=True,
    ))
    db.cr.commit()
    return conn, user


def main(db):
    phase = os.environ.get("CC_PHASE")
    conn, user = fixture(db, phase)
    fake = {conn.origin_ref: ORIGIN, conn.api_ref: "fixture", conn.secret_ref: "fixture"}
    with patch.dict(os.environ, fake):
        if phase == "resume":
            return resume(db, conn, user)
        outage(db, conn, user, "A", START, 1800, 60)
        outage(db, conn, user, "B", START + 3600, 1800, 15, restart=900)
        outage(db, conn, user, "C", START + 7200, 21600, 60)
        retry_lookup(db, conn, user)
        delayed_media(db, conn, user, "voice", "voice.ogg", "audio/ogg; codecs=opus")
        delayed_media(db, conn, user, "video", "clip.mp4", "video/mp4")
        expired_media(db, conn, user)
        if phase == "interrupt":
            # The database commit has finished. Stop this test process
            # before any notification or capture callback can run.
            db.cr.postcommit.add(lambda: sys.exit(91))
            ingest(conn, payload("INTERRUPTED", START + 93000, pdf=True))
            db.cr.commit()
            raise AssertionError("Expected postcommit interruption")


with patch.object(requests.Session, "request", side_effect=AssertionError("Network disabled")):
    main(env)
