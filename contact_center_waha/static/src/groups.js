/** @odoo-module **/

import { Component, onWillStart, useState } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { _t } from "@web/core/l10n/translation";

const MODEL = "cc.waha.connection";
const normalize = text => text.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();

class Groups extends Component {
    setup() {
        this.orm = useService("orm");
        this.connId = this.props.action.params.connection_id;
        this.modes = [
            { id: "off", label: _t("Desativado") },
            { id: "receive", label: _t("Só receber") },
            { id: "reply", label: _t("Receber e responder") },
        ];
        this.s = useState({ box: "", session: "", rows: [], offset: -1, more: false,
            q: "", busy: false, error: false, pending: null });
        onWillStart(() => this.load(-1));
    }

    get visible() {
        const q = normalize(this.s.q.trim());
        return this.s.rows.filter(r => normalize((r.name || "") + " " + r.jid).includes(q));
    }

    async load(offset) {
        const s = this.s;
        if (s.busy) return;
        Object.assign(s, { pending: null, busy: true, error: false, offset, q: "", rows: [], more: false });
        try {
            const data = await this.orm.call(MODEL, "group_options", [[this.connId], offset]);
            Object.assign(s, data);
        } catch {
            Object.assign(s, { box: "", session: "", error: true });
        } finally {
            s.busy = false;
        }
    }

    async apply(row) {
        const s = this.s;
        if (s.busy || !s.pending || s.pending.jid !== row.jid) return;
        s.busy = true;
        try {
            const result = await this.orm.call(MODEL, "set_group_mode",
                [[this.connId], row.jid, s.pending.mode, s.offset]);
            Object.assign(row, result);
        } catch {
            Object.assign(s, { box: "", session: "", rows: [], more: false, error: true });
        } finally {
            s.pending = null;
            s.busy = false;
        }
    }
}
Groups.template = "contact_center_waha.Groups";
registry.category("actions").add("contact_center_waha.groups", Groups);
