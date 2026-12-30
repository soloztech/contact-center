/** @odoo-module **/

import { registry } from "@web/core/registry";
import { GroupDirectory } from "@contact_center_ui/group_tools";
import { available, criteria, describe } from "@contact_center_ui/filters";

QUnit.module("Contact Center filters", hooks => {
    let panel, state, initial, reads;
    hooks.beforeEach(() => {
        initial = {
            view: "mine", box: 3, tags: [1, 2], start: "2026-12-19", end: "",
            due: true, unread: false, kind: "direct", query: "Alice",
        };
        const Inbox = registry.category("actions").get("contact_center_ui.inbox");
        panel = Object.create(Inbox.prototype);
        state = panel.state = { filter: { ...initial }, previous: null };
        reads = [];
        panel.requestPage = (offset, delay) => reads.push([offset, delay]);
    });

    QUnit.test("expand, switch archives and restore with the latest query", assert => {
        panel.searchAcross("all");
        assert.strictEqual(state.filter.query, "Alice");
        assert.strictEqual(state.filter.box, 0);
        assert.deepEqual(state.filter.tags, []);
        panel.searchAcross("archived");
        assert.strictEqual(state.filter.view, "archived");
        panel.filterBy({ query: "Joana" });
        panel.useCriteria(state.previous);
        assert.deepEqual(state.filter, { ...initial, query: "Joana" });
        assert.strictEqual(state.previous, null);
        assert.deepEqual(reads, [[0, 0], [0, 0], [0, 250], [0, 0]]);
    });

    QUnit.test("clearing the term restores the original scope, a new selection supersedes it", assert => {
        panel.searchAcross("archived");
        panel.filterBy({ query: "" });
        assert.deepEqual(state.filter, { ...initial, query: "" });
        panel.filterBy({ query: "Aurora" });
        panel.searchAcross("all");
        panel.filterBy({ box: 7 });
        assert.strictEqual(state.previous, null);
        assert.strictEqual(state.filter.box, 7);
        assert.strictEqual(state.filter.query, "Aurora");
    });

    QUnit.test("agent is an alternative to Mine and survives broad search", assert => {
        state.me = 2;
        state.agents = [{ id: 2, name: "Ana" }, { id: 4, name: "Bruno" }, { id: 7, name: "Caio" }];
        state.boxes = [{ id: 3, name: "Azul", user_ids: [2, 4] }, { id: 5, user_ids: [2, 7] }];
        state.labels = [{ id: 1 }, { id: 2 }];
        assert.deepEqual(panel.filterAgents.map(a => a.id), [4]);
        panel.selectAgent({ target: { value: "4" } });
        const saved = criteria(state.filter);
        assert.strictEqual(saved.view, "agent");
        assert.strictEqual(saved.agent, 4);
        assert.notOk("query" in saved);
        assert.ok(describe(saved, [], state).includes("Bruno"));
        panel.searchAcross("all");
        assert.notOk("agent" in state.filter);
        panel.filterBy({ query: "New" });
        panel.useCriteria(state.previous);
        assert.deepEqual(state.filter, { ...saved, query: "New" });
        panel.filterBy({ box: 5 });
        assert.notOk(available(state.filter, state));
        assert.notOk(describe(state.filter, [], state).includes("Bruno"));
        panel.selectAgent({ target: { value: "2" } });
        assert.strictEqual(state.filter.view, "mine");
        assert.notOk("agent" in state.filter);
        panel.useCriteria(saved);
        panel.filterBy({ view: "queue" });
        assert.notOk("agent" in state.filter);
        panel.useCriteria(saved);
        panel.selectAgent({ target: { value: "0" } });
        assert.strictEqual(state.filter.view, "all");
        assert.notOk("agent" in state.filter);
    });

    QUnit.test("snoozed is a separate personal scope and restores after broad search", async assert => {
        panel.filterBy({ view: "snoozed", tags: [] });
        const saved = criteria(state.filter);
        assert.strictEqual(saved.view, "snoozed");
        panel.searchAcross("all");
        panel.useCriteria(state.previous);
        assert.strictEqual(state.filter.view, "snoozed");
        Object.assign(state, { page: { offset: 0 }, drafts: {}, movements: 4 });
        const group = { id: 4, box_id: 3, tag_ids: [], member_ids: [2], name: "Room",
            kind: "group", snoozed_until: "2026-12-23 12:00:00" };
        panel.orm = { call: async () => ({
            me: 2, agents: [], labels: [], boxes: [{ id: 3 }], conversations: [group], next_wake: 0,
        }) };
        const row = await panel.loadPanel(4);
        assert.deepEqual(row.views, ["snoozed"]);
        assert.ok(row.wake);
        assert.strictEqual(state.movements, 4);
        group.snoozed_until = false;
        assert.deepEqual((await panel.loadPanel(4)).views, ["all", "mine"]);
        await panel.loadPanel();
        assert.strictEqual(state.movements, 0);
    });

    QUnit.test("priority change carries the previous value and current episode", assert => {
        const row = { id: 7, episode_id: 19, priority: "high" };
        const select = { value: "urgent" };
        panel.refresh = (...args) => reads.push(args);
        panel.setPriority(row, select);
        assert.strictEqual(select.value, "high");
        panel.setPriority(row, select);
        assert.deepEqual(reads, [[7, "set_priority", [19, "urgent", "high"]]]);
    });

    QUnit.test("criteria are private, dated and require all selected references", assert => {
        const f = criteria({ ...initial, channel_id: 7 });
        assert.notOk("query" in f);
        assert.notOk("channel_id" in f);
        assert.notStrictEqual(f.tags, initial.tags);
        const scope = { boxes: [{ id: 3, name: "Azul" }], labels: [{ id: 1 }, { id: 2 }] };
        assert.ok(available(f, scope));
        assert.ok(describe(f, [{ id: "mine", name: "Minhas" }], scope).includes("19/12/2026"));
        assert.notOk(available(f, { ...scope, boxes: [] }));
        assert.notOk(available(f, { ...scope, labels: [{ id: 1 }] }));
    });
});

