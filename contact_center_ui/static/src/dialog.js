/** @odoo-module **/

import { Component, useState } from "@odoo/owl";
import { Dialog } from "@web/core/dialog/dialog";
import { registry } from "@web/core/registry";
import { _t } from "@web/core/l10n/translation";
import { useService } from "@web/core/utils/hooks";

export class DocumentDialog extends Component {
    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.notify = useService("notification");
        this.s = useState({ busy: false, review: null, error: "" });
    }

    async run(row, step) {
        if (this.s.busy) return;
        this.s.busy = true;
        this.s.error = "";
        const { model, rid } = this.props.data;
        const args = [model, rid, row.id, row.partner];
        try {
            if (step === "open") {
                const action = await this.orm.call("cc.inbox", "open_document_chat", args);
                this.props.close();
                return this.action.doAction(action);
            }
            if (step === "review" || step === "bank") {
                const bank = step === "bank";
                const file = await this.orm.call("cc.inbox", "preview_document_pdf", args, bank ? { bank } : {});
                this.s.review = { row, file, bank };
                return;
            }
            if (step === "confirm" && this.s.review) {
                const { bank, file: { stamp, key } } = this.s.review;
                await this.orm.call("cc.inbox", "send_document_pdf", [...args, stamp, key, true], bank ? { bank } : {});
                this.notify.add(_t("Envio registrado. Confira a entrega na conversa."), { type: "success" });
                this.props.close();
            }
        } catch (error) {
            this.s.error = error.data?.message || _t("Confira o histórico antes de repetir a operação.");
        } finally {
            this.s.busy = false;
        }
    }
}
DocumentDialog.template = "contact_center_ui.DocumentDialog";
DocumentDialog.components = { Dialog };
DocumentDialog.props = { data: Object, close: Function };

registry.category("actions").add("contact_center_ui.documents_dialog", (env, action) => {
    env.services.dialog.add(DocumentDialog, { data: action.params });
});
