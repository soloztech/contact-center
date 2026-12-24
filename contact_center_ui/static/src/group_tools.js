/** @odoo-module **/

import { Component, onMounted, useEffect, useRef, useState } from "@odoo/owl";
import { useService } from "@web/core/utils/hooks";
import { _t } from "@web/core/l10n/translation";

function selected(draft) {
    if (!draft.mentions?.length) return [];
    const tags = new Set(Array.from(draft.body.matchAll(/(?:^|\s)(@[\p{L}\p{N}_-]+)/gu), m => m[1]));
    return draft.mentions.filter(r => tags.has(r.tag));
}

export function mentionsFor(draft) {
    return selected(draft).map(r => r.key);
}

const normalize = text => text.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();

class PeopleDialog extends Component {
    setup() {
        this.orm = useService("orm");
        this.dialog = useRef("dialog");
        this.toggle = useRef("toggle");
        this.s = useState({ loading: false, error: "", rows: null, photo: "", query: "", limit: 40 });
    }

    get filtered() {
        const q = normalize(this.s.query.trim());
        return this.s.rows.filter(r => normalize(r.name + " " + r.tag).includes(q));
    }

    async load(people, member = false) {
        if (this.props.busy || this.s.loading) return;
        const id = this.props.channelId;
        const token = this.token = {};
        Object.assign(this.s, { loading: true, error: "", query: "", limit: 40, rows: null, photo: "" });
        if (!this.dialog.el.open) this.dialog.el.showModal();
        try {
            const result = people
                ? await this.orm.call("cc.inbox", "group_people", [id, !this.props.draft])
                : await this.orm.call("cc.inbox", "profile_photo", [id, member]);
            if (this.token !== token || this.props.channelId !== id) return;
            if (people) this.s.rows = result;
            else {
                this.s.photo = result;
                if (result && !member) this.props.onPhoto?.();
            }
        } catch {
            if (this.token === token) this.s.error = _t("Dados indisponíveis. Confira o acesso à conversa.");
        } finally {
            if (this.token === token) this.s.loading = false;
        }
    }

    close() {
        this.token = null;
        Object.assign(this.s, { loading: false, rows: null, photo: "" });
        this.dialog.el.close();
    }
}
PeopleDialog.template = "contact_center_ui.PeopleDialog";

export class ProfilePhoto extends PeopleDialog {
    open() {
        return this.load(false);
    }
    choose(row) {
        return this.load(false, row.key);
    }
}

export class GroupMention extends PeopleDialog {
    setup() {
        super.setup();
        // Deleting an inserted tag revokes the choice even if that text is typed again.
        useEffect(() => {
            const draft = this.props.draft;
            if (draft.mentions?.length) {
                const kept = selected(draft);
                if (kept.length !== draft.mentions.length) draft.mentions = kept;
            }
        }, () => [this.props.draft.body]);
    }

    open() {
        const input = this.toggle.el.closest(".cc_entry").querySelector(":scope > textarea");
        if (!input || input.disabled) return;
        this.cursor = { input, body: input.value, end: input.selectionEnd, draft: this.props.draft };
        return this.load(true);
    }

    choose(row) {
        const { input, body, end, draft } = this.cursor;
        if (!input.isConnected || input.disabled || this.props.busy || draft !== this.props.draft
            || body !== input.value || body !== draft.body) return this.close();
        const before = body.slice(0, end);
        const start = end - (/(?:^|\s)@$/.test(before) ? 1 : 0);
        const prefix = start && !/\s/.test(body[start - 1]) ? " " : "";
        const text = prefix + row.tag + " ";
        const choices = selected(draft).filter(r => r.key !== row.key && r.tag !== row.tag);
        if (choices.length >= 32 || body.length + text.length - (end - start) > input.maxLength) {
            this.s.error = _t("Limite de texto ou de 32 menções atingido.");
            return;
        }
        this.close();
        input.focus({ preventScroll: true });
        input.setRangeText(text, start, end, "end");
        draft.body = input.value;
        draft.mentions = [...choices, { key: row.key, tag: row.tag }];
        draft.attempt = null;
    }
}

export class GroupDirectory extends Component {
    setup() {
        this.orm = useService("orm");
        this.dialog = useRef("dialog");
        const { boxes, initialBox } = this.props;
        const boxId = boxes.some(b => b.id === initialBox) ? initialBox : boxes.length === 1 ? boxes[0].id : 0;
        this.s = useState({
            boxId, page: null, offset: 0, filter: "all", query: "", busy: false,
            pending: null, error: "", saved: "",
        });
        this.policies = {
            none: _t("Nenhum"), all: _t("Todos"), selected: _t("Apenas selecionados"),
            except: _t("Todos, exceto selecionados"),
        };
        this.modes = [
            { id: "receive", label: _t("Só receber") },
            { id: "reply", label: _t("Receber e responder") },
            { id: "off", label: _t("Bloquear grupo") },
        ];
        onMounted(() => {
            this.dialog.el.showModal();
            if (boxId) this.load(boxId);
        });
        // Drop the directory and any confirmation if the panel revokes access.
        useEffect(() => {
            if (this.s.boxId && !this.props.boxes.some(b => b.id === this.s.boxId)) this.props.close();
        }, () => [this.props.boxes, this.s.boxId]);
    }

    get rows() {
        const { filter, query, page } = this.s;
        const term = normalize(query.trim());
        return page.rows.filter(row => {
            if (filter === "allowed" && !["receive", "reply"].includes(row.configured)) return false;
            if (filter !== "all" && filter !== "allowed" && filter !== row.configured) return false;
            return !term || normalize(row.name).includes(term);
        });
    }

    async load(boxId, offset = 0) {
        const s = this.s;
        if (!boxId || s.busy) return;
        if (boxId !== s.boxId) Object.assign(s, { filter: "all", query: "" });
        Object.assign(s, { boxId, offset, page: null, busy: true, error: "", saved: "", pending: null });
        try {
            s.page = await this.orm.call("cc.inbox", "group_directory", [boxId, offset, this.props.channelId]);
        } catch (error) {
            s.error = error.data?.message || _t("Não foi possível consultar os grupos. Confira o acesso à caixa.");
        } finally {
            s.busy = false;
        }
    }

    cancel() {
        if (!this.s.pending) this.props.close();
        else if (!this.s.busy) this.s.pending = null;
    }

    async save() {
        const s = this.s;
        if (!s.pending || s.busy) return;
        const { row, mode } = s.pending;
        Object.assign(s, { busy: true, error: "", saved: "" });
        try {
            const updated = await this.orm.call("cc.inbox", "set_group_access", [
                s.boxId, row.key, mode.id, s.page.policy, row.configured, s.offset, this.props.channelId,
            ]);
            Object.assign(row, updated);
            s.saved = row.name;
            this.props.changed();
        } catch (error) {
            s.page = null;
            s.error = error.data?.message || _t("Não foi possível confirmar a alteração. Atualize antes de repetir.");
        } finally {
            Object.assign(s, { busy: false, pending: null });
        }
    }
}
GroupDirectory.template = "contact_center_ui.GroupDirectory";
GroupDirectory.props = {
    boxes: Array, initialBox: Number, channelId: [Number, Boolean], close: Function, changed: Function,
};
