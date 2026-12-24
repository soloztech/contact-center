/** @odoo-module **/

import { Component, useEffect, useRef, useState } from "@odoo/owl";
import { useService } from "@web/core/utils/hooks";
import { _t } from "@web/core/l10n/translation";

function useSend(component) {
    const orm = useService("orm");
    const notification = useService("notification");
    const state = useState({ pending: false });
    return {
        state,
        async submit(destination, data) {
            const { busy, conversation: c, refresh } = component.props;
            if (busy || state.pending || !destination || c.destination !== destination) return false;
            const bytes = crypto.getRandomValues(new Uint8Array(16));
            const key = Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("");
            state.pending = true;
            try {
                await orm.call("cc.inbox", "send_interactive", [c.id, destination, key, data]);
                notification.add(_t("Envio solicitado. Aguarde a confirmação do WhatsApp."), { type: "info" });
            } catch (error) {
                notification.add(error.data?.message || _t("Envio incerto. Confira a conversa antes de repetir."),
                    { type: "warning", sticky: true });
                return !error.data?.message;
            } finally {
                state.pending = false;
                refresh();
            }
            return true;
        },
    };
}

export class Interactive extends Component {
    setup() {
        this.send = useSend(this);
        this.dialog = useRef("dialog");
        this.file = useRef("file");
        this.state = useState({ kind: "poll", form: {}, reading: false, error: "" });
    }

    get busy() {
        return this.props.busy || this.send.state.pending || this.state.reading;
    }

    open() {
        if (this.busy) return;
        this.destination = this.props.conversation.destination;
        this.state.kind = "poll";
        this.reset();
        this.dialog.el.showModal();
    }

    reset() {
        Object.assign(this.state.form, {
            title: "", options: "", multiple: false, phone: "", latitude: "", longitude: "",
            description: "", start: "", end: "", location: "", url: "",
        });
        this.state.error = "";
    }

    async submit() {
        if (this.busy) return;
        const { kind, form } = this.state;
        const data = { kind, title: form.title, description: form.description };
        if (kind === "poll" || kind === "list") {
            data.options = form.options.split("\n").map(s => s.trim()).filter(Boolean);
            data.multiple = form.multiple;
        } else if (kind === "contact") {
            data.phone = form.phone.replace(/[\s().-]/g, "");
        } else if (kind === "location") {
            data.latitude = Number(form.latitude);
            data.longitude = Number(form.longitude);
        } else if (kind === "event") {
            data.start = new Date(form.start).getTime() / 1000;
            if (form.end) data.end = new Date(form.end).getTime() / 1000;
            data.location = form.location;
        } else if (kind === "link") {
            const file = this.file.el.files[0];
            if (!file || file.size > 256 * 1024) {
                this.state.error = _t("Escolha uma miniatura de até 256 KiB.");
                return;
            }
            this.state.reading = true;
            try {
                const reader = new FileReader();
                data.image = await new Promise((resolve, reject) => {
                    reader.onload = () => resolve(reader.result.split(",")[1]);
                    reader.onerror = reject;
                    reader.readAsDataURL(file);
                });
            } catch {
                this.state.error = _t("Não foi possível ler o arquivo.");
                return;
            } finally {
                this.state.reading = false;
            }
            data.url = form.url;
        }
        if (await this.send.submit(this.destination, data)) this.dialog.el?.close();
    }
}
Interactive.template = "contact_center_ui.Interactive";
Interactive.props = { conversation: Object, busy: Boolean, refresh: Function };

export class Vote extends Component {
    setup() {
        this.send = useSend(this);
        this.state = useState({ selection: null });
        useEffect(() => {
            this.state.selection = null;
        }, () => [JSON.stringify(this.props.message.poll.selected), this.props.conversation.destination]);
    }

    get selected() {
        return this.state.selection || this.props.message.poll.selected;
    }

    get changed() {
        const old = this.props.message.poll.selected;
        return old.length !== this.selected.length || this.selected.some(name => !old.includes(name));
    }

    toggle(name) {
        const { multiple } = this.props.message.poll;
        this.state.selection = this.selected.includes(name)
            ? this.selected.filter(item => item !== name)
            : multiple ? [...this.selected, name] : [name];
    }

    async vote() {
        const { message, conversation } = this.props;
        if (!this.changed || !message.poll.can_vote) return;
        if (await this.send.submit(conversation.destination, {
            kind: "vote", votes: [...this.selected], message_id: message.id,
        })) this.state.selection = null;
    }
}
Vote.template = "contact_center_ui.Vote";
Vote.props = { conversation: Object, message: Object, busy: Boolean, refresh: Function };
