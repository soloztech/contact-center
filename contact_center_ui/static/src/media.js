/** @odoo-module **/

import { Component, onWillDestroy, useEffect, useRef, useState } from "@odoo/owl";
import { loadJS } from "@web/core/assets";
import { _t } from "@web/core/l10n/translation";
import { useService } from "@web/core/utils/hooks";

export function mediaLabel(m) {
    return { voice: _t("Mensagem de voz"), audio: _t("Áudio"), image: _t("Imagem"),
        pdf: _t("Documento PDF"), video: _t("Vídeo") }[m.kind] || _t("Arquivo");
}

function sizeLabel(bytes) {
    return bytes < 1048576 ? Math.ceil(bytes / 1024) + " KB" : (bytes / 1048576).toFixed(1) + " MB";
}

export function mediaUrl(messageId, media) {
    return media.state === "ready" && media.id ? "/contact-center/media/" + messageId + "/" + media.id : "";
}

export class MediaCard extends Component {
    setup() {
        this.s = useState({ visible: false, failed: false, thumbnail: false, open: false });
        this.viewer = useRef("viewer");
        const card = useRef("card");
        const canvas = useRef("thumbnail");
        useEffect(() => {
            const m = this.props.media;
            if (!this.url || !(m.kind === "image" || (m.kind === "pdf" && m.size <= 1048576))) return;
            const watch = new IntersectionObserver(([entry]) => {
                if (!entry.isIntersecting) return;
                watch.disconnect();
                this.s.visible = true;
                if (m.kind === "pdf") this.firstPage(canvas.el);
            });
            watch.observe(card.el);
            return () => watch.disconnect();
        }, () => [this.url]);
        onWillDestroy(() => {
            this.gone = true;
            this.pdf?.destroy();
        });
    }

    async firstPage(canvas) {
        // Use only the PDF.js shipped with web. Failure leaves the compact file card usable.
        try {
            await loadJS("/web/static/lib/pdfjs/build/pdf.js");
            const lib = window.pdfjsLib;
            if (this.gone || !lib) return;
            lib.GlobalWorkerOptions.workerSrc = "/web/static/lib/pdfjs/build/pdf.worker.js";
            this.pdf = lib.getDocument({
                url: this.url, isEvalSupported: false, maxImageSize: 4000000,
            });
            const doc = await this.pdf.promise;
            const page = await doc.getPage(1);
            if (this.gone) return;
            const { width, height } = page.getViewport({ scale: 1 });
            const viewport = page.getViewport({ scale: Math.min(120 / width, 154 / height) });
            canvas.width = viewport.width;
            canvas.height = viewport.height;
            await page.render({ canvasContext: canvas.getContext("2d"), viewport }).promise;
            if (!this.gone) this.s.thumbnail = true;
        } catch {
            // Protected, unreadable, or removed: the full viewer still rechecks access.
        } finally {
            if (!this.gone) await this.pdf?.destroy();
            this.pdf = null;
        }
    }

    open() {
        this.s.open = true;
        this.viewer.el.showModal();
    }

    get pdfUrl() {
        return "/web/static/lib/pdfjs/web/viewer.html?file=" + encodeURIComponent(this.url) + "#pagemode=none";
    }

    get label() { return mediaLabel(this.props.media); }
    get size() { return sizeLabel(this.props.media.size); }
    get status() {
        return { pending: _t("Recebendo arquivo…"), too_large: _t("Acima de 8 MiB"),
            failed: _t("Falha na captura"), expired: _t("Mídia expirada"),
            unsupported: _t("Formato não suportado") }[this.props.media.state] || _t("Arquivo indisponível");
    }
    get url() { return mediaUrl(this.props.messageId, this.props.media); }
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
