/** @odoo-module **/

import { Component, onWillStart, useRef, useState } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";

const MODEL = "cc.waha.connection";
const normalize = text => text.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();

class Groups extends Component {
    setup() {
        this.orm = useService("orm");
        this.connId = this.props.action.params.connection_id;
        this.dialog = useRef("editGroup");
        this.s = useState({ box: "", session: "", rows: [], offset: -1, more: false,
            q: "", busy: false, error: false });
        onWillStart(() => this.load(-1));
    }

    get visible() {
        const q = normalize(this.s.q.trim());
        return this.s.rows.filter(r => normalize((r.name || "") + " " + r.jid).includes(q));
    }

    async load(offset) {
        const s = this.s;
        if (s.busy) return;
        Object.assign(s, { can_admin: false, result: "", busy: true, error: false, offset, q: "", rows: [], more: false });
        try {
            const data = await this.orm.call(MODEL, "group_options", [[this.connId], offset]);
            Object.assign(s, data);
        } catch {
            Object.assign(s, { box: "", session: "", group_policy: "", error: true });
        } finally {
            s.busy = false;
        }
    }

    editGroup(row) {
        if (!this.s.can_admin || this.s.busy) return;
        const key = Array.from(crypto.getRandomValues(new Uint8Array(16)),
            n => n.toString(16).padStart(2, "0")).join("");
        this.s.change = {
            key, target: row?.jid || "", name: row?.name || "", action: row ? "subject" : "create",
            text: "", phone: "", review: false,
        };
        this.dialog.el.showModal();
    }

    async saveGroup() {
        const s = this.s;
        if (!s.can_admin || s.busy || !s.change) return;
        const c = s.change;
        if (!c.review) {
            c.review = true;
            return;
        }
        s.busy = true;
        try {
            s.result = await this.orm.call(MODEL, "change_group",
                [[this.connId], c.action, c.target, c.text.trim(), c.phone, c.key, true]);
        } catch {
            s.result = "unknown";
        } finally {
            s.busy = false;
            s.change = null;
            this.dialog.el.close();
        }
    }

    cancelGroup() {
        if (this.s.busy) return;
        this.dialog.el.close();
        this.s.change = null;
    }

}
Groups.template = "contact_center_whatsapp_waha.Groups";
registry.category("actions").add("contact_center_whatsapp_waha.groups", Groups);
