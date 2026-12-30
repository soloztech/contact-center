/** @odoo-module **/

import { attachFile, checkAttachment, uploadFiles } from "@contact_center_ui/media";

QUnit.module("Contact Center media", () => {
    QUnit.test("exact per-file bounds before upload", assert => {
        const draft = { body: "" };
        const limit = 37 * 1024 * 1024;
        assert.notOk(checkAttachment(draft, { size: limit }));
        assert.ok(checkAttachment(draft, { size: limit + 1 }));
        assert.ok(checkAttachment(draft, { size: 0 }));
        assert.ok(checkAttachment(draft, { size: 512001, name: "sticker.webp" }));
    });

    QUnit.test("per-inbox limits distinguish file, image, voice and audio", assert => {
        const draft = { body: "" };
        const box = { capabilities: ["file", "voice"], max_send: 32 };
        assert.notOk(checkAttachment(draft, { size: 32, name: "x.PDF" }, box));
        assert.ok(checkAttachment(draft, { size: 33, name: "x.pdf" }, box));
        assert.ok(checkAttachment(draft, { size: 12, name: "x.jpg" }, box));
        assert.ok(checkAttachment(draft, { size: 12, name: "x.ogg" }, box));
        assert.notOk(checkAttachment(draft, { size: 12, name: "voz" }, box, "voice"));
        box.max_send = 80 * 1024 * 1024;
        assert.ok(checkAttachment(draft, { size: box.max_send, name: "x.pdf" }, box));
    });

    QUnit.test("only restrict incompatible audio combinations on the selected inbox", assert => {
        const file = { size: 12, name: "audio.ogg" };
        const box = { capabilities: ["audio", "voice", "reply"] };
        const caption = { body: "legenda" };
        const reply = { body: "", replyTo: 9 };
        assert.notOk(checkAttachment(caption, file, box));
        assert.notOk(checkAttachment(reply, file, box, "voice"));
        box.capabilities.push("audio_no_caption", "voice_no_reply");
        assert.ok(checkAttachment(caption, file, box));
        assert.ok(checkAttachment(reply, file, box, "voice"));
        assert.notOk(checkAttachment(reply, file, box));
        assert.notOk(checkAttachment({ body: "" }, file, box, "voice"));
    });

    QUnit.test("recover partial selection without resending the first attachment", async assert => {
        const [file, second, third] = ["a", "b", "c"].map(name => new File(["x"], name));
        const draft = { file, more: [second, third], body: "caption", replyTo: 9,
            attempt: { file, text: "caption", reply_to: 9, key: "1", destination: "peer", route_revision: "original" } };
        const seen = [];
        let key = 1;
        const send = async (id, data) => {
            assert.strictEqual(data.route_revision, "original");
            seen.push([id, data.file.name, data.key, data.text, data.reply_to, data.destination]);
            if (seen.length === 2) throw new Error("lost");
        };
        const run = () => uploadFiles(11, draft, () => String(++key), send);
        await assert.rejects(run(), /lost/);
        assert.strictEqual(draft.file, second);
        assert.strictEqual(draft.body, "");
        assert.notOk(draft.replyTo);
        await run();
        assert.deepEqual(seen, [
            [11, "a", "1", "caption", 9, "peer"],
            [11, "b", "2", "", false, "peer"],
            [11, "b", "2", "", false, "peer"],
            [11, "c", "3", "", false, "peer"],
        ]);
        draft.more = [third];
        attachFile(draft, file);
        assert.deepEqual(draft.more, []);
        assert.notOk(draft.attempt);
    });
});
