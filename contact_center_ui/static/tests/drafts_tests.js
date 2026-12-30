/** @odoo-module **/

import { changed, draftRoute } from "@contact_center_ui/drafts";

QUnit.module("Contact Center drafts", () => {
    QUnit.test("only an empty composer adopts the current connection without confirmation", assert => {
        const row = { mode: "live", box: { route_revision: "current" } };
        const data = { route_revision: "old" };
        assert.strictEqual(draftRoute(row, data, "hello"), "old");
        assert.strictEqual(draftRoute(row, {}, "hello"), false);
        assert.strictEqual(draftRoute(row, {}, ""), "current");
        assert.ok(changed({ body: "hello", saved: "hello", routeRevision: "current", savedRoute: "old" }));
    });

    QUnit.test("same text in a private note must replace a public draft", assert => {
        const draft = { body: "texto", saved: "texto", note: false, savedNote: false };
        assert.notOk(changed(draft));
        draft.note = true;
        assert.ok(changed(draft));
        draft.savedNote = true;
        assert.notOk(changed(draft));
    });

    QUnit.test("captions, quoted replies and group mentions are not plain drafts", assert => {
        const empty = { saved: "", body: "texto", note: false };
        for (const extra of [{ file: {} }, { recording: true }, { replyTo: 2 }, { mentions: [1] }]) {
            assert.notOk(changed({ ...empty, ...extra }));
            assert.ok(changed({ ...empty, ...extra, saved: "texto", savedNote: false }));
        }
    });
});
