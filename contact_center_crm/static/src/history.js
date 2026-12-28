/** @odoo-module **/
// License AGPL-3.0-or-later

import { Component, onWillStart, useState } from "@odoo/owl";
import { Dialog } from "@web/core/dialog/dialog";
import { deserializeDateTime, formatDateTime } from "@web/core/l10n/dates";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";

class HistoryDialog extends Component {
    setup() {
        this.orm = useService("orm");
        this.s = useState({ page: null, busy: false, cursors: [] });
        onWillStart(() => this.load(false, [false]));
    }

    async load(channel, cursors) {
        if (this.s.busy) return;
        this.s.busy = true;
        try {
            const page = await this.orm.call("cc.inbox", "crm_history", [
                this.props.leadId, channel, cursors[cursors.length - 1],
            ]);
            for (const row of page.messages) row.date = formatDateTime(deserializeDateTime(row.date));
            Object.assign(this.s, { page, cursors });
        } catch {
            this.s.page = null;
        } finally {
            this.s.busy = false;
        }
    }
}

HistoryDialog.template = "contact_center_crm.HistoryDialog";
HistoryDialog.components = { Dialog };
HistoryDialog.props = { leadId: Number, close: Function };

registry.category("actions").add("contact_center_crm.history", (env, action) => {
    env.services.dialog.add(HistoryDialog, { leadId: action.context.active_id });
});
