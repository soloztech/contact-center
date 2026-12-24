/** @odoo-module **/

import { CommercialDocuments } from "@contact_center_ui/documents";
import { DocumentDialog } from "@contact_center_ui/dialog";
import { FormViewDialog } from "@web/views/view_dialogs/form_view_dialog";
import { SelectCreateDialog } from "@web/views/view_dialogs/select_create_dialog";

QUnit.module("Contact Center documents", hooks => {
    let panel, calls, dialogs;
    hooks.beforeEach(() => {
        panel = Object.create(CommercialDocuments.prototype);
        panel.props = { channelId: 3, partnerId: 7, documents: { entity_id: 9 } };
        panel.state = { busy: false };
        panel.props.documents.titles = { "example.document": "Documentos" };
        calls = [];
        dialogs = [];
        panel.addDialog = (component, props) => dialogs.push({ component, props });
        panel.orm = {
            async call(model, method, args) {
                calls.push([model, method, args]);
                return { resModel: args[3], ...(args[4] ? { resId: args[4] } : { domain: [] }) };
            },
        };
    });

    QUnit.test("one list request, recheck before the read-only form", async assert => {
        await Promise.all([panel.open("example.document"), panel.open("example.document")]);
        assert.strictEqual(dialogs.length, 1);
        const list = dialogs[0];
        assert.strictEqual(list.component, SelectCreateDialog);
        assert.strictEqual(list.props.title, "Documentos");
        assert.ok(list.props.noCreate);
        assert.notOk(list.props.multiSelect);
        await list.props.onSelected([41]);
        assert.deepEqual(calls, [
            ["cc.inbox", "commercial_documents", [3, 7, 9, "example.document", false]],
            ["cc.inbox", "commercial_documents", [3, 7, 9, "example.document", 41]],
        ]);
        const form = dialogs[1];
        assert.strictEqual(form.component, FormViewDialog);
        assert.strictEqual(form.props.mode, "readonly");
        assert.strictEqual(form.props.resId, 41);
        assert.ok(form.props.preventEdit && form.props.preventCreate);
    });

    QUnit.test("permission revoked while choosing a document", async assert => {
        await panel.open("example.document");
        panel.orm.call = async () => { throw new Error("Revoked"); };
        await dialogs[0].props.onSelected([41]);
        assert.strictEqual(dialogs.length, 1);
        assert.ok(panel.state.error);
        assert.notOk(panel.state.busy);
    });

    QUnit.test("a rejected opening clears the sidebar preview", async assert => {
        panel.props.panel = true;
        panel.state.rows = { "example.document": { rows: [{ id: 41 }] } };
        panel.orm.call = async () => { throw new Error("Revoked"); };
        await panel.open("example.document", 41);
        assert.deepEqual(panel.state.rows["example.document"], { error: true });
        assert.strictEqual(dialogs.length, 0);
    });

    QUnit.test("a bank document requires explicit confirmation and keeps the reviewed version", async assert => {
        const dialog = Object.create(DocumentDialog.prototype);
        const row = { id: 3, partner: 7 };
        dialog.props = { data: { model: "example.document", rid: 41 }, close: () => {} };
        dialog.s = { busy: false };
        dialog.notify = { add: () => {} };
        dialog.orm = {
            async call(model, method, args, kwargs) {
                calls.push([method, args, kwargs]);
                return { stamp: "version", key: "token" };
            },
        };
        await dialog.run(row, "confirm");
        assert.strictEqual(calls.length, 0);
        await dialog.run(row, "bank");
        assert.deepEqual(calls, [
            ["preview_document_pdf", ["example.document", 41, 3, 7], { bank: true }],
        ]);
        await Promise.all([dialog.run(row, "confirm"), dialog.run(row, "confirm")]);
        assert.deepEqual(calls.slice(1), [
            ["send_document_pdf", ["example.document", 41, 3, 7, "version", "token", true], { bank: true }],
        ]);
    });
});
