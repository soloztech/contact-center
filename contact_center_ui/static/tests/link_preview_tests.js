/** @odoo-module **/

import { composerLink, previewRequest, previewTarget } from "@contact_center_ui/link_preview";

QUnit.module("Contact Center link previews", () => {
    const url = "https://example.com/noticia";
    const target = { key: "one", args: [7, "pn:123", url, "fixture", "rev1"] };

    QUnit.test("local previews depend on text, independently of the outgoing format", assert => {
        const c = { member: true, mode: "live", destination: "opaque", box: { capabilities: ["text"] } };
        const draft = { body: "Veja " + url };
        const link = () => composerLink(c, draft, d => d.mentioned);
        assert.deepEqual(link(), { url, host: "example.com", native: false, card: false });
        c.box.capabilities.push("native_preview");
        assert.ok(link().native);
        c.box.capabilities = ["text", "link_card"];
        assert.ok(link().card);
        c.link_card_available = false;
        assert.ok(link() && !link().card);
        for (const name of ["note", "recording", "file", "replyTo", "mentioned"]) {
            draft[name] = true;
            assert.notOk(link());
            draft[name] = false;
        }
        draft.noPreview = url;
        assert.notOk(link());
        draft.noPreview = null;
        draft.routeRevision = "old";
        c.box.route_revision = "new";
        assert.notOk(link());
        draft.routeRevision = "new";
        assert.ok(link());
        c.blocked = true;
        assert.notOk(link());
        c.blocked = false;
        c.box.capabilities = ["link"];
        assert.notOk(link());
    });

    QUnit.test("scope includes the conversation, episode, provider, destination and URL", assert => {
        const current = { id: 7, episode_id: 8, member: true, destination: "pn:123", box: { provider: "fixture", route_revision: "rev1" } };
        const inbox = { state: { current }, linkPreview: { url } };
        const first = previewTarget(inbox);
        assert.deepEqual(first.args, target.args);
        for (const change of [{ id: 8 }, { episode_id: 9 }, { destination: "pn:321" }, { box: { provider: "other", route_revision: "rev1" } },
            { box: { provider: "fixture", route_revision: "rev2" } }]) {
            inbox.state.current = { ...current, ...change };
            assert.notStrictEqual(previewTarget(inbox).key, first.key);
        }
        inbox.state.current = { ...current, member: false };
        assert.strictEqual(previewTarget(inbox), null);
        inbox.state.current = current;
        inbox.linkPreview = null;
        assert.strictEqual(previewTarget(inbox), null);
    });

    QUnit.test("fast send shares a request and freezes the card for retries", async assert => {
        const card = { url, title: "Notícia", description: "Texto", image: false };
        const calls = [], updates = [];
        const orm = { call: async (...args) => { calls.push(args); return card; } };
        const request = previewRequest(orm, target, c => updates.push(c));
        const first = request.load();
        assert.strictEqual(request.load(), first);
        assert.strictEqual(await first, card);
        assert.strictEqual(await request.load(), card);
        assert.deepEqual(calls, [["cc.inbox", "preview_link", target.args]]);
        assert.deepEqual(updates, [card]);
    });

    QUnit.test("discard late responses, mismatched links and unavailable pages", async assert => {
        const updates = [];
        const request = previewRequest({ call: async () => ({ url }) }, target, c => updates.push(c));
        const first = request.load();
        request.cancel();
        await first;
        assert.deepEqual(updates, []);
        for (const call of [async () => ({ url: url + "/outro" }), async () => { throw Error(); }, async () => false]) {
            const missing = previewRequest({ call }, target, c => updates.push(c));
            assert.strictEqual(await missing.load(), null);
        }
        assert.deepEqual(updates, [null, null, null]);
    });
});
