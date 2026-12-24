/** @odoo-module **/

import { Component, onMounted, useState } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useOwnedDialogs, useService } from "@web/core/utils/hooks";
import { FormViewDialog } from "@web/views/view_dialogs/form_view_dialog";

export class LeadPanel extends Component {
    setup() {
        this.orm = useService("orm");
        this.addDialog = useOwnedDialogs();
        this.s = useState({ data: null, busy: false, error: "", mode: "", input: "", searched: "" });
        onMounted(() => this.refresh());
    }

    choose(mode = "") {
        Object.assign(this.s, {
            mode, input: mode === "create" ? this.props.name.slice(0, 120) : "",
            error: "", searched: "",
        });
    }

    async refresh(method, ...args) {
        if (this.s.busy) return;
        const { channelId } = this.props;
        Object.assign(this.s, { busy: true, error: "" });
        try {
            if (method) {
                await this.orm.call("cc.inbox", method, [channelId, ...args]);
                this.choose();
            }
            const query = this.s.mode === "search" ? this.s.input.trim() : "";
            this.s.data = await this.orm.call("cc.inbox", "crm_links", [channelId, query]);
            this.s.searched = query;
            return this.s.data;
        } catch (error) {
            this.s.data = null;
            this.s.error = error.data?.message || _t("Confira os vínculos no CRM antes de tentar novamente.");
        } finally {
            this.s.busy = false;
        }
    }

    async open(id) {
        // Revalidate both the selected conversation and CRM access before opening.
        const data = await this.refresh();
        if (!data) return;
        const row = data.linked.find(item => item.id === id);
        if (!row) {
            this.s.error = _t("Registro indisponível para esta conversa.");
            return;
        }
        this.addDialog(FormViewDialog, {
            resModel: "crm.lead", resId: id, title: row.name,
            context: { allowed_company_ids: [data.company] },
            mode: "readonly", preventCreate: true, preventEdit: true,
        }, { onClose: () => this.refresh() });
    }
}

LeadPanel.template = "contact_center_crm.LeadPanel";
LeadPanel.props = { channelId: Number, name: String };
registry.category("contact_center.context").add("crm", LeadPanel);
