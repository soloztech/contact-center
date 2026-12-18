/** @odoo-module **/

import { Component, onWillStart, onWillDestroy, useEffect, useRef, useState } from "@odoo/owl";
import { deserializeDateTime } from "@web/core/l10n/dates";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { ContactButton } from "./contact";

function filters() {
    return {
        view: "all", box: 0, tags: [], kind: "", query: "",
        unread: false, due: false, start: "", end: "",
    };
}

function normalized(text) {
    return text.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
}

function dateParts(date) {
    const local = date && deserializeDateTime(date);
    return local && local.isValid
        ? { day: local.toISODate(), stamp: local.toFormat("dd/MM/yyyy · HH:mm") }
        : { day: "", stamp: "" };
}

function operationKey() {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    return Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("");
}

class Inbox extends Component {
    setup() {
        this.orm = useService("orm");
        this.notification = useService("notification");
        this.views = [
            { id: "all", name: _t("Todas"), icon: "comments-o" },
            { id: "mine", name: _t("Minhas"), icon: "user-o" },
            { id: "queue", name: _t("Na fila"), icon: "bars" },
            { id: "resolved", name: _t("Resolvidas"), icon: "check" },
            { id: "archived", name: _t("Arquivadas"), icon: "archive" },
        ];
        this.status = {
            received: _t("Recebida"), simulated: _t("Simulada · sem envio"),
            pending: _t("Pendente"), accepted: _t("Aceita pelo provedor"), sent: _t("Enviada ✓"),
            unknown: _t("Sem confirmação"),
            delivered: _t("Entregue ✓✓"), read: _t("Lida ✓✓"),
            failed: _t("Falhou"), uncertain: _t("Envio incerto"), played: _t("Reproduzida"),
        };
        this.state = useState({
            boxes: [], agents: [], labels: [], rows: [], limited: false,
            filter: filters(), grouped: false, screen: "list",
            current: null, messages: [], picker: "", busy: false,
            drafts: {}, error: false, start: { box: "", phone: "", error: "" },
        });
        this.startDialog = useRef("startDialog");
        const thread = useRef("thread");
        useEffect(() => {
            if (thread.el) {
                thread.el.scrollTop = thread.el.scrollHeight - (this.historyHeight || 0);
                this.historyHeight = 0;
            }
        }, () => [this.state.current, this.state.messages, this.state.screen]);
        // The bus carries a refresh hint only. The ORM rechecks access on every reload.
        const bus = useService("bus_service");
        let timer;
        const update = () => {
            if (timer) return;
            timer = setTimeout(() => {
                timer = null;
                if (this.state.busy || this.background) {
                    update();
                } else {
                    // A bus refresh must not disable a button between pointerdown
                    // and click. Serialize foreground actions behind the read.
                    this.background = this.refresh(undefined, "", false, true)
                        .finally(() => { this.background = null; });
                }
            }, 450);
        };
        const onMessage = ({ detail }) => {
            if (detail.some(item => item.type === "cc.refresh")) {
                update();
            }
        };
        if (bus.subscribe) {
            bus.subscribe("cc.refresh", update);
        } else {
            bus.addEventListener("notification", onMessage);
        }
        // Recover missed notifications without polling Odoo or the provider.
        this.refreshSoon = update;
        const onVisible = () => {
            if (!document.hidden) update();
        };
        bus.addEventListener("reconnect", update);
        document.addEventListener("visibilitychange", onVisible);
        window.addEventListener("focus", onVisible);
        onWillDestroy(() => {
            clearTimeout(timer);
            bus.removeEventListener("reconnect", update);
            document.removeEventListener("visibilitychange", onVisible);
            window.removeEventListener("focus", onVisible);
            if (bus.unsubscribe) {
                bus.unsubscribe("cc.refresh", update);
            } else {
                bus.removeEventListener("notification", onMessage);
            }
        });
        onWillStart(() => this.refresh());
    }

    clearFilters() {
        this.state.filter = filters();
    }

    toggleTag(id) {
        const f = this.state.filter;
        f.tags = f.tags.includes(id) ? f.tags.filter(tag => tag !== id) : [...f.tags, id];
    }

    openPicker(name) {
        this.state.picker = this.state.picker === name ? "" : name;
    }

    get choices() {
        const { current, agents, picker, me } = this.state;
        return agents.filter(agent => agent.id !== me && current.box.user_ids.includes(agent.id)
            && (picker === "transfer" || !current.member_ids.includes(agent.id)));
    }

