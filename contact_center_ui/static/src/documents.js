/** @odoo-module **/

import { Component, useState } from "@odoo/owl";
import { deserializeDateTime } from "@web/core/l10n/dates";
import { useOwnedDialogs, useService } from "@web/core/utils/hooks";
import { FormViewDialog } from "@web/views/view_dialogs/form_view_dialog";
import { SelectCreateDialog } from "@web/views/view_dialogs/select_create_dialog";

export class CommercialDocuments extends Component {
    setup() {
        this.orm = useService("orm");
        this.addDialog = useOwnedDialogs();
        this.state = useState({ busy: false, error: false, rows: {} });
    }

    async toggle(model, expanded) {
        const state = this.state;
        if (!expanded) {
            delete state.rows[model];
            return;
        }
        const { channelId, partnerId, documents } = this.props;
        state.rows[model] = {};
        const page = state.rows[model];
        try {
            const rows = await this.orm.call("cc.inbox", "recent_documents", [
                channelId, partnerId, documents.entity_id, model,
            ]);
            page.rows = rows.map(r => ({ ...r, day: r.date && deserializeDateTime(r.date).toFormat("dd/MM/yy") }));
        } catch {
            page.error = true;
        }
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
            if (this.props.panel) this.state.rows[model] = { error: true };
            else this.state.error = true;
        } finally {
            this.state.busy = false;
        }
    }
}
CommercialDocuments.template = "contact_center_ui.Documents";
CommercialDocuments.props = { channelId: Number, partnerId: Number, documents: Object, panel: { type: Boolean, optional: true } };
