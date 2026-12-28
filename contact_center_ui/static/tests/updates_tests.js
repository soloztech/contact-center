/** @odoo-module **/

import { columns } from "@contact_center_ui/columns";
import { mergeRefresh, shortcut, unchangedThread } from "@contact_center_ui/updates";

QUnit.module("Contact Center updates", () => {
    QUnit.test("saved widths adapt to the viewport and keep the conversation readable", assert => {
        const saved = Object.freeze({ filters: 300, list: 560, details: 510 });
        for (const width of [961, 1059, 1060, 1349, 1350, 1366, 1920]) {
            const { handles, filters, dock } = columns(width, saved, true);
            assert.strictEqual(dock, width >= 1060);
            assert.strictEqual(filters, !dock || width >= 1350);
            const used = Object.values(handles).reduce((sum, h) => sum + h.value, 0);
            assert.ok(width - used >= 420);
        }
        assert.strictEqual(columns(960, saved, true).tracks, "1fr");
        assert.strictEqual(columns(1920, saved, true).handles.details.value, 510);
        assert.strictEqual(columns(1366, { list: "bad" }, false).handles.list.value, 332);
    });

    QUnit.test("strongest refresh wins even if a page or receipt got there first", assert => {
        for (const a of ["full", "list", "receipt"]) {
            assert.strictEqual(mergeRefresh(null, a), a);
            assert.strictEqual(mergeRefresh(a), a);
            for (const b of ["full", "list", "receipt"]) {
                assert.strictEqual(mergeRefresh(a, b), a === b ? a : "full");
            }
        }
    });

    QUnit.test("reuse history only for the same visible and authorized focus", assert => {
        const old = { id: 1, latest_id: 3, episode_id: 9, preview: "Text", member: true, mode: "live" };
        const rows = [{ id: 3 }];
        assert.ok(unchangedThread(old, { ...old, pinned: true }, rows));
        for (const patch of [{ id: 2 }, { member: false }, { episode_id: 10 }, { mode: "observe" },
            { preview: "Edited" }, { latest_id: 4 }, { blocked: true }]) {
            assert.notOk(unchangedThread(old, { ...old, ...patch }, rows));
        }
        const live = { ...old, box: { provider: "a" }, destination: "same" };
        assert.notOk(unchangedThread(live, { ...live, box: { provider: "b" } }, rows));
        assert.notOk(unchangedThread(old, old, []));
    });

    QUnit.test("navigation never sends, or captures AltGr or composition", assert => {
        const press = { altKey: true, key: "b" };
        assert.strictEqual(shortcut(press), "list");
        for (const change of [{ ctrlKey: true }, { shiftKey: true }, { key: "Enter" },
            { isComposing: true }, { defaultPrevented: true }]) {
            assert.notOk(shortcut({ ...press, ...change }));
        }
    });
});
