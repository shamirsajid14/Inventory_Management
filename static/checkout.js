(() => {
    const lookup = document.querySelector("#checkout-lookup");
    const cart = document.querySelector("#checkout-cart");
    const rows = document.querySelector("#cart-lines");
    const template = document.querySelector("#cart-line-template");
    const error = document.querySelector("#checkout-error");
    const lookupError = document.querySelector("#checkout-lookup-error");
    const lastAdded = document.querySelector("#checkout-last-added");
    const codeField = lookup.elements.code;
    const total = document.querySelector("#checkout-total");
    const confirm = document.querySelector("#checkout-confirm");
    const cash = document.querySelector("#checkout-cash");
    const items = new Map();
    let quotedTotal;
    let quoteVersion = 0;
    let lookupQueue = Promise.resolve();
    let pendingLookups = 0;
    let submitting = false;

    function updateConfirm() {
        confirm.disabled = submitting || pendingLookups > 0 || quotedTotal === undefined || !cash?.validity.valid;
    }

    cash?.addEventListener("input", updateConfirm);

    function showError(message = "") {
        error.textContent = message;
        error.hidden = !message;
    }

    async function request(url, payload) {
        const response = await fetch(url, payload ? {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        } : undefined);
        const result = await response.json();
        if (!response.ok) {
            throw new Error(typeof result.detail === "string" ? result.detail : "Check the cart details and try again.");
        }
        return result;
    }

    function cartPayload() {
        return Array.from(items, ([product_id, item]) => ({
            product_id, quantity: item.quantity.value, discount_kind: item.kind.value,
            discount_value: item.kind.value ? item.discount.value : "",
        }));
    }

    function money(value) {
        return "Rs " + value;
    }

    async function updateQuote() {
        const version = ++quoteVersion;
        quotedTotal = undefined;
        confirm.disabled = true;
        showError();
        for (const item of items.values()) {
            item.lineTotal.textContent = "—";
            item.applied.textContent = "";
        }
        total.textContent = items.size ? "—" : money("0.00");
        if (!items.size) return;
        try {
            const result = await request("/admin/checkout/quote", { items: cartPayload() });
            if (version !== quoteVersion) return;
            quotedTotal = result.total;
            total.textContent = money(result.total);
            for (const [id, item] of items) {
                item.lineTotal.textContent = money(result.lines[id]);
                if (item.kind.value) item.applied.textContent = money(result.discounts[id]) + " off";
            }
            updateConfirm();
        } catch (failure) {
            if (version === quoteVersion) showError(failure.message);
        }
    }

    function addProduct(product) {
        const existing = items.get(product.id);
        if (existing) {
            const quantity = Number(existing.quantity.value || 0);
            existing.quantity.value = String((Math.round(quantity * 1000) + 1000) / 1000);
            return existing.quantity.value;
        }
        const row = template.content.firstElementChild.cloneNode(true);
        row.querySelector(".cart-product").textContent = product.name;
        const quantity = row.querySelector(".cart-quantity");
        quantity.min = quantity.step = product.step;
        quantity.value = "1";
        quantity.setAttribute("aria-label", `Quantity of ${product.name} (${product.unit})`);
        quantity.addEventListener("input", updateQuote);
        const kind = row.querySelector(".cart-discount-kind");
        const discount = row.querySelector(".cart-discount-value");
        kind.setAttribute("aria-label", `Discount type for ${product.name}`);
        discount.setAttribute("aria-label", `Discount value for ${product.name}`);
        kind.addEventListener("change", () => {
            discount.disabled = !kind.value;
            discount.value = "";
            if (kind.value === "percent") discount.max = "100";
            else discount.removeAttribute("max");
            updateQuote();
        });
        discount.addEventListener("input", updateQuote);
        row.querySelector(".cart-remove").addEventListener("click", () => {
            if (submitting) return;
            items.delete(product.id);
            row.remove();
            updateQuote();
        });
        rows.append(row);
        items.set(product.id, {
            quantity, kind, discount, lineTotal: row.querySelector(".cart-line-total"),
            applied: row.querySelector(".cart-discount-applied"),
        });
        return quantity.value;
    }

    function lookupCode(code, mode) {
        if (submitting || !code.trim()) return;
        pendingLookups++;
        updateConfirm();
        lookupQueue = lookupQueue.then(async () => {
            try {
                const search = new URLSearchParams({ code, mode });
                const product = await request("/admin/checkout/lookup?" + search);
                const quantity = addProduct(product);
                lookupError.textContent = "";
                lookupError.hidden = true;
                lastAdded.textContent = `Last added: ${product.name} · ${quantity} ${product.unit} in cart`;
                codeField.focus();
                updateQuote();
            } catch (failure) {
                lookupError.textContent = failure.message;
                lookupError.hidden = false;
                codeField.focus();
            } finally {
                pendingLookups--;
                updateConfirm();
            }
        });
    }

    lookup.addEventListener("submit", (event) => {
        event.preventDefault();
        if (submitting) return;
        stopCamera();
        lookupCode(codeField.value, lookup.elements.mode.value);
        codeField.value = "";
        codeField.focus();
    });
    lookup.elements.mode.addEventListener("change", () => codeField.focus());

    confirm.addEventListener("click", async () => {
        if (confirm.disabled) return;
        submitting = true;
        confirm.disabled = true;
        stopCamera();
        const payload = {
            items: cartPayload(), expected_total: quotedTotal, request_id: cart.dataset.token,
            shift_id: Number(cart.dataset.shift), cash_tendered: cash.value,
        };
        const controls = [cash, start, ...lookup.querySelectorAll("input, select, button"), ...rows.querySelectorAll("input, select, button")];
        const available = controls.filter((control) => !control.disabled);
        available.forEach((control) => { control.disabled = true; });
        try {
            const result = await request("/admin/checkout", payload);
            window.location.assign(result.receipt_url);
        } catch (failure) {
            showError(failure.message + " Review the cart or retry the same checkout.");
            available.forEach((control) => { control.disabled = false; });
            submitting = false;
            updateConfirm();
        }
    });

    const start = document.querySelector("#camera-start");
    const stop = document.querySelector("#camera-stop");
    const manual = document.querySelector("#camera-manual");
    const video = document.querySelector("#checkout-video");
    const cameraStatus = document.querySelector("#camera-status");
    const canvas = document.createElement("canvas");
    const context = canvas.getContext("2d", { willReadFrequently: true });
    let cameraVersion = 0;
    let stream;
    let scanning;
    let readTimeout;

    function stopCamera(message = stream || !stop.hidden ? "Camera stopped." : "") {
        ++cameraVersion;
        clearInterval(scanning);
        clearTimeout(readTimeout);
        stream?.getTracks().forEach((track) => track.stop());
        stream = undefined;
        video.srcObject = null;
        video.hidden = true;
        stop.hidden = true;
        manual.hidden = true;
        start.disabled = false;
        if (message) cameraStatus.textContent = message;
    }

    stop.addEventListener("click", () => {
        stopCamera("Camera stopped. Scan with your keyboard scanner or type a code.");
        codeField.focus();
    });
    manual.addEventListener("click", () => {
        stopCamera("Camera stopped. Enter the product code or ID.");
        codeField.focus();
    });
    window.addEventListener("pagehide", () => stopCamera());
    document.addEventListener("visibilitychange", () => {
        if (document.hidden) stopCamera();
    });
    start.addEventListener("click", async () => {
        if (submitting) return;
        const version = ++cameraVersion;
        const fallback = "Use the code field or a keyboard scanner.";
        if (!navigator.mediaDevices?.getUserMedia || !window.jsQR || !context) {
            stopCamera("Camera scanning is unavailable. " + fallback);
            return;
        }
        start.disabled = true;
        stop.hidden = false;
        manual.hidden = false;
        cameraStatus.textContent = "Requesting camera access…";
        try {
            const opened = await navigator.mediaDevices.getUserMedia({
                video: { facingMode: { ideal: "environment" } }, audio: false,
            });
            if (version !== cameraVersion) {
                opened.getTracks().forEach((track) => track.stop());
                return;
            }
            stream = opened;
            video.srcObject = stream;
            video.hidden = false;
            await video.play();
            if (version !== cameraVersion) return;
            cameraStatus.textContent = "Camera ready. Hold the QR label steady in the preview.";
            scanning = setInterval(() => {
                if (version !== cameraVersion || !video.videoWidth) return;
                const scale = Math.min(1, 720 / video.videoWidth);
                canvas.width = Math.round(video.videoWidth * scale);
                canvas.height = Math.round(video.videoHeight * scale);
                context.drawImage(video, 0, 0, canvas.width, canvas.height);
                const pixels = context.getImageData(0, 0, canvas.width, canvas.height);
                const result = window.jsQR(pixels.data, pixels.width, pixels.height, { inversionAttempts: "dontInvert" });
                if (result) {
                    stopCamera("Code read. Choose Scan with camera to scan another item.");
                    lookupCode(result.data, "code");
                }
            }, 140);
            readTimeout = setTimeout(() => {
                if (version === cameraVersion) stopCamera("Scan timed out. Try another scan or enter the code manually.");
            }, 15000);
        } catch (failure) {
            if (version === cameraVersion) {
                const denied = failure.name === "NotAllowedError" || failure.name === "SecurityError";
                stopCamera((denied ? "Camera permission denied. " : "Camera could not start. ") + fallback);
            }
        }
    });
})();
