/** @odoo-module **/

import { Movements, alertChanges, alertPreferences, mentionToken, nextAlert, notePayload } from "@contact_center_ui/followup";

QUnit.module("Contact Center followup", () => {
    QUnit.test("only standalone mention tokens offer colleagues", assert => {
        assert.strictEqual(mentionToken("a@example.com"), "");
        assert.strictEqual(mentionToken("Olá @"), "@");
        assert.strictEqual(mentionToken("Olá @João"), "@João");
        assert.strictEqual(mentionToken("@João, bom dia"), "");
    });

    QUnit.test("an explicit choice makes the note structured", assert => {
        assert.strictEqual(notePayload({}, "@A"), "@A");
        const draft = { noteUsers: [4] };
        const data = notePayload(draft, "Nota");
        draft.noteUsers.push(5);
        assert.deepEqual(data, { text: "Nota", users: [4] });
    });

    QUnit.test("sound requires an explicit opt-in in the current browser", assert => {
        const defaults = { visual: true, sound: false };
        assert.deepEqual(alertPreferences(null), defaults);
        assert.deepEqual(alertPreferences("broken"), defaults);
        assert.deepEqual(alertPreferences('{"sound":"true"}'), defaults);
        assert.deepEqual(alertPreferences('{"sound":true,"visual":false}'), { visual: false, sound: true });
    });

    QUnit.test("only fresh assignments should be announced", assert => {
        const old = { id: 1, assignment: { kind: "invite", token: "a" } };
        const updated = { id: 1, assignment: { kind: "transfer", token: "b" } };
        assert.deepEqual(alertChanges([], [old]).notices, ["invite"]);
        assert.deepEqual(alertChanges([old], [{ ...old }]).notices, []);
        assert.deepEqual(alertChanges([old], [updated]).notices, ["transfer"]);
        assert.deepEqual(alertChanges([updated], []).notices, []);
        const returned = { id: 2, assignment: { kind: "return", token: "c" } };
        assert.deepEqual(alertChanges([old], [old, returned]).notices, ["return"]);
    });

    QUnit.test("a reminder refreshes panel filters only on entry and departure", assert => {
        const next = { id: 1, when: "today", delay: 10 };
        const due = { ...next, delay: -1 };
        assert.deepEqual(alertChanges([], [next]), { notices: [], remindersChanged: true });
        assert.deepEqual(alertChanges([next], [due]), { notices: ["due"], remindersChanged: false });
        assert.deepEqual(alertChanges([due], [due]), { notices: [], remindersChanged: false });
        assert.deepEqual(alertChanges([due], [{ ...due, mention: 42 }]).notices, ["mention"]);
        assert.deepEqual(alertChanges([due], []), { notices: [], remindersChanged: true });
    });

    QUnit.test("movements load on demand by cursor and vanish on a denied read", async assert => {
        const view = Object.create(Movements.prototype);
        const calls = [];
        view.props = { channelId: 9 };
        view.s = { rows: [] };
        view.orm = { call: async (...args) => {
            calls.push(args);
            if (calls.length > 1) throw new Error("Denied");
            return { rows: [{ id: 42, date: "2026-12-22 12:00:00", actor: "Ana", action: "join" }], more: true };
        } };
        await Promise.all([view.load(), view.load()]);
        assert.deepEqual(calls, [["cc.inbox", "get_movements", [9, false]]]);
        assert.strictEqual(view.s.rows[0].id, 42);
        assert.ok(view.s.more);
        await view.load();
        assert.deepEqual(calls[1], ["cc.inbox", "get_movements", [9, 42]]);
        assert.ok(view.s.error);
        assert.deepEqual(view.s.rows, []);
        assert.notOk(view.s.more);
    });

    QUnit.test("one timer targets only the next future return", assert => {
        const items = [{ when: "past", delay: -30 }, { when: false, delay: false }];
        assert.strictEqual(nextAlert(items), 0);
        assert.strictEqual(nextAlert([...items, { when: "later", delay: 70 }, { when: "soon", delay: 14 }]), 14);
    });
});
