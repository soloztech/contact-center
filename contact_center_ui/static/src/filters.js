/** @odoo-module **/

import { Component, onMounted, useRef, useState } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { useService } from "@web/core/utils/hooks";

// Search text belongs to the open tab, never to a saved filter.
export function criteria({ view, agent, box, tags, kind, start, end, unread, due, drafts, reminders }) {
    return {
        view, ...(view === "agent" && { agent }), box, tags: [...tags], kind, start, end, unread, due,
        ...(drafts && { drafts }), ...(reminders && { reminders }),
    };
}

export function available(f, { boxes, labels }) {
    return (!f.box || boxes.some(b => b.id === f.box))
        && (!f.agent || boxes.some(b => (!f.box || b.id === f.box) && b.user_ids.includes(f.agent)))
        && f.tags.every(id => labels.some(label => label.id === id));
}

export function describe(f, views, { boxes, labels, agents }) {
    if (!available(f, { boxes, labels })) return _t("Caixa, atendente ou marcador indisponível");
    const day = date => date.split("-").reverse().join("/");
    const parts = [
        f.agent ? agents.find(a => a.id === f.agent).name : f.view !== "all" && views.find(v => v.id === f.view).name,
        f.box ? boxes.find(b => b.id === f.box).name : _t("Todas as caixas"),
        ...labels.filter(t => f.tags.includes(t.id)).map(t => t.name),
        f.kind && (f.kind === "group" ? _t("Grupos") : _t("Individuais")),
        f.unread && _t("Não lidas"), f.due && _t("Sem resposta"),
        f.drafts && _t("Rascunhos"), f.reminders && _t("Lembretes"),
        f.start && _t("De") + " " + day(f.start), f.end && _t("Até") + " " + day(f.end),
    ];
    return parts.filter(Boolean).join(" · ");
}

export class PersonalFilters extends Component {
    setup() {
        this.orm = useService("orm");
        this.dialog = useRef("dialog");
        this.state = useState({ rows: [], name: "", busy: false, removing: 0, error: "" });
        onMounted(() => {
            this.dialog.el.showModal();
            this.run("list_filters");
        });
    }

    get rows() {
        return this.state.rows.map(row => ({
            ...row, enabled: row.available && available(row.criteria, this.props),
        }));
    }

    summary(f) {
        return describe(f, this.props.views, this.props);
    }

    async run(method, args = []) {
        const s = this.state;
        if (s.busy) return;
        Object.assign(s, { busy: true, removing: 0, error: "" });
        try {
            s.rows = await this.orm.call("cc.inbox", method, args);
            if (method === "save_filter") s.name = "";
        } catch (e) {
            s.error = e.data?.message || _t("Não foi possível atualizar seus filtros. Abra a lista novamente.");
        } finally {
            s.busy = false;
        }
    }

    get canSave() {
        return !this.state.busy && this.state.name.trim() && available(this.props.filter, this.props);
    }

    save() {
        if (this.canSave) {
            return this.run("save_filter", [this.state.name.trim(), criteria(this.props.filter)]);
        }
    }
}
PersonalFilters.template = "contact_center_ui.PersonalFilters";
PersonalFilters.props = {
    views: Array, boxes: Array, agents: Array, labels: Array, filter: Object, apply: Function, close: Function,
};
