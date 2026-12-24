/** @odoo-module **/

import { Component, onWillUnmount, useEffect, useRef, useState } from "@odoo/owl";
import { deserializeDateTime } from "@web/core/l10n/dates";
import { _t } from "@web/core/l10n/translation";
import { useService } from "@web/core/utils/hooks";
import { mediaLabel } from "./media";

function initial() {
    return { query: "", term: "", favorites: false, cursors: [false], next: false, items: [], ids: [], target: 0, busy: false, error: "" };
}

export class HistorySearch extends Component {
    setup() {
        this.orm = useService("orm");
        this.dialog = useRef("dialog");
        this.list = useRef("list");
        this.s = useState(initial());
        this.ticket = 0;
        this.mediaLabel = mediaLabel;
        onWillUnmount(() => {
            this.ticket++;
            this.dialog.el.close();
        });
        // An authorized inbox refresh may remove a hit or change its text.
        useEffect(() => {
            if (this.dialog.el.open && (this.s.term || this.s.target || this.s.favorites)) this.load(false);
        }, () => [this.props.conversation]);
        useEffect(() => {
            if (this.props.focusId) {
                this.open(this.props.focusId);
                this.props.clearFocus?.();
            }
        }, () => [this.props.focusId]);
        useEffect(() => {
            if (this.s.busy || !this.moveFocus) return;
            this.moveFocus = false;
            const list = this.list.el;
            const item = list.querySelector('[data-message-id="' + this.anchor + '"]');
            if (item) item.scrollIntoView({ block: "center" });
            else list.scrollTop = 0;
            (item?.querySelector(".cc_history_context") || item || list).focus({ preventScroll: true });
        }, () => [this.s.busy, this.s.items]);
    }

    open(id = 0) {
        Object.assign(this.s, initial(), { target: id });
        this.dialog.el.showModal();
        if (id) return this.load();
    }

    close() {
        this.ticket++;
        this.dialog.el.close();
        Object.assign(this.s, initial());
    }

    search() {
        const term = this.s.query.trim();
        if (!term || this.s.busy) return;
        Object.assign(this.s, { term, cursors: [false], target: 0 });
        return this.load();
    }

    showFavorites(active) {
        if (this.s.busy) return;
        this.ticket++;
        Object.assign(this.s, initial(), { favorites: active, query: this.s.query });
        if (active) return this.load();
    }

    favoriteLabel(m) {
        return m.favorite ? _t("Remover dos favoritos") : _t("Adicionar aos favoritos");
    }

    async toggleFavorite(m) {
        const s = this.s;
        if (s.busy || m.revoked) return;
        const ticket = ++this.ticket;
        this.saving = ticket;
        this.reloadAfterSave = false;
        s.busy = true;
        try {
            const value = await this.orm.call("cc.inbox", "set_favorite", [
                this.props.conversation.id, m.id, !m.favorite,
            ]);
            if (ticket !== this.ticket) return;
            m.favorite = value;
            this.props.onFavorite(m.id, value);
            if (s.favorites && !s.target) {
                if (s.items.length === 1 && s.cursors.length > 1) s.cursors.pop();
                return this.load();
            }
            if (this.reloadAfterSave) {
                this.saving = 0;
                return this.load(false);
            }
        } catch {
            if (ticket === this.ticket) {
                Object.assign(s, { items: [], ids: [], next: false, error: _t("Mensagem indisponível. Atualize a conversa.") });
            }
        } finally {
            if (this.saving === ticket) this.saving = 0;
            if (ticket === this.ticket) s.busy = false;
        }
    }

    page(older) {
        if (older) this.s.cursors.push(this.s.next);
        else this.s.cursors.pop();
        return this.load();
    }

    context(id) {
        const previous = this.s.target;
        this.s.target = id;
        return this.load(true, id || previous);
    }

    async load(navigate = true, anchor = this.s.target) {
        // A passive read must not release the lock on a pending write.
        if (!navigate && this.saving === this.ticket) {
            this.reloadAfterSave = true;
            return;
        }
        const s = this.s;
        const { target, term } = s;
        const ticket = ++this.ticket;
        if (navigate) {
            Object.assign(s, { busy: true, items: [], error: "" });
            this.anchor = anchor;
            this.moveFocus = true;
        }
        const cid = this.props.conversation.id;
        try {
            let result;
            if (target) {
                result = { items: await this.orm.call("cc.inbox", "history_context", [cid, target, term || false]) };
            } else if (s.favorites) {
                result = await this.orm.call("cc.inbox", "list_favorites", [cid, s.cursors.at(-1)]);
            } else {
                result = await this.orm.call("cc.inbox", "search_history", [cid, term, s.cursors.at(-1)]);
            }
            if (ticket !== this.ticket) return;
            if (!target) {
                s.ids = result.items.map(m => m.id);
                s.next = result.next;
            }
            s.items = result.items.map(m => ({
                ...m, stamp: deserializeDateTime(m.date).toFormat("dd/MM/yyyy · HH:mm"),
            }));
            s.error = "";
        } catch {
            if (ticket !== this.ticket) return;
            Object.assign(s, { items: [], next: false, ids: [], error: target
                ? _t("Mensagem alterada ou indisponível.")
                : _t("Não foi possível pesquisar. Confira o acesso e o texto.") });
        } finally {
            if (ticket === this.ticket) s.busy = false;
        }
    }
}
HistorySearch.template = "contact_center_ui.HistorySearch";
HistorySearch.props = {
    conversation: Object, busy: { type: Boolean, optional: true },
    onFavorite: Function, focusId: { type: Number, optional: true }, clearFocus: { type: Function, optional: true },
};