QUnit.module("Contact Center group access", () => {
    QUnit.test("saved choices remain distinct from effective intake and filter locally", assert => {
        const dialog = Object.create(GroupDirectory.prototype);
        const rows = [
            { name: "Ação", configured: "auto", mode: "receive" },
            { name: "Plantão", configured: "off", mode: "receive" },
            { name: "Externo", configured: "receive", mode: "receive" },
            { name: "Equipe", configured: "reply", mode: "reply" },
        ];
        dialog.s = { page: { rows }, filter: "all", query: "acao" };
        assert.deepEqual(dialog.rows, [rows[0]]);
        dialog.s.query = "";
        for (const [filter, expected] of [["allowed", rows.slice(2)], ["off", [rows[1]]], ["auto", [rows[0]]]]) {
            dialog.s.filter = filter;
            assert.deepEqual(dialog.rows, expected);
        }
    });

    QUnit.test("group confirmation carries the current inbox, policy and saved mode once", async assert => {
        const dialog = Object.create(GroupDirectory.prototype);
        const row = { key: "one", name: "Team", configured: "auto", mode: "receive" };
        const calls = [];
        let changes = 0;
        dialog.props = { channelId: 7, changed: () => changes++ };
        dialog.s = { boxId: 2, offset: 0, page: { policy: "except" }, pending: { row, mode: { id: "off" } } };
        dialog.orm = { call: async (...args) => {
            calls.push(args);
            return { ...row, configured: "off", mode: "off" };
        } };
        await Promise.all([dialog.save(), dialog.save()]);
        assert.deepEqual(calls, [["cc.inbox", "set_group_access", [2, "one", "off", "except", "auto", 0, 7]]]);
        assert.strictEqual(changes, 1);
        assert.strictEqual(row.configured, "off");
        assert.strictEqual(dialog.s.pending, null);
    });
});
