/** @odoo-module **/

import { onWillDestroy, useEffect, useRef, useState } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { attachFile, checkAttachment } from "./media";

// Only accept a local PNG or JPEG. Never fetch clipboard HTML, links or data URLs.
// These checks protect the preview. The server still validates the uploaded bytes.
async function imageType(file) {
    if (file.size < 24) return "";
    const head = new DataView(await file.slice(0, 24).arrayBuffer());
    if (head.getUint32(0) === 0x89504e47 && head.getUint32(4) === 0x0d0a1a0a) {
        if (head.getUint32(16) * head.getUint32(20) > 20000000) return "";
        return "image/png";
    }
    if (head.getUint16(0) === 0xffd8 && head.getUint8(2) === 0xff) {
        const tail = new DataView(await file.slice(-2).arrayBuffer());
        if (tail.getUint16(0) === 0xffd9) return "image/jpeg";
    }
    return "";
}

export function useImagePaste(inbox) {
    const state = useState({ pending: false, replacement: "" });
    const dialog = useRef("replaceImage");
    const warn = message => inbox.notification.add(message, { type: "warning" });
    let job;

    function cancel() {
        if (!job) return;
        if (job.url) URL.revokeObjectURL(job.url);
        job = null;
        dialog.el?.close();
        Object.assign(state, { pending: false, replacement: "" });
    }

    function eligible(channel, draft) {
        return channel?.member && !channel.resolved && !channel.blocked && channel.mode === "live"
            && channel.destination && channel.box.capabilities.includes("image") && draft?.mode === "live" && !draft.note && !draft.recording
            && !draft.voice && !inbox.state.busy;
    }

    // Compare the actual draft and operation, even after switching A -> B -> A.
    function valid(request) {
        if (request !== job) return false;
        const { current, drafts, screen } = inbox.state;
        const draft = drafts[current?.id];
        if (current?.id !== request.id || current.box.provider !== request.provider || current.destination !== request.destination
            || current.box.route_revision !== request.revision
            || screen !== request.screen || !eligible(current, draft)
            || draft !== request.draft || draft.file !== request.previous) {
            cancel();
            return false;
        }
        return true;
    }

    function accept() {
        if (!job || !valid(job)) return;
        const { draft, file } = job;
        // The operator may have kept typing while the browser decoded the image.
        const error = checkAttachment(draft, file, inbox.state.current.box, "image");
        if (error) warn(error);
        else attachFile(draft, file);
        cancel();
    }

    function paste(event) {
        const data = event.clipboardData;
        if (!data) return;
        const files = data.files.length ? Array.from(data.files) :
            Array.from(data.items).filter(item => item.kind === "file").map(item => item.getAsFile());
        if (!files.length) return; // Keep native text paste, selection and undo.
        event.preventDefault();
        if (files.length !== 1 || !files[0]) {
            cancel();
            inbox.quick.close();
            return warn(_t("Cole uma imagem por vez."));
        }
        return prepare(files[0], true);
    }

    async function prepare(source, pasted = false) {
        inbox.quick.close();
        cancel();
        const { current, drafts, screen } = inbox.state;
        const draft = drafts[current?.id];
        if (!eligible(current, draft)) {
            warn(_t("Anexe imagens apenas em uma resposta com envio de anexos habilitado."));
            return;
        }
        const error = checkAttachment(draft, source, current.box, "image");
        if (error) return warn(error);

        const request = job = {
            draft, previous: draft.file, id: current.id, provider: current.box.provider, revision: current.box.route_revision,
            destination: current.destination, screen,
        };
        state.pending = true;
        try {
            const type = await imageType(source);
            if (!valid(request)) return;
            if (!type) throw new Error();
            const name = pasted ? (type === "image/png" ? "imagem-colada.png" : "imagem-colada.jpg") : source.name;
            request.file = new File([source], name, { type });
            request.url = URL.createObjectURL(request.file);
            const image = new Image();
            await new Promise((resolve, reject) => {
                image.onload = resolve;
                image.onerror = reject;
                image.src = request.url;
            });
            if (!valid(request)) return;
            if (!image.naturalWidth || image.naturalWidth * image.naturalHeight > 20000000) {
                throw new Error();
            }
            await image.decode();
            if (!valid(request)) return;
            if (request.previous) {
                state.replacement = request.url;
            } else {
                accept();
            }
        } catch {
            if (valid(request)) {
                cancel();
                warn(_t("Use uma imagem PNG ou JPEG válida de até 20 megapixels."));
            }
        }
    }

    useEffect(() => {
        if (job && valid(job) && state.replacement && !dialog.el?.open) dialog.el?.showModal();
    }, () => [state.replacement, inbox.state.current, inbox.state.screen, inbox.state.busy,
        inbox.state.drafts[inbox.state.current?.id]]);
    onWillDestroy(cancel);
    return { state, paste, prepare, accept, cancel };
}
