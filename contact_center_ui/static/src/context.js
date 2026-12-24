/** @odoo-module **/

import { Component, onMounted, useEffect, useState } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { deserializeDateTime } from "@web/core/l10n/dates";
import { ContactButton } from "./contact";
import { CommercialDocuments } from "./documents";
import { ProfilePhoto } from "./group_tools";

export class ContextPanel extends Component {
    setup() {
        this.orm = useService("orm");
        this.s = useState({ info: null, failed: false, originOpen: false, origin: null });
        this.leads = registry.category("contact_center.context").get("crm", null);
        onMounted(() => this.load());
        useEffect(() => {
            if (!this.s.originOpen) {
                this.s.origin = null;
                return;
            }
            let active = true;
            this.s.origin = null;
            this.orm.call("cc.inbox", "latest_origin", [this.props.row.id]).then(value => {
                if (active) this.s.origin = { value };
            }).catch(() => {
                if (active) this.s.origin = { error: true };
            });
            return () => { active = false; };
        }, () => [this.s.originOpen, this.props.revision]);
    }
    async load() {
        if (this.props.row.kind !== "direct") return;
        this.s.failed = false;
        try {
            this.s.info = await this.orm.call("cc.inbox", "contact_options", [this.props.row.id], { summary: true });
        } catch {
            this.s.failed = true;
        }
    }
    stamp(date) {
        return date && deserializeDateTime(date).toFormat("dd/MM/yyyy · HH:mm");
    }
}
ContextPanel.template = "contact_center_ui.ContextPanel";
ContextPanel.components = { ContactButton, CommercialDocuments, ProfilePhoto };
ContextPanel.props = {
    row: Object, revision: Array, busy: Boolean, close: Function, changed: Function, photo: Function,
    gallery: Function, movements: Function,
};
