/** @odoo-module **/

import { Component, useState } from "@odoo/owl";
import { useOwnedDialogs, useService } from "@web/core/utils/hooks";
import { FormViewDialog } from "@web/views/view_dialogs/form_view_dialog";
import { SelectCreateDialog } from "@web/views/view_dialogs/select_create_dialog";

export class CommercialDocuments extends Component {
    setup() {
        this.orm = useService("orm");
        this.addDialog = useOwnedDialogs();
        this.state = useState({ busy: false, error: false });
    }

    async open(model, recordId = false) {
        if (this.state.busy) return;
        this.state.busy = true;
        this.state.error = false;
        const { channelId, partnerId, documents } = this.props;
        try {
            const options = await this.orm.call("cc.inbox", "commercial_documents", [
                channelId, partnerId, documents.entity_id, model, recordId,
            ]);
            const title = documents.titles[model];
            if (recordId) {
                this.addDialog(FormViewDialog, {
                    ...options, title, mode: "readonly", preventCreate: true, preventEdit: true,
                });
            } else {
                this.addDialog(SelectCreateDialog, {
                    ...options, title, noCreate: true, multiSelect: false,
                    onSelected: ([id]) => this.open(model, id),
                });
            }
        } catch {
            this.state.error = true;
        } finally {
            this.state.busy = false;
        }
    }
}
CommercialDocuments.template = "contact_center_ui.Documents";
CommercialDocuments.props = { channelId: Number, partnerId: Number, documents: Object };
