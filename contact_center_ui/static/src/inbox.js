/** @odoo-module **/

import { Component, onWillStart, onWillDestroy, useEffect, useExternalListener, useRef, useState } from "@odoo/owl";
import { deserializeDateTime } from "@web/core/l10n/dates";
import { _t } from "@web/core/l10n/translation";
import { Pager } from "@web/core/pager/pager";
import { registry } from "@web/core/registry";
import { useOwnedDialogs, useService } from "@web/core/utils/hooks";
import { GroupDirectory, GroupMention, ProfilePhoto, mentionsFor } from "./group_tools";
import { Interactive, Vote } from "./interactive";
import { Communication } from "./communication";
import { ContextPanel } from "./context";
import { useColumns } from "./columns";
import { Dropdown } from "@web/core/dropdown/dropdown";
import { DropdownItem } from "@web/core/dropdown/dropdown_item";
import { available, criteria, describe, PersonalFilters } from "./filters";
import { FileGallery } from "./files";
import { HistorySearch } from "./history_search";
import { mergeRefresh, shortcut, unchangedThread } from "./updates";
import { Movements, useFollowup } from "./followup";
import { useTextDraft } from "./drafts";
import { useImagePaste } from "./image_paste";
import { useQuickReplies } from "./quick_replies";
import { ForwardDialog } from "./forward";
import { MediaCard, MediaInput, checkAttachment, uploadFiles, mediaLabel, mediaUrl } from "./media";

