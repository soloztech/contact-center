/** @odoo-module **/

import { Component, onWillStart, onWillDestroy, useEffect, useRef, useState } from "@odoo/owl";
import { deserializeDateTime } from "@web/core/l10n/dates";
import { _t } from "@web/core/l10n/translation";
import { Pager } from "@web/core/pager/pager";
import { registry } from "@web/core/registry";
import { useOwnedDialogs, useService } from "@web/core/utils/hooks";
import { ContactButton } from "./contact";
import { Dropdown } from "@web/core/dropdown/dropdown";
import { DropdownItem } from "@web/core/dropdown/dropdown_item";
import { ForwardDialog } from "./forward";
import { MediaCard, MediaInput, upload, mediaLabel, mediaUrl } from "./media";

function filters() {
    return {
        view: "all", box: 0, tags: [], kind: "", query: "",
        unread: false, due: false, start: "", end: "",
    };
}

function emptyPage(offset = 0) {
    return { rows: [], offset, views: {}, counts: {}, tags: {}, total: 0, unread: 0, limit: 0 };
}

function dateParts(date) {
    const local = date && deserializeDateTime(date);
    if (!local?.isValid) return { day: "", stamp: "", time: "" };
    return {
        day: local.toFormat("dd/MM/yyyy"), time: local.toFormat("HH:mm"),
        stamp: local.toFormat("dd/MM/yyyy · HH:mm"), ms: local.toMillis(),
    };
}

function operationKey() {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    return Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("");
}

