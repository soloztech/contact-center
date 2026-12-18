/** @odoo-module **/

import { Component, onWillDestroy, useEffect, useRef, useState } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { useService } from "@web/core/utils/hooks";

export function mediaLabel(m) {
    return { voice: _t("Mensagem de voz"), audio: _t("Áudio"), image: _t("Imagem"),
        pdf: _t("Documento PDF"), video: _t("Vídeo") }[m.kind] || _t("Arquivo");
}

function sizeLabel(bytes) {
    return bytes < 1048576 ? Math.ceil(bytes / 1024) + " KB" : (bytes / 1048576).toFixed(1) + " MB";
}

export class MediaCard extends Component {
    setup() {
        this.s = useState({ preview: false, failed: false });
    }
    get label() { return mediaLabel(this.props.media); }
    get size() { return sizeLabel(this.props.media.size); }
    get status() {
        return { pending: _t("Recebendo arquivo…"), too_large: _t("Acima de 8 MiB"),
            failed: _t("Falha na captura"), expired: _t("Mídia expirada"),
            unsupported: _t("Formato não suportado") }[this.props.media.state] || _t("Arquivo indisponível");
    }
    get url() {
        const { messageId, media } = this.props;
        if (media.state !== "ready" || !media.id) return "";
        return "/contact-center/media/" + messageId + "/" + media.id;
    }
}
MediaCard.template = "contact_center_ui.MediaCard";
MediaCard.props = { messageId: Number, media: Object };

export async function upload(id, attempt) {
    const form = new FormData();
    form.append("csrf_token", odoo.csrf_token);
    form.append("channel_id", id);
    form.append("file", attempt.file);
    form.append("voice", attempt.voice ? "1" : "0");
    form.append("reply_to", attempt.reply_to || "");
    for (const key of ["key", "text", "destination"]) form.append(key, attempt[key]);
    const response = await fetch("/contact-center/media/send", {
        method: "POST", body: form, credentials: "same-origin", redirect: "error",
    });
    const result = await response.json();
    if (!response.ok || !result.ok) {
        const error = new Error(result.error || _t("Envio não confirmado."));
        error.data = { name: response.status === 403 ? "odoo.exceptions.AccessError" : "odoo.exceptions.UserError",
            message: error.message };
        throw error;
    }
}

export class MediaInput extends Component {
    setup() {
        this.notify = useService("notification");
        this.picker = useRef("picker");
        this.preview = useRef("preview");
        this.mic = navigator.mediaDevices?.getUserMedia && window.MediaRecorder;
        onWillDestroy(() => {
            this.gone = true;
            this.stop(true);
        });
        useEffect(() => {
            const player = this.preview.el;
            if (player && this.props.draft.file) {
                const url = URL.createObjectURL(this.props.draft.file);
                player.src = url;
                return () => URL.revokeObjectURL(url);
            }
        }, () => [this.props.draft.file, this.preview.el]);
    }
    get size() { return sizeLabel(this.props.draft.file.size); }
    select(file, voice = false) {
        if (!file) return;
        if (!file.size || file.size > 5 * 1024 * 1024 || this.props.draft.body.trim().length > 1024) {
            this.notify.add(_t("Envie até 5 MiB e use no máximo 1.024 caracteres na legenda."), { type: "warning" });
            return;
        }
        Object.assign(this.props.draft, { file, voice, attempt: null });
    }
    pick(ev) {
        this.select(ev.target.files[0]);
        ev.target.value = "";
    }
    remove() {
        Object.assign(this.props.draft, { file: null, voice: false, attempt: null });
    }
    async record() {
        const draft = this.props.draft;
        if (draft.recording || draft.file || draft.body.trim()) return;
        draft.recording = true;
        const request = this.request = {};
        try {
            const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
            if (this.gone || request !== this.request) {
                stream.getTracks().forEach(t => t.stop());
                return;
            }
            this.stream = stream;
            const mimeType = ["audio/ogg;codecs=opus", "audio/webm;codecs=opus", "audio/mp4"]
                .find(t => MediaRecorder.isTypeSupported(t));
            if (!mimeType) throw new Error();
            const recorder = this.recorder = new MediaRecorder(stream, { mimeType });
            const chunks = [];
            recorder.ondataavailable = ev => chunks.push(ev.data);
            recorder.onerror = () => {
                if (this.request === request) this.stop(true);
            };
            recorder.onstop = () => {
                if (this.gone || this.request !== request) return;
                clearTimeout(this.timer);
                stream.getTracks().forEach(t => t.stop());
                this.recorder = this.stream = this.request = null;
                draft.recording = false;
                this.select(new File(chunks, "voz", { type: mimeType }), true);
            };
            recorder.start();
            this.timer = setTimeout(() => this.stop(false), 120000);
        } catch {
            if (this.gone || request !== this.request) return;
            this.stop(true);
            this.notify.add(_t("Microfone indisponível. Confira a permissão do navegador."), { type: "warning" });
        }
    }
    stop(cancel) {
        clearTimeout(this.timer);
        if (cancel || !this.recorder) {
            this.request = null;
            this.props.draft.recording = false;
        }
        if (this.recorder?.state === "recording") this.recorder.stop();
        this.stream?.getTracks().forEach(t => t.stop());
        this.recorder = this.stream = null;
    }
}
MediaInput.template = "contact_center_ui.MediaInput";
MediaInput.props = { draft: Object, busy: Boolean };