function filters() {
    return {
        view: "all", box: 0, tags: [], kind: "", query: "",
        unread: false, due: false, drafts: false, reminders: false, start: "", end: "",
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

// The parent unmounts this button when access to this group is lost.
// Keep the provider snapshot in memory only while the dialog is open.
class GroupParticipants extends Component {
    setup() {
        this.orm = useService("orm");
        this.dialog = useRef("people");
        this.s = useState({ snapshot: null, query: "", limit: 100 });
        this.roles = {
            superadmin: _t("Superadministrador"),
            admin: _t("Administrador"),
            participant: _t("Participante"),
        };
    }

    async open() {
        if (this.props.busy || this.s.snapshot) return;
        this.s.snapshot = { busy: true };
        const snapshot = this.s.snapshot;
        this.dialog.el.showModal();
        try {
            const result = await this.orm.call("cc.inbox", "group_participants", [this.props.channelId]);
            if (snapshot !== this.s.snapshot) return;
            snapshot.error = result.error;
            snapshot.stamp = dateParts(result.as_of).stamp;
            snapshot.items = result.error ? [] : result.items;
        } catch {
            snapshot.error = _t("Não foi possível consultar o grupo. Confira a conexão e o acesso à caixa.");
        } finally {
            snapshot.busy = false;
        }
    }

    close() {
        this.dialog.el.close();
        Object.assign(this.s, { snapshot: null, query: "", limit: 100 });
    }

    search(event) {
        this.s.query = event.target.value;
        this.s.limit = 100;
        const list = this.dialog.el.querySelector("ul");
        if (list) list.scrollTop = 0;
    }

    get results() {
        const fold = name => name.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
        const query = fold(this.s.query.trim());
        const items = this.s.snapshot.items;
        return query ? items.filter(item => fold(item.name).includes(query)) : items;
    }
}
GroupParticipants.template = "contact_center_ui.GroupParticipants";
GroupParticipants.props = { channelId: Number, name: String, busy: Boolean };

class Inbox extends Component {
    setup() {
        this.orm = useService("orm");
        this.notification = useService("notification");
        this.addDialog = useOwnedDialogs();
        this.input = useRef("composerInput");
        this.inboxEl = useRef("ccRoot");
        // Run before the web client consumes Alt combinations on window.
        useExternalListener(document, "keydown", this.navigateKey);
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
            { id: "snoozed", name: _t("Adiadas"), icon: "hourglass-half" },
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
            filter: filters(), mobileTools: false, previous: null, showFilters: false, grouped: false, screen: "list",
            current: null, messages: [], gallery: false, movements: 0, groupDirectory: null, interaction: null, picker: "", busy: false,
            drafts: {}, error: false, start: { box: "", phone: "", error: "" },
        });
        this.columns = useColumns(this);
        this.quick = useQuickReplies(this);
        this.follow = useFollowup(this);
        this.textDraft = useTextDraft(this);
        this.imagePaste = useImagePaste(this);
        this.startDialog = useRef("startDialog");
        this.actionDialog = useRef("actionDialog");
        this.emojis = ["👍", "❤️", "😂", "😮", "😢", "🙏", "👏", "🎉", "🔥", "👎", "😍", "✅"];
        this.actionTitles = {
            authors: _t("Quem reagiu"), react: _t("Reagir à mensagem"),
            edit: _t("Editar mensagem"), delete: _t("Apagar mensagem?"),
        };
        this.actionStatus = {
            confirmed: _t("Alteração confirmada."),
            pending: _t("Alteração pendente. Aguarde a confirmação."),
            accepted: _t("Alteração aceita pelo provedor. Aguardando confirmação."),
            unknown: _t("Alteração incerta. Confira no aparelho antes de repetir."),
            failed: _t("Não foi possível aplicar a alteração."),
        };
        useEffect(() => {
            if (this.state.interaction) this.actionDialog.el?.showModal();
        }, () => [this.state.interaction]);
        useEffect(() => {
            // Never retain a stale preview or confirm after access or target changed.
            if (this.state.interaction && !this.validInteraction(this.state.interaction)) {
                this.state.interaction = null;
            }
        }, () => [this.state.current, this.state.messages]);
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
        }, () => [this.state.current, this.state.messages, this.state.screen, this.columns.current().open]);
        // A dialog must not keep a revoked message on screen after a bus refresh.
        useEffect(() => {
            const f = this.forwarding;
            if (!f) return;
            const c = this.state.current;
            const msg = this.state.messages.find(m => m.id === f.message.id);
            if (!c?.member || c.id !== f.source || c.resolved || c.blocked || c.mode !== "live"
                || c.box.provider !== f.provider || c.box.route_revision !== f.sourceRevision
                || !c.box.capabilities.includes("forward") || !msg?.forwardable
                || msg.body !== f.message.body || msg.media?.id !== f.message.media?.id) {
                f.close();
            }
        }, () => [this.state.current, this.state.messages]);
        // The bus carries a refresh hint only. The ORM rechecks access on every reload.
        const bus = useService("bus_service");
        let timer;
        this.pendingRefresh = null;
        const schedule = (delay, kind) => {
            this.pendingRefresh = mergeRefresh(this.pendingRefresh, kind);
            if (timer) return;
            timer = setTimeout(() => {
                timer = null;
                if (document.hidden) return;
                if (this.state.busy || this.background) {
                    schedule(250);
                    return;
                }
                const hint = this.pendingRefresh;
                this.pendingRefresh = null;
                this.background = this.refresh(undefined, "", false, true, hint)
                    .finally(() => { this.background = null; });
            }, delay);
        };
        const update = payload => schedule(350, payload?.list_only === true ? "list" : "full");
        const receipt = () => schedule(350, "receipt");
        this.refreshListSoon = () => schedule(180, "list");
        this.requestPage = (offset, delay) => {
            this.state.page = emptyPage(offset);
            this.state.searching = true;
            clearTimeout(timer);
            timer = null;
            schedule(delay, "list");
        };
        const onMessage = ({ detail }) => {
            for (const item of detail) {
                if (item.type === "cc.refresh") update(item.payload);
                if (item.type === "cc.receipt") receipt();
            }
        };
        if (bus.subscribe) {
            bus.subscribe("cc.refresh", update);
            bus.subscribe("cc.receipt", receipt);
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
            clearTimeout(this.wakeTimer);
            clearTimeout(timer);
            bus.removeEventListener("reconnect", update);
            document.removeEventListener("visibilitychange", onVisible);
            window.removeEventListener("focus", onVisible);
            if (bus.unsubscribe) {
                bus.unsubscribe("cc.refresh", update);
                bus.unsubscribe("cc.receipt", receipt);
            } else {
                bus.removeEventListener("notification", onMessage);
            }
        });
        onWillStart(() => this.refresh(this.props.action?.params?.channel_id));
    }

    filterBy(changes) {
        const s = this.state;
        if (!("query" in changes)) {
            s.previous = null;
        } else if (s.previous && !changes.query.trim()) {
            s.filter = { ...s.previous, query: "" };
            s.previous = null;
        }
        if (changes.view && changes.view !== "agent") delete s.filter.agent;
        Object.assign(s.filter, changes);
        this.requestPage(0, "query" in changes ? 250 : 0);
    }

    // Only the current query travels between scopes. Never restore old rows or permissions.
    useCriteria(next, broaden = false) {
        const s = this.state;
        s.previous = broaden ? s.previous || criteria(s.filter) : null;
        s.filter = { ...next, query: s.filter.query };
        s.showFilters = false;
        this.requestPage(0, 0);
    }

    searchAcross(view) {
        this.useCriteria({ ...filters(), view }, true);
    }

    clearFilters() {
        this.state.previous = null;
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

    get filterAgents() {
        const { agents, boxes, filter, me } = this.state;
        const box = boxes.find(b => b.id === filter.box);
        return agents.filter(a => a.id !== me && (!filter.box || box?.user_ids.includes(a.id)));
    }

    selectAgent(event) {
        const agent = Number(event.target.value);
        if (agent && agent !== this.state.me) this.filterBy({ view: "agent", agent });
        else this.filterBy({ view: agent ? "mine" : "all" });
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
        const { view, box, tags, kind, start, end, unread, due } = filter;
        const narrow = !["all", "archived", "snoozed"].includes(view)
            || box || tags.length || kind || start || end || unread || due || filter.drafts || filter.reminders;
        return {
            ...page, groups, current, narrow, title: view === "agent" ? _t("Por atendente") : this.views.find(item => item.id === view).name,
            summary: describe(filter, this.views, this.state),
        };
    }

    get availableBoxes() {
        return this.state.boxes.filter(box => box.can_start && box.capabilities.includes("start"));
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
        if (s.busy || !form.phone.trim() || !this.availableBoxes.some(box => String(box.id) === form.box)) {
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
            s.previous = null;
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
        const { me, boxes, agents, labels, conversations, focus, draft_ids, next_wake, ...facets } =
            await this.orm.call("cc.inbox", "get_panel", [focusId || false, { ...s.filter }, page.offset, draftIds]);
        // The server computes the nearest personal deadline, including rows outside this page.
        clearTimeout(this.wakeTimer);
        if (next_wake > 0) {
            this.wakeTimer = setTimeout(this.refreshListSoon, Math.min(next_wake * 1000 + 250, 2e9));
        }
        const byId = new Map(boxes.map(box => [box.id, box]));
        for (const box of boxes) box.capabilities ??= [];
        const decorate = row => {
            const box = byId.get(row.box_id);
            const member = row.member_ids.includes(me);
            const views = ["all"];
            if (s.filter.agent && row.member_ids.includes(s.filter.agent)) views.push("agent");
            if (row.resolved) {
                views.push("resolved");
            } else if (member) {
                views.push("mine");
            } else if (!row.member_ids.length) {
                views.push("queue");
            }
            return {
                ...row, ...dateParts(row.date), member,
                mode: row.read_only ? "observe" : box.mode,
                views: row.archived ? ["archived"] : row.snoozed_until ? ["snoozed"] : views,
                wake: row.snoozed_until && dateParts(row.snoozed_until).stamp,
                box,
                labels: labels.filter(label => row.tag_ids.includes(label.id)),
                initials: row.kind === "group" ? "#" :
                    (row.contact?.name || row.name).trim().split(/\s+/).slice(0, 2).map(word => word[0]).join("").toUpperCase(),
            };
        };
        const rows = conversations.map(decorate);
        const selected = focus ? decorate(focus) : rows.find(row => row.id === focusId);
        agents.sort((a, b) => a.name.localeCompare(b.name) || a.id - b.id);
        if (s.movements !== selected?.id) s.movements = 0;
        if (s.groupDirectory && s.groupDirectory.channelId && s.groupDirectory.channelId !== selected?.id) {
            s.groupDirectory = null;
        }
        Object.assign(s, { me, boxes, agents, labels });
        // If the operator changed filters during the RPC, only the next read
        // may populate the list. Still revalidate the open chat and its drafts.
        if (s.page === page) {
            // A revoked box or tag must never turn into "all" or partial results.
            s.page = available(s.filter, s) ? { ...facets, rows } : { ...emptyPage(), unavailable: true };
            s.searching = false;
        }
        for (const id of draftIds) {
            const draft = s.drafts[id];
            const row = id === focusId ? selected : rows.find(item => item.id === id);
            if (!draft || !draft_ids.includes(id) || (row && (row.mode !== draft.mode || row.episode_id !== draft.episode))
                || (id !== focusId && !draft.body && !draft.file && !draft.replyTo && !draft.attempt && !draft.recording)) {
                delete s.drafts[id];
            }
        }
        return selected;
    }

    toggleContext() {
        this.rememberPosition();
        this.columns.toggle();
    }

    async contactChanged(id) {
        if (this.state.current?.id === id) {
            await this.refresh(id);
        }
    }

    select(row) {
        return this.refresh(row.id);
    }

    setPriority(c, select) {
        const next = select.value;
        // Keep the confirmed value visible until the server accepts the change.
        select.value = c.priority;
        if (next !== c.priority) return this.refresh(c.id, "set_priority", [c.episode_id, next, c.priority]);
    }

    async perform(action, value = false) {
        if (action === "resolve" || action === "read" || action === "reopen") {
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

    async refreshReceipts() {
        const { current, messages } = this.state;
        if (current?.kind !== "direct") return true;
        if (!current.box.capabilities.includes("receipts")) return false;
        const pending = messages.filter(m => m.direction === "out" && !m.revoked && (
            ["accepted", "sent", "delivered"].includes(m.state) ||
            (m.state === "read" && ["voice", "audio"].includes(m.media?.kind))
        ));
        // Validate all pages before updating any bubble. A missing target or
        // changed scope requires the same full refresh as an ordinary bus hint.
        const states = new Map();
        for (let offset = 0; offset < pending.length; offset += 500) {
            const ids = pending.slice(offset, offset + 500).map(m => m.id);
            const rows = await this.orm.call("cc.inbox", "get_receipt_states", [current.id, ids]);
            if (!rows || rows.length !== ids.length) return false;
            if (this.pendingRefresh === "full") return true;
            for (const [id, state] of rows) states.set(id, state);
        }
        const order = ["accepted", "sent", "delivered", "read", "played"];
        if (pending.some(m => order.indexOf(states.get(m.id)) < order.indexOf(m.state))) return false;
        for (const msg of pending) {
            msg.state = states.get(msg.id);
            if (["delivered", "read", "played"].includes(msg.state)) msg.can_check = false;
        }
        return true;
    }

    get linkPreview() {
        const c = this.state.current;
        const d = this.state.drafts[c?.id];
        if (!d || d.note || d.replyTo || d.file || d.recording || !c?.latest_id ||
            !c.destination || c.blocked || !c.box.capabilities.includes("link") || c.mode !== "live") return;
        const urls = d.body.match(/https?:\/\/[^\s]+/gi);
        const url = urls?.[0];
        if (!url || urls.length !== 1 || url.length > 2048 || d.noPreview === url ||
            !d.body.split(/\s+/).includes(url) || /[\\<>"']|[.,;!)]$/.test(url)) return;
        const match = /^https:\/\/((?:[a-z0-9][a-z0-9-]{0,62}\.)+[a-z]{2,63})(?:[/?#]|$)/i.exec(url);
        if (!match || match[1].length > 253 || /\.(?:local|internal|lan|localhost)$/i.test(match[1]) ||
            mentionsFor(d).length) return;
        return { url, host: match[1].toLowerCase() };
    }

    async refresh(id = this.state.current?.id, action = "", value = false, passive = false, hint = "full") {
        const s = this.state;
        if (s.busy) return;
        const posting = action === "send" || action === "note";
        const original = s.drafts[id];
        if (!passive && (id !== s.current?.id || action === "set_snooze")) this.textDraft.flush();
        // Lock the draft before waiting for any passive reload in progress.
        if (!passive) {
            this.quick.close();
            this.imagePaste.cancel();
            s.busy = true;
        }
        try {
            if (this.background) {
                await this.background;
                if (action && s.current?.id !== id) return;
            }
            if (hint === "receipt" && await this.refreshReceipts()) return;
            if (action || s.current?.id !== id) s.picker = "";
            if (s.current?.id !== id) {
                s.mobileTools = false;
                this.columns.state.overlay = false;
                this.columns.state.menu = false;
            }
            s.error = false;
            if (action) {
                if (posting && (!original || s.drafts[id] !== original)) return;
                const params = await this.textDraft.prepare(id, action);
                if (!params) return;
                if (action === "set_priority" || action === "set_snooze") {
                    await this.orm.call("cc.inbox", action, [id, ...value]);
                } else if (action === "send" && value?.file) {
                    await uploadFiles(id, s.drafts[id], operationKey);
                } else {
                    await this.orm.call("cc.inbox", "perform", [id, action, value], params);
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
            if (!row || (action && action !== "reopen" && !row.views.includes(s.filter.view))) {
                s.gallery = false;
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
            if (s.drafts[id] && (s.drafts[id].episode !== row.episode_id || !row.member)) delete s.drafts[id];
            const loadDraft = row.member && !row.resolved && !s.drafts[id];
            // The authorized panel has already revalidated the open channel.
            // A new preview elsewhere cannot change a bubble here.
            if (!loadDraft && ((keep && hint === "list") || ["pin", "unpin", "set_priority", "set_snooze"].includes(action))
                && unchangedThread(s.current, row, s.messages)) {
                this.rememberPosition();
                s.current = row;
                return;
            }
            let loaded;
            do {
                const size = Math.min(500, Math.max(50, needed - messages.length));
                const [page, draft] = await Promise.all([
                    this.orm.call("cc.inbox", "get_messages", [id, messages[0]?.id || false, size]),
                    loadDraft && !loaded ? this.textDraft.load(row) : null,
                ]);
                if (draft) loaded = draft;
                more = page.length === size;
                messages = page.concat(messages);
            } while (more && messages.length < needed);
            if (keep) this.rememberPosition();
            s.messages = messages.map(msg => ({ ...msg, ...dateParts(msg.date) }));
            s.hasOlder = more;
            s.current = row;
            if (!passive) s.screen = "chat";
            if (action === "send" && row.mode === "live" && row.box.capabilities.includes("receipts") && messages.at(-1)?.can_check) {
                this.refreshSoon();
            }
            if (loaded) s.drafts[id] = loaded;
        } catch (error) {
            if (action && ["odoo.exceptions.UserError", "odoo.exceptions.ValidationError"].includes(error.data?.name)) {
                s.picker = "";
                if (posting) await this.textDraft.checkRevision(id);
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
                current: null, messages: [], gallery: false, movements: 0, groupDirectory: null, screen: "list", error: true,
                page: emptyPage(), boxes: [], agents: [], labels: [], searching: false, showFilters: false,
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
            msg.episode_id === prev.episode_id && msg.author_key === prev.author_key && msg.direction === prev.direction &&
            msg.external_source === prev.external_source && msg.day === prev.day &&
            msg.ms - prev.ms <= 300000;
    }

    navigateKey(event) {
        const target = shortcut(event);
        const s = this.state;
        if (!target || s.busy || s.showFilters || document.querySelector("dialog[open], .modal.show, .dropdown-menu.show")) return;
        const c = s.current;
        if ((target === "composer" && !this.input.el) || (target === "history" && !c)) return;
        if (s.drafts[c?.id]?.recording) return;
        event.preventDefault();
        event.stopPropagation();
        this.quick.close();
        if (target === "list" || target === "alerts") {
            s.screen = "list";
            if (target === "alerts") this.follow.open();
        } else {
            s.screen = "chat";
        }
        // Wait for the mobile screen to become visible.
        window.requestAnimationFrame(() => {
            if (!this.inboxEl.el) return;
            if (target === "list") this.inboxEl.el.querySelector(".cc_list input[type=search]")?.focus();
            if (target === "composer" && c === s.current) this.input.el?.focus();
            if (target === "history" && c === s.current) this.inboxEl.el.querySelector(".cc_open_history")?.click();
        });
    }

    showFavorite(id, value) {
        const message = this.state.messages.find(item => item.id === id);
        if (message) message.favorite = value;
    }

    async favorite(msg) {
        const s = this.state;
        if (s.busy || !s.current || msg.revoked) return;
        const id = s.current.id;
        s.busy = true;
        try {
            if (this.background) await this.background;
            const current = s.messages.find(item => item.id === msg.id);
            if (s.current?.id !== id || !current || current.revoked) return;
            current.favorite = await this.orm.call("cc.inbox", "set_favorite", [id, msg.id, !msg.favorite]);
        } catch {
            this.notification.add(_t("Confira o acesso a esta mensagem."), { type: "warning" });
            this.refreshSoon();
        } finally {
            s.busy = false;
        }
    }

    shortcuts() {
        this.notification.add(
            _t("Alt+B busca na lista · Alt+H pesquisa na conversa · Alt+M foca o texto · Alt+L abre os alertas."),
            { title: _t("Atalhos de teclado"), type: "info", sticky: true });
    }

    about() {
        this.notification.add(_t("Versão Alpha. Caixas reais enviam mensagens de verdade."),
            { title: _t("Central de Atendimento"), type: "info" });
    }

    reply(msg) {
        const s = this.state;
        const draft = s.drafts[s.current?.id];
        if (s.busy || !draft || draft.note || !msg.quotable || !s.current.box.capabilities.includes("reply")) return;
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

    canInteract(msg, action) {
        const c = this.state.current;
        const draft = this.state.drafts[c?.id];
        return c?.member && !c.resolved && !c.blocked && c.mode === "live" && c.destination
            && draft && !draft.note && !draft.recording && !msg.revoked && msg.direction !== "note"
            && c.box.capabilities.includes(action) && msg["can_" + action];
    }

    validInteraction({ channelId, provider, routeRevision, destination, message, action }) {
        const c = this.state.current;
        if (c?.id !== channelId || c.box.provider !== provider || c.box.route_revision !== routeRevision
            || c.destination !== destination) return false;
        const msg = this.state.messages.find(m => m.id === message.id);
        if (!msg || msg.revoked || msg.body !== message.body || msg.media?.id !== message.media?.id) {
            return false;
        }
        if (action === "authors") {
            return JSON.stringify(msg.reactions) === JSON.stringify(message.reactions);
        }
        return this.canInteract(msg, action) && (action !== "react" ||
            msg.reactions?.find(r => r.mine)?.emoji === message.reactions?.find(r => r.mine)?.emoji);
    }

    interact(message, action) {
        const s = this.state;
        if (s.busy || !s.current || s.interaction) return;
        const interaction = {
            channelId: s.current.id, provider: s.current.box.provider, routeRevision: s.current.box.route_revision,
            destination: s.current.destination, message, action,
            text: message.body, key: operationKey(),
            mine: message.reactions?.find(r => r.mine)?.emoji,
        };
        if (this.validInteraction(interaction)) s.interaction = interaction;
    }

    async confirmInteraction(value) {
        const s = this.state;
        const a = s.interaction;
        if (s.busy || !a || a.action === "authors") return;
        s.busy = true;
        try {
            if (this.background) await this.background;
            if (s.interaction !== a || !this.validInteraction(a)) return;
            const result = await this.orm.call("cc.inbox", "message_action", [
                a.channelId, a.message.id, a.action, value, a.key, a.action === "react" ? null : a.message.body, a.provider, a.routeRevision,
            ]);
            const warning = !["accepted", "pending", "confirmed"].includes(result);
            this.notification.add(this.actionStatus[result] || this.actionStatus.unknown, {
                type: warning ? "warning" : "info", sticky: warning,
            });
        } catch (error) {
            this.notification.add(error.data?.message || this.actionStatus.unknown,
                { type: "warning", sticky: true });
        } finally {
            s.interaction = null;
            s.busy = false;
            this.refreshSoon();
        }
    }

    forward(msg) {
        if (!this.state.busy && msg.forwardable && this.state.current?.box.capabilities.includes("forward")) {
            const source = this.state.current.id;
            const { provider, route_revision: sourceRevision } = this.state.current.box;
            const close = this.addDialog(ForwardDialog, {
                source, provider, sourceRevision, message: msg, requestKey: operationKey(),
            }, { onClose: () => { this.forwarding = null; } });
            this.forwarding = { source, provider, sourceRevision, message: msg, close };
        }
    }

    quoteText(msg) {
        return msg.body || (msg.media && mediaLabel(msg.media)) || "";
    }

    confirmRoute() {
        const { current, drafts, busy } = this.state;
        const draft = drafts[current?.id];
        if (!draft || busy || draft.recording || current.mode !== "live") return;
        draft.routeRevision = current.box.route_revision;
        // Keep the idempotency key if the previous request may have reached the server.
        if (draft.attempt) {
            draft.attempt.route_revision = draft.routeRevision;
            draft.attempt.provider = current.box.provider;
        }
    }

    submit() {
        const { current, drafts, busy } = this.state;
        const draft = current && drafts[current.id];
        if (busy || draft?.saveState === "conflict" || this.quick.state.inserting || this.imagePaste.state.pending || !draft || draft.recording
            || (!draft.body.trim() && !draft.file) || current.mode !== draft.mode) {
            return;
        }
        const text = draft.body.trim();
        if (draft.note) {
            return this.perform("note", this.follow.note(draft, text));
        }
        if (draft.mode === "simulation") {
            return this.perform("send", text);
        }
        if (draft.mode === "live" && !current.blocked && current.destination) {
            if (!draft.routeRevision || draft.routeRevision !== current.box.route_revision) return;
            if (text && (draft.videoNote || draft.file?.type === "image/webp")) {
                return this.notification.add(_t("Figurinha e nota de vídeo não admitem legenda."), { type: "warning" });
            }
            const mentions = mentionsFor(draft);
            const { capabilities } = current.box;
            if ((!draft.file && !capabilities.includes("text")) || (draft.replyTo && !capabilities.includes("reply"))
                || (mentions.length && !capabilities.includes("mentions"))) {
                return this.notification.add(_t("Essa ação não está disponível nesta caixa."), { type: "warning" });
            }
            if (draft.file) {
                const kind = draft.voice ? "voice" : draft.videoNote ? "ptv" : undefined;
                const problem = checkAttachment(draft, draft.file, current.box, kind);
                if (problem) return this.notification.add(problem, { type: "warning" });
            }
            if (draft.file && mentions.length) {
                return this.notification.add(_t("Remova a menção ou o anexo para enviar."), { type: "warning" });
            }
            const link = this.linkPreview;
            const attempt = draft.attempt;
            if (!attempt || attempt.link_url !== link?.url || attempt.text !== text || attempt.reply_to !== draft.replyTo || attempt.file !== (draft.file || undefined)
                || !!attempt.videoNote !== !!draft.videoNote || JSON.stringify(mentions) !== JSON.stringify(attempt.mentions || [])) {
                draft.attempt = { text, key: operationKey(), reply_to: draft.replyTo,
                    destination: current.destination, provider: current.box.provider, route_revision: draft.routeRevision };
                if (draft.file) Object.assign(draft.attempt, { file: draft.file, voice: draft.voice, videoNote: draft.videoNote });
                else if (mentions.length) draft.attempt.mentions = mentions;
                else if (link) draft.attempt.link_url = link.url;
            }
            return this.perform("send", draft.attempt);
        }
    }
}

Inbox.components = {
    HistorySearch, Movements,
    GroupDirectory, GroupMention, ProfilePhoto, Interactive, Vote, Communication,
    PersonalFilters, GroupParticipants, FileGallery, ContextPanel, MediaInput, MediaCard, Pager, Dropdown, DropdownItem,
};
Inbox.template = "contact_center_ui.Inbox";
registry.category("actions").add("contact_center_ui.inbox", Inbox);