class Inbox extends Component {
    setup() {
        this.orm = useService("orm");
        this.notification = useService("notification");
        this.addDialog = useOwnedDialogs();
        this.input = useRef("composerInput");
        this.origins = {
            external_device: _t("Outro dispositivo · nome, quando presente, atribuído pela conexão"),
            external_api: _t("API externa"),
            unknown: _t("Saída externa"),
        };
        this.ticks = { sent: "✓", delivered: "✓✓", read: "✓✓", played: "✓✓" };
        this.views = [
            { id: "all", name: _t("Todas"), icon: "comments-o" },
            { id: "mine", name: _t("Minhas"), icon: "user-o" },
            { id: "queue", name: _t("Na fila"), icon: "bars" },
            { id: "resolved", name: _t("Resolvidas"), icon: "check" },
            { id: "archived", name: _t("Arquivadas"), icon: "archive" },
        ];
        this.status = {
            received: _t("Recebida"), simulated: _t("Simulada · sem envio"),
            pending: _t("Pendente"), accepted: _t("Aceita pelo provedor"), sent: _t("Enviada"),
            unknown: _t("Sem confirmação"),
            delivered: _t("Entregue"), read: _t("Lida"),
            failed: _t("Falhou"), uncertain: _t("Envio incerto"), played: _t("Reproduzida"),
        };
        this.state = useState({
            boxes: [], agents: [], labels: [], page: emptyPage(), searching: false,
            filter: filters(), grouped: false, screen: "list",
            current: null, messages: [], picker: "", busy: false,
            drafts: {}, error: false, start: { box: "", phone: "", error: "" },
        });
        this.startDialog = useRef("startDialog");
        const thread = this.thread = useRef("thread");
        useEffect(() => {
            const anchor = this.anchor;
            this.anchor = null;
            if (!thread.el) return;
            if (anchor?.node.isConnected) {
                thread.el.scrollTop += anchor.node.getBoundingClientRect().top - anchor.top;
            } else {
                thread.el.scrollTop = thread.el.scrollHeight;
            }
        }, () => [this.state.current, this.state.messages, this.state.screen]);
        // A dialog must not keep a revoked message on screen after a bus refresh.
        useEffect(() => {
            const f = this.forwarding;
            if (!f) return;
            const c = this.state.current;
            const msg = this.state.messages.find(m => m.id === f.message.id);
            if (!c?.member || c.id !== f.source || c.resolved || c.blocked || c.mode !== "live"
                || !msg?.forwardable || msg.body !== f.message.body || msg.media?.id !== f.message.media?.id) {
                f.close();
            }
        }, () => [this.state.current, this.state.messages]);
        // The bus carries a refresh hint only. The ORM rechecks access on every reload.
        const bus = useService("bus_service");
        let timer;
        const schedule = (delay) => {
            if (timer) return;
            timer = setTimeout(() => {
                timer = null;
                if (document.hidden) return;
                if (this.state.busy || this.background) {
                    update();
                } else {
                    // A bus refresh must not disable a button between pointerdown
                    // and click. Serialize foreground actions behind the read.
                    this.background = this.refresh(undefined, "", false, true)
                        .finally(() => { this.background = null; });
                }
            }, delay);
        };
        const update = () => schedule(450);
        // A search also consumes any pending bus hint. Keep a single read in flight.
        this.requestPage = (offset, delay) => {
            this.state.page = emptyPage(offset);
            this.state.searching = true;
            clearTimeout(timer);
            timer = null;
            schedule(delay);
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

    filterBy(changes) {
        Object.assign(this.state.filter, changes);
        this.requestPage(0, "query" in changes ? 250 : 0);
    }

    clearFilters() {
        this.state.filter = filters();
        this.requestPage(0, 0);
    }

    toggleTag(id) {
        const { tags } = this.state.filter;
        this.filterBy({ tags: tags.includes(id) ? tags.filter(tag => tag !== id) : [...tags, id] });
    }

    changePage({ offset }) {
        this.requestPage(offset, 0);
    }

    openPicker(name) {
        this.state.picker = this.state.picker === name ? "" : name;
    }

    get choices() {
        const { current, agents, picker, me } = this.state;
        return agents.filter(agent => agent.id !== me && current.box.user_ids.includes(agent.id)
            && (picker === "transfer" || !current.member_ids.includes(agent.id)));
    }

    get results() {
        const { page, boxes, grouped, filter, current } = this.state;
        const groups = grouped ? boxes.map(box => ({
            id: box.id, name: box.name, items: page.rows.filter(row => row.box_id === box.id),
        })).filter(group => group.items.length) : [{ id: 0, items: page.rows }];
        return { ...page, groups, current, title: this.views.find(view => view.id === filter.view).name };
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
            this.startDialog.el.close();
            s.page = emptyPage();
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
        const s = this.state;
        const page = s.page;
        const draftIds = Object.keys(s.drafts).map(Number);
        const { me, boxes, agents, labels, conversations, focus, draft_ids, ...facets } =
            await this.orm.call("cc.inbox", "get_panel", [focusId || false, { ...s.filter }, page.offset, draftIds]);
        const decorate = row => {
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
            };
        };
        const rows = conversations.map(decorate);
        const selected = focus ? decorate(focus) : rows.find(row => row.id === focusId);
        Object.assign(s, { me, boxes, agents, labels });
        // If the operator changed filters during the RPC, only the next read
        // may populate the list. Still revalidate the open chat and its drafts.
        if (s.page === page) {
            const f = s.filter;
            const box = boxes.some(b => b.id === f.box) ? f.box : 0;
            const tags = f.tags.filter(id => labels.some(label => label.id === id));
            if (box !== f.box || tags.length !== f.tags.length) {
                this.filterBy({ box, tags });
            } else {
                s.page = { ...facets, rows };
                s.searching = false;
            }
        }
        for (const id of draftIds) {
            const draft = s.drafts[id];
            const row = id === focusId ? selected : rows.find(item => item.id === id);
            if (!draft_ids.includes(id) || (row && row.mode !== draft.mode)
                || (id !== focusId && !draft.body && !draft.file && !draft.replyTo && !draft.attempt && !draft.recording)) {
                delete s.drafts[id];
            }
        }
        return selected;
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
        if (action === "resolve" || action === "read") {
            value = this.state.current.latest_id;
        }
        return this.refresh(this.state.current.id, action, value);
    }

    rememberPosition(loadingOlder = false) {
        const el = this.thread.el;
        if (!el || (!loadingOlder && el.scrollHeight - el.scrollTop - el.clientHeight < 20)) return;
        const top = el.getBoundingClientRect().top;
        for (const node of el.querySelectorAll(".cc_bubble")) {
            const rect = node.getBoundingClientRect();
            if (rect.bottom > top) {
                this.anchor = { node, top: rect.top };
                break;
            }
        }
    }

    async refresh(id = this.state.current && this.state.current.id, action = "", value = false, passive = false) {
        const s = this.state;
        if (s.busy) return;
        // Lock the draft before waiting for any passive reload in progress.
        if (!passive) s.busy = true;
        try {
            if (this.background) {
                await this.background;
                if (action && s.current?.id !== id) return;
            }
            if (action || s.current?.id !== id) s.picker = "";
            s.error = false;
            if (action) {
                if (action === "send" && value?.file) {
                    await upload(id, value);
                } else {
                    await this.orm.call("cc.inbox", "perform", [id, action, value]);
                }
                if (action === "note" || action === "send") {
                    delete s.drafts[id];
                    if (action === "note" || typeof value === "string") {
                        this.notification.add(action === "note" ? _t("Nota registrada.") :
                            _t("Simulação registrada. Nada foi enviado ao cliente."), { type: "success" });
                    }
                }
            }
            const fromList = !action && id && id !== s.current?.id && s.page.rows.find(item => item.id === id);
            const row = fromList || await this.loadPanel(id);
            if (!row || (action && !row.views.includes(s.filter.view))) {
                s.current = null;
                s.messages = [];
                if (!passive || s.screen === "chat") s.screen = "list";
                return;
            }
            const same = s.current?.id === id;
            const changed = same && row.latest_id !== s.current.latest_id;
            if (changed || !row.member || row.resolved) s.picker = "";
            // Re-read visible history, including edits and revocations. Do not
            // retain old message bodies across an access check.
            const keep = passive && same;
            const el = this.thread.el;
            const reading = el && el.scrollHeight - el.scrollTop - el.clientHeight >= 20;
            const needed = keep ? s.messages.length + (changed && reading ? 1 : 0) : 50;
            let messages = [];
            let more;
            do {
                const size = Math.min(500, Math.max(50, needed - messages.length));
                const page = await this.orm.call("cc.inbox", "get_messages",
                    [id, messages[0]?.id || false, size]);
                more = page.length === size;
                messages = page.concat(messages);
            } while (more && messages.length < needed);
            if (keep) this.rememberPosition();
            s.messages = messages.map(msg => ({ ...msg, ...dateParts(msg.date) }));
            s.hasOlder = more;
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
            if (action && ["odoo.exceptions.UserError", "odoo.exceptions.ValidationError"].includes(error.data?.name)) {
                s.picker = "";
                this.notification.add(error.data.message || _t("Confira a operação."), { type: "warning" });
                this.refreshSoon();
                return;
            }
            // On a transport interruption keep the operation key in memory. A draft
            // only becomes visible again after the panel revalidates participation.
            if (error.data) {
                s.drafts = {};
            }
            // Never leave cached conversation content on screen after an access failure.
            Object.assign(s, {
                current: null, messages: [], screen: "list", error: true,
                page: emptyPage(), boxes: [], agents: [], labels: [], searching: false,
            });
            this.notification.add(_t("Não foi possível concluir. Atualize e confira o histórico antes de repetir."),
                { type: "warning" });
        } finally {
            if (!passive) s.busy = false;
        }
    }

    async loadOlder() {
        const id = this.state.current?.id;
        const s = this.state;
        if (this.background) {
            await this.background;
        }
        if (s.busy || !s.messages.length || id !== s.current?.id) {
            return;
        }
        s.busy = true;
        try {
            const older = await this.orm.call("cc.inbox", "get_messages",
                [s.current.id, s.messages[0].id]);
            this.rememberPosition(true);
            s.hasOlder = older.length === 50;
            s.messages = [...older.map(msg => ({ ...msg, ...dateParts(msg.date) })), ...s.messages];
        } catch {
            s.busy = false;
            await this.refresh();
        } finally {
            s.busy = false;
        }
    }

    continues(prev, msg) {
        return !!prev && !!msg.author_key && !msg.revoked && !prev.revoked &&
            msg.author_key === prev.author_key && msg.direction === prev.direction &&
            msg.external_source === prev.external_source && msg.day === prev.day &&
            msg.ms - prev.ms <= 300000;
    }

    about() {
        this.notification.add(_t("Versão Alpha. Caixas reais enviam mensagens de verdade."),
            { title: "Contact Center 0.8.1", type: "info" });
    }

    reply(msg) {
        const s = this.state;
        const draft = s.drafts[s.current?.id];
        if (s.busy || !draft || draft.note || !msg.quotable) return;
        draft.replyTo = msg.id;
        this.input.el?.focus();
    }

    async copyText(text) {
        try {
            await navigator.clipboard.writeText(text);
            this.notification.add(_t("Texto copiado."), { type: "success" });
        } catch {
            this.notification.add(_t("Selecione o texto e copie manualmente."), { type: "warning" });
        }
    }

    download(msg) {
        const link = document.createElement("a");
        link.href = mediaUrl(msg.id, msg.media) + "?download=1";
        link.download = msg.media.name;
        link.click();
    }

    forward(msg) {
        if (!this.state.busy && this.state.current) {
            const source = this.state.current.id;
            const close = this.addDialog(ForwardDialog, {
                source, message: msg, requestKey: operationKey(),
            }, { onClose: () => { this.forwarding = null; } });
            this.forwarding = { source, message: msg, close };
        }
    }

    quoteText(msg) {
        return msg.body || (msg.media && mediaLabel(msg.media)) || "";
    }

    submit() {
        const { current, drafts, busy } = this.state;
        const draft = current && drafts[current.id];
        if (busy || !draft || draft.recording || (!draft.body.trim() && !draft.file) || current.mode !== draft.mode) {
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
            if (!attempt || attempt.text !== text || attempt.reply_to !== draft.replyTo || attempt.file !== draft.file) {
                draft.attempt = { text, key: operationKey(), reply_to: draft.replyTo, destination: current.destination };
                if (draft.file) Object.assign(draft.attempt, { file: draft.file, voice: draft.voice });
            }
            return this.perform("send", draft.attempt);
        }
    }
}

Inbox.components = { ContactButton, MediaInput, MediaCard, Pager, Dropdown, DropdownItem };
Inbox.template = "contact_center_ui.Inbox";
registry.category("actions").add("contact_center_ui.inbox", Inbox);
