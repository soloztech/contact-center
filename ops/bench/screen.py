# License AGPL-3.0-or-later
"""Host observer for traffic.py. Run once per series in a temporary directory.

screen.py 16|18 ACTION_ID reads pin (lab certificate SPKI, base64), ipproxy
and traffic{series}.out. The local clone must be named after the series.
"""
import json
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright


def observe(page, series, action):
    origin = "https://proxy:" + {"16": "8032", "18": "8132"}[series]
    page.goto(origin + "/web/login?db=cc_bench_erp")
    ok = page.evaluate("""async password => {
        const params = {db: "cc_bench_erp", login: "bench", password};
        const r = await fetch("/web/session/authenticate", {method: "POST",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "call", params})});
        return Boolean((await r.json()).result?.uid);
    }""", os.environ["CC_OBSERVER"])
    if not ok:
        raise RuntimeError("Bench login")
    path = "/web#action=" if series == "16" else "/odoo/action-"
    page.goto(origin + path + str(int(action)), timeout=90000)
    page.locator(".cc_card").first.click(timeout=60000)
    page.locator(".cc_thread .cc_message").first.wait_for()
    page.evaluate("""() => {
        window.observed = {};
        new MutationObserver(() => {
            for (const el of document.querySelectorAll(".cc_thread .cc_body")) {
                const m = /^Fixture (R[0-9]+E[0-9]+X[0-3])$/.exec(el.innerText);
                if (m && el.getClientRects().length) window.observed[m[1]] ??= Date.now();
            }
        }).observe(document.querySelector(".cc_thread"), {
            characterData: true, subtree: true, childList: true
        });
    }""")
    page.wait_for_timeout(1500)
    Path(series, "ready.flag").touch(exist_ok=False)
    log = Path(f"traffic{series}.out")
    for _ in range(1800 if os.getenv("CC_PHASE") == "minute" else 720):
        page.wait_for_timeout(500)
        if "CC_FINISHED" in log.read_text():
            page.wait_for_timeout(2500)
            print("CC_DOM", json.dumps(page.evaluate("window.observed")), flush=True)
            return
    raise RuntimeError("Traffic incomplete")


with sync_playwright() as pw:
    browser = pw.chromium.launch(args=[
        "--no-sandbox", "--disable-dev-shm-usage", "--no-proxy-server",
        "--ignore-certificate-errors-spki-list=" + Path("pin").read_text().strip(),
        "--host-resolver-rules=MAP proxy " + Path("ipproxy").read_text().strip() + ", MAP * ~NOTFOUND",
    ])
    page = browser.new_page()
    page.on("pageerror", lambda err: print("Page error", str(err)[:140], flush=True))
    try:
        observe(page, *sys.argv[1:])
    finally:
        browser.close()
