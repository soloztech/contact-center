/** @odoo-module **/

import { HistorySearch } from "@contact_center_ui/history_search";

QUnit.module("Contact Center history", hooks => {
    let search, calls, page;
    function hit(id) {
        return { id, date: "2026-01-14 12:34:56", parts: ["A", "amostra", "<script>"] };
    }
    hooks.beforeEach(() => {
        search = Object.create(HistorySearch.prototype);
        search.ticket = 0;
        search.props = { conversation: { id: 7 } };
        search.s = { query: "", term: "", cursors: [false], target: 0, items: [], busy: false };
        calls = [];
        page = { items: [hit(3), hit(2)], next: 2 };
        search.orm = {
            async call(model, method, args) {
                calls.push([method, args]);
                return method === "history_context" ? [hit(args[1])] : page;
            },
        };
    });

    QUnit.test("submit only, paginated literal, context and back", async assert => {
        search.s.query = " ";
        await search.search();
        assert.strictEqual(calls.length, 0);
        search.s.query = "  amostra  ";
        await search.search();
        assert.deepEqual(search.s.ids, [3, 2]);
        assert.strictEqual(search.s.items[0].parts[2], "<script>");
        search.s.query = "a different term is still being typed";
        await search.context(2);
        await search.context(0);
        page = { items: [hit(1)], next: false };
        await search.page(true);
        assert.strictEqual(search.s.next, false);
        await search.page(false);
        assert.deepEqual(calls, [
            ["search_history", [7, "amostra", false]],
            ["history_context", [7, 2, "amostra"]],
            ["search_history", [7, "amostra", false]],
            ["search_history", [7, "amostra", 2]],
            ["search_history", [7, "amostra", false]],
        ]);
    });

    QUnit.test("private favorites, context and removal on the final page", async assert => {
        search.dialog = { el: { showModal() {}, close() {} } };
        search.orm.call = async (model, method, args) => {
            calls.push([method, args]);
            if (method === "set_favorite") return args[2];
            if (method === "history_context") return [hit(args[1])];
            return args[1] ? { items: [{ ...hit(1), favorite: true }], next: false } : page;
        };
        let updated;
        search.props.onFavorite = (...args) => { updated = args; };
        search.s.query = "parte do texto";
        await search.showFavorites(true);
        await search.page(true);
        await search.context(1);
        await search.context(0);
        await search.toggleFavorite(search.s.items[0]);
        assert.deepEqual(updated, [1, false]);
        assert.deepEqual(search.s.ids, [3, 2]);
        assert.deepEqual(search.s.cursors, [false]);
        assert.deepEqual(calls, [
            ["list_favorites", [7, false]], ["list_favorites", [7, 2]],
            ["history_context", [7, 1, false]], ["list_favorites", [7, 2]],
            ["set_favorite", [7, 1, false]], ["list_favorites", [7, false]],
        ]);
        search.showFavorites(false);
        assert.strictEqual(search.s.query, "parte do texto");
        assert.notOk(search.s.favorites);
    });

    QUnit.test("passive reads wait for a favorite write and never reopen a closed dialog", async assert => {
        let resolve, updated;
        search.dialog = { el: { close() {} } };
        search.props.onFavorite = (...args) => { updated = args; };
        search.orm.call = (model, method) => {
            calls.push(method);
            return method === "set_favorite" ? new Promise(done => { resolve = done; }) : page;
        };
        const write = search.toggleFavorite(hit(1));
        await search.load(false);
        await search.load(false);
        assert.ok(search.s.busy);
        assert.deepEqual(calls, ["set_favorite"]);
        resolve(true);
        await write;
        assert.deepEqual(calls, ["set_favorite", "search_history"]);
        assert.deepEqual(updated, [1, true]);
        assert.notOk(search.s.busy);
        const another = search.toggleFavorite(hit(2));
        await search.load(false);
        search.close();
        resolve(true);
        await another;
        assert.deepEqual(updated, [1, true]);
        assert.deepEqual(search.s.items, []);
    });

    QUnit.test("favorite action avoids repeats and forgets unavailable content", async assert => {
        await search.showFavorites(true);
        const row = search.s.items[0];
        let reject;
        search.orm.call = (model, method, args) => {
            calls.push([method, args]);
            return new Promise((resolve, fail) => { reject = fail; });
        };
        const writing = search.toggleFavorite(row);
        await search.toggleFavorite(row);
        reject(new Error("revoked"));
        await writing;
        assert.deepEqual(calls, [["list_favorites", [7, false]], ["set_favorite", [7, 3, true]]]);
        assert.deepEqual(search.s.items, []);
        assert.ok(search.s.error);
        assert.notOk(search.s.busy);
    });

    QUnit.test("direct jump from an alert, then revocation invalidates a delayed result", async assert => {
        search.dialog = { el: { showModal() {}, close() {} } };
        await search.open(8);
        assert.deepEqual(calls, [["history_context", [7, 8, false]]]);
        let resolve;
        search.orm.call = () => new Promise(done => { resolve = done; });
        const delayed = search.load(false);
        search.orm.call = async () => { throw new Error("no access"); };
        await search.load(false);
        resolve([hit(8)]);
        await delayed;
        assert.ok(search.s.error);
        assert.deepEqual(search.s.items, []);
        search.close();
        assert.strictEqual(search.s.target, 0);
    });
});