    // Count each facet with the others applied. Multiple labels are alternatives.
    get results() {
        const { rows, boxes, filter: f, grouped } = this.state;
        const query = normalized(f.query.trim());
        const views = {};
        const counts = {};
        const tags = {};
        const visible = [];
        for (const row of rows) {
            if ((f.kind && row.kind !== f.kind) || (f.unread && !row.unread)
                || (f.due && !row.due) || (f.start && row.day < f.start)
                || (f.end && (!row.day || row.day > f.end))
                || (query && !row.search.includes(query))) {
                continue;
            }
            const inBox = !f.box || f.box === row.box_id;
            const labeled = !f.tags.length || f.tags.some(id => row.tag_ids.includes(id));
            if (inBox && labeled) {
                for (const view of row.views) {
                    views[view] = (views[view] || 0) + 1;
                }
            }
            if (!row.views.includes(f.view)) {
                continue;
            }
            if (inBox) {
                for (const id of row.tag_ids) {
                    tags[id] = (tags[id] || 0) + 1;
                }
            }
            if (labeled) {
                counts[0] = (counts[0] || 0) + 1;
                counts[row.box_id] = (counts[row.box_id] || 0) + 1;
                if (inBox) {
                    visible.push(row);
                }
            }
        }
        const groups = grouped ? boxes.map(box => ({
            id: box.id, name: box.name, items: visible.filter(row => row.box_id === box.id),
        })).filter(group => group.items.length) : [{ id: 0, items: visible }];
        return {
            views, counts, tags, groups, total: visible.length,
            current: this.state.current && visible.find(row => row.id === this.state.current.id),
            title: this.views.find(view => view.id === f.view).name,
        };
    }

    get availableBoxes() {
        return this.state.boxes.filter(box => box.can_start);
    }

    newConversation() {
        const s = this.state;
        const boxes = this.availableBoxes;
        const selected = boxes.find(box => box.id === s.filter.box) || (boxes.length === 1 && boxes[0]);
        s.start = { box: selected ? String(selected.id) : "", phone: "", error: "" };
        this.startDialog.el.showModal();
    }

    async openDirect() {
        const s = this.state;
        const form = s.start;
        if (this.background) {
            await this.background;
        }
        if (s.busy || !form.box || !form.phone.trim()) {
            return;
        }
        form.error = "";
        s.busy = true;
        let id;
        try {
            const result = await this.orm.call("cc.inbox", "start_conversation",
                [Number(form.box), form.phone.trim()]);
            if (result.blocked) {
                form.error = _t("Destino em revisão. Confira os conflitos de endereço da caixa.");
                return;
            }
            id = result.id;
            await this.loadPanel(id);
            this.startDialog.el.close();
            s.filter = { ...filters(), box: Number(form.box) };
            s.current = null;
            s.messages = [];
        } catch (error) {
            form.error = error.data && error.data.message || _t("Não foi possível abrir a conversa. Nada foi enviado.");
            return;
        } finally {
            s.busy = false;
        }
        await this.refresh(id);
    }

    async loadPanel(focusId = false) {
        const { me, boxes, agents, labels, conversations, limit } =
            await this.orm.call("cc.inbox", "get_panel", focusId ? [focusId] : []);
        const s = this.state;
        const rows = conversations.map(row => {
            const member = row.member_ids.includes(me);
            const views = ["all"];
            if (row.resolved) {
                views.push("resolved");
            } else if (member) {
                views.push("mine");
            } else if (!row.member_ids.length) {
                views.push("queue");
            }
            return {
                ...row, ...dateParts(row.date), member,
                mode: row.read_only ? "observe" : boxes.find(box => box.id === row.box_id).mode,
                views: row.archived ? ["archived"] : views,
                box: boxes.find(box => box.id === row.box_id),
                labels: labels.filter(label => row.tag_ids.includes(label.id)),
                initials: row.kind === "group" ? "#" :
                    (row.contact?.name || row.name).trim().split(/\s+/).slice(0, 2).map(word => word[0]).join("").toUpperCase(),
                search: normalized([row.name, row.preview || "", row.contact?.name || "",
                    row.contact?.parent || "", row.contact?.commercial || ""].join(" ")),
            };
        });
        Object.assign(s, { me, boxes, agents, labels, rows, limited: rows.length >= limit });
        if (!boxes.some(box => box.id === s.filter.box)) {
            s.filter.box = 0;
        }
        s.filter.tags = s.filter.tags.filter(id => labels.some(label => label.id === id));
        for (const id of Object.keys(s.drafts)) {
            if (!rows.some(row => row.id === Number(id) && row.member && !row.resolved
                && row.mode === s.drafts[id].mode)) {
                delete s.drafts[id];
            }
        }
    }

