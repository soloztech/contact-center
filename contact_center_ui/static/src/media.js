/** @odoo-module **/

import { Component, onWillDestroy, useEffect, useRef, useState } from "@odoo/owl";
import { loadJS } from "@web/core/assets";
import { _t } from "@web/core/l10n/translation";
import { useService } from "@web/core/utils/hooks";

export function mediaLabel(m) {
    return { voice: _t("Mensagem de voz"), audio: _t("Áudio"), image: _t("Imagem"),
        pdf: _t("Documento PDF"), video: _t("Vídeo"), ptv: _t("Nota de vídeo"),
        sticker: _t("Figurinha"), gif: _t("GIF") }[m.kind] || _t("Arquivo");
}

export function sizeLabel(bytes) {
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
        return { pending: _t("Recebendo arquivo…"), too_large: _t("Acima do limite de recebimento"),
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
    form.append("note", attempt.videoNote ? "1" : "0");
    form.append("reply_to", attempt.reply_to || "");
    if (attempt.provider) form.append("provider", attempt.provider);
    form.append("route_revision", attempt.route_revision || "");
    for (const key of ["key", "text", "destination"]) form.append(key, attempt[key]);
    const response = await fetch("/contact-center/media/send", {
        method: "POST", body: form, credentials: "same-origin", redirect: "error",
    });
    const result = response.status === 413 ? { error: _t("O servidor recusou o tamanho do arquivo.") } :
        await response.json();
    if (!response.ok || !result.ok) {
        const error = new Error(result.error || _t("Envio não confirmado."));
        error.data = { name: response.status === 403 ? "odoo.exceptions.AccessError" : "odoo.exceptions.UserError",
            message: error.message };
        throw error;
    }
}

const formats = {
    image: ["jpg", "jpeg", "png"], audio: ["ogg", "mp3", "opus", "m4a"],
    gif: ["gif"], sticker: ["webp"], video: ["mp4"],
    file: ["pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods", "odp", "zip", "rar", "7z", "csv", "txt"],
};

const ceiling = 37 * 1024 * 1024;
export function maxSend(box) {
    return Math.min(box?.max_send ?? ceiling, ceiling);
}

function limitLabel(bytes) {
    return bytes % 1048576 ? bytes.toLocaleString() + " bytes" : bytes / 1048576 + " MiB";
}

function voiceWarning(draft, caps) {
    if (draft.body.trim()) return _t("Envie a mensagem de voz sem legenda.");
    if (draft.replyTo && caps.includes("voice_no_reply")) return _t("Esta caixa não permite citar ao enviar voz.");
}

export function checkAttachment(draft, file, box, kind) {
    const limit = maxSend(box);
    if (!file.size || file.size > limit) return _t("Tamanho inválido. Limite por arquivo") + " · " + limitLabel(limit);
    if (box) {
        const ext = file.name?.toLowerCase().match(/\.([^.]+)$/)?.[1];
        if (!kind && ["image/jpeg", "image/png"].includes(file.type)) kind = "image";
        kind ||= Object.keys(formats).find(k => formats[k].includes(ext));
        const caps = box.capabilities;
        if (!caps.includes(kind)) return _t("Formato não suportado nesta caixa.");
        if (kind === "voice") return voiceWarning(draft, caps);
        if (kind === "audio" && draft.body.trim() && caps.includes("audio_no_caption")) {
            return _t("Esta caixa não permite legenda em arquivos de áudio.");
        }
    }
    if ((file.type === "image/webp" || /\.webp$/i.test(file.name)) && file.size > 500 * 1024) return _t("Figurinha acima de 500 KiB.");
    if (draft.body.length > 1024) return _t("Reduza a legenda para até 1.024 caracteres antes de anexar.");
}

export function attachFile(draft, file, voice = false) {
    Object.assign(draft, { file, voice, attempt: null, videoNote: false, more: [] });
}

// Drop an item only after Odoo accepted it. A lost response keeps the same key for a manual retry.
export async function uploadFiles(id, draft, nextKey, send = upload) {
    for (;;) {
        const attempt = draft.attempt;
        await send(id, attempt);
        if (!draft.more?.length) return;
        const file = draft.more.shift();
        const next = { file, key: nextKey(), text: "", reply_to: false, destination: attempt.destination,
            provider: attempt.provider, route_revision: attempt.route_revision };
        Object.assign(draft, { file, body: "", replyTo: false, videoNote: false, attempt: next });
    }
}

export class MediaInput extends Component {
    setup() {
        this.notify = useService("notification");
        this.picker = useRef("picker");
        this.preview = useRef("preview");
        this.imageDialog = useRef("draftImageDialog");
        const large = useRef("draftImageLarge");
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
                if (large.el) large.el.src = url;
                return () => URL.revokeObjectURL(url);
            }
        }, () => [this.props.draft.file, this.preview.el]);
    }
    get accept() {
        const caps = this.props.box.capabilities;
        return Object.keys(formats).filter(k => caps.includes(k) || (k === "video" && caps.includes("ptv")))
            .flatMap(k => formats[k].map(ext => "." + ext)).join(",");
    }
    get voiceWarning() { return voiceWarning(this.props.draft, this.props.box.capabilities); }
    get limit() { return limitLabel(maxSend(this.props.box)); }
    get image() {
        return ["image/png", "image/jpeg"].includes(this.props.draft.file?.type);
    }
    get size() { return sizeLabel(this.props.draft.file.size); }
    get video() { return this.props.draft.file?.type === "video/mp4"; }
    get names() { return this.props.draft.more.map(f => f.name).join(", "); }
    select(file, voice = false) {
        if (!file) return;
        const error = checkAttachment(this.props.draft, file, this.props.box, voice ? "voice" : undefined);
        if (error) return this.notify.add(error, { type: "warning" });
        attachFile(this.props.draft, file, voice);
    }
    pick(ev) {
        const [file, ...more] = ev.target.files;
        ev.target.value = "";
        if (this.gone || this.props.busy || !file) return;
        if (!more.length && ["image/jpeg", "image/png"].includes(file.type)) return this.props.onImage(file);
        const draft = this.props.draft;
        if (draft.file || draft.recording) return;
        const box = this.props.box;
        const note = !more.length && /\.mp4$/i.test(file.name) && !box.capabilities.includes("video");
        for (const item of [file, ...more]) {
            const problem = checkAttachment(item === file ? draft : { body: "" }, item, box, note ? "ptv" : undefined);
            if (problem) return this.notify.add(item.name + " · " + problem, { type: "warning" });
        }
        attachFile(draft, file);
        draft.videoNote = note;
        draft.more = more;
    }
    remove() {
        attachFile(this.props.draft, null);
    }
    async record() {
        const draft = this.props.draft;
        if (draft.recording || draft.file || this.voiceWarning || !this.props.box.capabilities.includes("voice")) return;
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
MediaInput.props = { box: Object, draft: Object, busy: Boolean, onImage: Function };
