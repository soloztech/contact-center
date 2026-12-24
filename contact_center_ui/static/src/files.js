/** @odoo-module **/

import { Component, onMounted, onWillUnmount, useEffect, useRef, useState } from "@odoo/owl";
import { deserializeDateTime } from "@web/core/l10n/dates";
import { _t } from "@web/core/l10n/translation";
import { useService } from "@web/core/utils/hooks";
import { MediaCard, mediaLabel, sizeLabel } from "./media";

function filters() {
    return { kind: "", start: "", end: "" };
}

export class FileGallery extends Component {
    setup() {
        this.orm = useService("orm");
        this.dialog = useRef("gallery");
        this.list = useRef("list");
        this.query = filters();
        this.s = useState({
            filter: filters(), cursors: [false], target: 0,
            items: [], more: false, preview: 0, busy: true, error: "",
        });
        this.ticket = 0;
        this.mediaLabel = mediaLabel;
        this.sizeLabel = sizeLabel;
        this.icons = {
            image: "fa-file-image-o", audio: "fa-file-audio-o", voice: "fa-microphone",
            pdf: "fa-file-pdf-o", video: "fa-file-video-o",
        };
        onMounted(() => this.dialog.el.showModal());
        onWillUnmount(() => {
            this.ticket++;
            this.dialog.el.close();
        });
        // Inbox replaces the authorized conversation after each bus/focus refresh.
        // Revalidate only the visible page, never query when the dialog is closed.
        useEffect(() => {
            this.load(false);
        }, () => [this.props.conversation]);
        useEffect(() => {
            if (this.s.busy || !this.moveFocus) return;
            this.moveFocus = false;
            const list = this.list.el;
            const item = list.querySelector('[data-message-id="' + this.anchor + '"]');
            if (item) {
                item.scrollIntoView({ block: "center" });
                (item.querySelector(".cc_show_original") || item).focus({ preventScroll: true });
            } else {
                list.scrollTop = 0;
                list.focus({ preventScroll: true });
            }
        }, () => [this.s.busy, this.s.items]);
    }

    async load(navigate = true) {
        const s = this.s;
        const ticket = ++this.ticket;
        const channel = this.props.conversation.id;
        const { kind, start, end } = this.query;
        if (navigate) {
            Object.assign(s, { busy: true, items: [], more: false, preview: 0 });
            this.moveFocus = true;
        }
        try {
            const result = s.target
                ? { items: await this.orm.call("cc.inbox", "message_context", [channel, s.target]) }
                : await this.orm.call("cc.inbox", "get_files", [
                    channel, kind, start, end, s.cursors.at(-1),
                ]);
            if (ticket !== this.ticket) return;
            if (s.target && !result.items.some(m => m.id === s.target && !m.revoked && m.media?.id)) {
                throw new Error("Unavailable file");
            }
            s.error = "";
            s.more = result.more && result.next;
            s.items = result.items.map(m => ({
                ...m, stamp: deserializeDateTime(m.date).toFormat("dd/MM/yyyy · HH:mm"),
            }));
            if (!s.items.some(m => m.id === s.preview && m.media?.id)) s.preview = 0;
        } catch {
            if (ticket !== this.ticket) return;
            Object.assign(s, {
                items: [], more: false, preview: 0,
                error: s.target ? _t("Mensagem indisponível. Volte aos arquivos.") :
                    _t("Não foi possível consultar os arquivos. Confira o acesso e os filtros."),
            });
        } finally {
            if (ticket === this.ticket) s.busy = false;
        }
    }

    filter(clear = false) {
        if (clear) this.s.filter = filters();
        this.query = { ...this.s.filter };
        this.s.cursors = [false];
        this.anchor = 0;
        return this.load();
    }

    page(older) {
        if (older) this.s.cursors.push(this.s.more);
        else this.s.cursors.pop();
        this.anchor = 0;
        return this.load();
    }

    context(id) {
        this.anchor = id || this.s.target;
        this.s.target = id;
        return this.load();
    }
}
FileGallery.template = "contact_center_ui.FileGallery";
FileGallery.components = { MediaCard };
FileGallery.props = { conversation: Object, close: Function, download: Function };
