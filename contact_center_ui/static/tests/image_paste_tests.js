/** @odoo-module **/

import { App, Component, useState, xml } from "@odoo/owl";
import { useImagePaste } from "@contact_center_ui/image_paste";

QUnit.module("Contact Center clipboard", hooks => {
    let app, inbox, draft, picker, image;

    class Composer extends Component {
        setup() {
            this.state = useState({
                current: { id: 1, member: true, mode: "live", destination: "test", box: { capabilities: ["image"] } },
                drafts: { 1: { body: "Olá!", mode: "live", replyTo: 7 } },
            });
            this.notification = { add: () => this.warned = true };
            this.quick = { close: () => this.closed = true };
            this.picker = useImagePaste(this);
        }
    }
    Composer.template = xml`<div><dialog t-if="picker.state.replacement" t-ref="replaceImage"/></div>`;
    Composer.props = {};

    hooks.beforeEach(async () => {
        const canvas = document.createElement("canvas");
        image = await new Promise(resolve => canvas.toBlob(resolve, "image/png"));
        app = new App(Composer, { test: true });
        inbox = await app.mount(document.getElementById("qunit-fixture"));
        draft = inbox.state.drafts[1];
        picker = inbox.picker;
    });
    hooks.afterEach(() => app?.destroy());

    function paste(...files) {
        return picker.paste({ clipboardData: { files, items: [] }, preventDefault() {} });
    }

    QUnit.test("preserve native text paste, caption and quote", async assert => {
        picker.paste({ clipboardData: { files: [], items: [] }, preventDefault: () => assert.ok(false) });
        assert.notOk(inbox.closed);
        await paste(image);
        assert.ok(inbox.closed);
        assert.strictEqual(draft.file.type, "image/png");
        assert.strictEqual(draft.body, "Olá!");
        assert.strictEqual(draft.replyTo, 7);
        assert.notOk(picker.state.pending);
    });

    QUnit.test("only commit a replacement after explicit confirmation", async assert => {
        const previous = draft.file = new File(["pdf"], "doc.pdf");
        draft.attempt = { key: "original" };
        await paste(image);
        assert.strictEqual(draft.file, previous);
        assert.ok(picker.state.replacement);
        picker.cancel();
        assert.strictEqual(draft.attempt.key, "original");
        await paste(image);
        picker.accept();
        assert.strictEqual(draft.file.type, "image/png");
        assert.strictEqual(draft.attempt, null);
    });

    QUnit.test("discard stale work and reject invalid attachments", async assert => {
        const work = paste(image);
        assert.ok(picker.state.pending);
        inbox.state.current.member = false;
        await work;
        assert.notOk(draft.file);
        inbox.state.current.member = true;
        const switched = paste(image);
        inbox.state.current.box.provider = "other";
        await switched;
        assert.notOk(draft.file);
        inbox.state.current.box.capabilities = ["file"];
        await paste(image);
        assert.notOk(draft.file);
        inbox.state.current.box.capabilities = ["image"];
        await paste(image, image);
        assert.notOk(draft.file);
        await paste(new Blob(["invalid"], { type: "image/png" }));
        assert.notOk(draft.file);
        draft.body = "a".repeat(1025);
        await paste(image);
        assert.notOk(draft.file);
        assert.strictEqual(draft.body.length, 1025);
        draft.body = "";
        draft.note = true;
        await paste(image);
        assert.notOk(draft.file);
        assert.ok(inbox.warned);
        assert.notOk(picker.state.pending);
    });
});