    async contactChanged(id) {
        if (this.state.current?.id === id) {
            await this.refresh(id);
        }
    }

    select(row) {
        return this.refresh(row.id);
    }

    async perform(action, value = false) {
        return this.refresh(this.state.current.id, action, value);
    }

    async refresh(id = this.state.current && this.state.current.id, action = "", value = false, passive = false) {
        const s = this.state;
        if (this.background) {
            await this.background;
            if (action && (!s.current || s.current.id !== id)) {
                return;
            }
        }
        if (s.busy) {
            return;
        }
        s.busy = !passive;
        if (action || !s.current || s.current.id !== id) {
            s.picker = "";
        }
        s.error = false;
        try {
            if (action) {
                await this.orm.call("cc.inbox", "perform", [id, action, value]);
                if (action === "note" || action === "send") {
                    delete s.drafts[id];
                    if (action === "note" || typeof value === "string") {
                        this.notification.add(action === "note" ? _t("Nota registrada.") :
                            _t("Simulação registrada. Nada foi enviado ao cliente."), { type: "success" });
                    }
                }
            }
            if (action || !id || (s.current && s.current.id === id)) {
                await this.loadPanel(id);
            }
            const row = s.rows.find(item => item.id === id);
            if (!row || (action && !row.views.includes(s.filter.view))) {
                s.current = null;
                s.messages = [];
                s.screen = "list";
                return;
            }
            const messages = await this.orm.call("cc.inbox", "get_messages", [id]);
            s.messages = messages.map(msg => ({ ...msg, ...dateParts(msg.date) }));
            s.hasOlder = messages.length === 50;
            s.current = row;
            if (!passive) s.screen = "chat";
            if (action === "send" && row.mode === "live" && messages.at(-1)?.can_check) {
                this.refreshSoon();
            }
            if (row.member && !row.resolved && !s.drafts[id]) {
                const mode = row.mode;
                s.drafts[id] = { body: "", mode, note: mode === "observe" || !!row.blocked, replyTo: false };
            }
        } catch (error) {
            // On a transport interruption keep the operation key in memory. A draft
            // only becomes visible again after the panel revalidates participation.
            if (error.data) {
                s.drafts = {};
            }
            // Never leave cached conversation content on screen after an access failure.
            Object.assign(s, {
                current: null, messages: [], screen: "list", error: true,
                rows: [], boxes: [], agents: [], labels: [], limited: false,
            });
            this.notification.add(_t("Não foi possível concluir. Atualize e confira o histórico antes de repetir."),
                { type: "warning" });
        } finally {
            s.busy = false;
        }
    }

    async loadOlder(ev) {
        const thread = ev.currentTarget.parentElement;
        const s = this.state;
        if (this.background) {
            await this.background;
        }
        if (s.busy || !s.messages.length) {
            return;
        }
        s.busy = true;
        try {
            const older = await this.orm.call("cc.inbox", "get_messages",
                [s.current.id, s.messages[0].id]);
            this.historyHeight = thread.scrollHeight;
            s.hasOlder = older.length === 50;
            s.messages = [...older.map(msg => ({ ...msg, ...dateParts(msg.date) })), ...s.messages];
        } catch {
            s.busy = false;
            return this.refresh();
        } finally {
            s.busy = false;
        }
    }

    submit() {
        const { current, drafts, busy } = this.state;
        const draft = current && drafts[current.id];
        if (busy || !draft || !draft.body.trim() || current.mode !== draft.mode) {
            return;
        }
        const text = draft.body.trim();
        if (draft.note) {
            return this.perform("note", text);
        }
        if (draft.mode === "simulation") {
            return this.perform("send", text);
        }
        if (draft.mode === "live" && !current.blocked && current.destination) {
            const attempt = draft.attempt;
            if (!attempt || attempt.text !== text || attempt.reply_to !== draft.replyTo) {
                draft.attempt = { text, key: operationKey(), reply_to: draft.replyTo, destination: current.destination };
            }
            return this.perform("send", draft.attempt);
        }
    }
}

Inbox.components = { ContactButton };
Inbox.template = "contact_center_ui.Inbox";
registry.category("actions").add("contact_center_ui.inbox", Inbox);
