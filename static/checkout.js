(() => {
    const lookup = document.querySelector("#checkout-lookup");
    const cart = document.querySelector("#checkout-cart");
    const rows = document.querySelector("#cart-lines");
    const template = document.querySelector("#cart-line-template");
    const error = document.querySelector("#checkout-error");
    const lookupError = document.querySelector("#checkout-lookup-error");
    const batchDetails = document.querySelector("#checkout-batches");
    const lastAdded = document.querySelector("#checkout-last-added");
    const codeField = lookup.elements.code;
    const location = lookup.elements.location_id;
    const total = document.querySelector("#checkout-total");
    const subtotal = document.querySelector("#checkout-subtotal");
    const discountTotal = document.querySelector("#checkout-discount");
    const taxTotal = document.querySelector("#checkout-tax");
    const confirm = document.querySelector("#checkout-confirm");
    const cash = document.querySelector("#checkout-cash");
    const card = document.querySelector("#checkout-card");
    const wallet = document.querySelector("#checkout-wallet");
    const checkPayment = document.querySelector("#checkout-payment-check");
    const paymentStatus = document.querySelector("#checkout-payment-status");
    const newCheckout = document.querySelector("#checkout-new");
    const items = new Map();
    let quotedTotal;
    let quoteVersion = 0;
    let lookupQueue = Promise.resolve();
    let pendingLookups = 0;
    let submitting = false;

    function updateConfirm() {
        if (cash) cash.required = !(Number(card?.value) > 0 || Number(wallet?.value) > 0);
        confirm.disabled = submitting || pendingLookups > 0 || quotedTotal === undefined || !cash?.validity.valid
            || [card, wallet].some((input) => input && !input.validity.valid);
    }

    cash?.addEventListener("input", updateConfirm);
    card?.addEventListener("input", updateConfirm);
    wallet?.addEventListener("input", updateConfirm);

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
        return Array.from(items.values(), (item) => ({
            product_id: item.productId, batch_id: item.batchId,
            quantity: item.quantity.value, discount_kind: item.kind.value,
            discount_value: item.kind.value ? item.discount.value : "",
            discount_preset_id: item.preset?.value || null,
        }));
    }

    function money(value) {
        return "Rs " + value.replace(/\B(?=(\d{3})+\.)/g, ",");
    }

    async function updateQuote() {
        const version = ++quoteVersion;
        quotedTotal = undefined;
        confirm.disabled = true;
        showError();
        for (const item of items.values()) {
            item.lineTotal.textContent = "—";
            item.tax.textContent = "—";
            item.applied.textContent = "";
        }
        for (const output of [subtotal, discountTotal, taxTotal, total]) {
            output.textContent = items.size ? "—" : money("0.00");
        }
        if (!items.size) return;
        try {
            const result = await request("/admin/checkout/quote", { items: cartPayload(), location_id: Number(location.value) });
            if (version !== quoteVersion) return;
            quotedTotal = result.total;
            subtotal.textContent = money(result.subtotal);
            discountTotal.textContent = money(result.discount);
            taxTotal.textContent = money(result.tax);
            total.textContent = money(result.total);
            for (const [id, item] of items) {
                item.lineTotal.textContent = money(result.lines[id]);
                if (item.kind.value || item.preset?.value) item.applied.textContent = money(result.discounts[id]) + " off";
                const tax = result.taxes[id];
                item.tax.textContent = money(tax.amount);
                if (tax.label) {
                    const label = document.createElement("small");
                    label.textContent = `${tax.label} (${tax.rate}%)`;
                    item.tax.append(label);
                }
            }
            updateConfirm();
        } catch (failure) {
            if (version === quoteVersion) showError(failure.message);
        }
    }

    function addProduct(product, batch) {
        const key = batch?.code ?? String(product.id);
        const existing = items.get(key);
        if (existing) {
            const quantity = Number(existing.quantity.value || 0);
            if (batch && quantity >= Number(batch.remaining)) {
                throw new Error(`Batch ${batch.label} has only ${batch.remaining_label} available.`);
            }
            const increased = (Math.round(quantity * 1000) + 1000) / 1000;
            existing.quantity.value = String(batch ? Math.min(increased, Number(batch.remaining)) : increased);
            return existing.quantity.value;
        }
        const row = template.content.firstElementChild.cloneNode(true);
        row.querySelector(".cart-product").textContent = product.name;
        row.querySelector(".cart-batch").textContent = batch ? `${batch.label} · ${batch.expiry_text}` : "Unknown expiry";
        const itemName = batch ? `${product.name}, batch ${batch.label}` : product.name;
        const quantity = row.querySelector(".cart-quantity");
        quantity.min = quantity.step = product.step;
        if (batch) quantity.max = batch.remaining;
        quantity.value = String(batch ? Math.min(1, Number(batch.remaining)) : 1);
        quantity.setAttribute("aria-label", `Quantity of ${itemName} (${product.unit})`);
        quantity.addEventListener("input", updateQuote);
        const kind = row.querySelector(".cart-discount-kind");
        const discount = row.querySelector(".cart-discount-value");
        const preset = row.querySelector(".cart-discount-preset");
        preset?.setAttribute("aria-label", `Discount preset for ${itemName}`);
        kind.setAttribute("aria-label", `Discount type for ${itemName}`);
        discount.setAttribute("aria-label", `Discount value for ${itemName}`);
        kind.addEventListener("change", () => {
            if (kind.value && preset) preset.value = "";
            discount.disabled = !kind.value;
            discount.value = "";
            if (kind.value === "percent") discount.max = "100";
            else discount.removeAttribute("max");
            updateQuote();
        });
        preset?.addEventListener("change", () => {
            if (preset.value) {
                kind.value = "";
                discount.value = "";
                discount.disabled = true;
            }
            updateQuote();
        });
        discount.addEventListener("input", updateQuote);
        row.querySelector(".cart-remove").addEventListener("click", () => {
            if (submitting) return;
            items.delete(key);
            row.remove();
            updateQuote();
        });
        rows.append(row);
        items.set(key, {
            productId: product.id, batchId: batch?.code.slice("batch:".length) ?? null,
            quantity, kind, discount, preset, lineTotal: row.querySelector(".cart-line-total"),
            tax: row.querySelector(".cart-line-tax"),
            applied: row.querySelector(".cart-discount-applied"),
        });
        return quantity.value;
    }

    function showLookupError(message = "") {
        lookupError.textContent = message;
        lookupError.hidden = !message;
    }

    function addToCart(product, batch = null) {
        if (submitting) return;
        try {
            const quantity = addProduct(product, batch);
            showLookupError();
            const label = batch ? `${product.name} · ${batch.label}` : product.name;
            lastAdded.textContent = `Last added: ${label} · ${quantity} ${product.unit} in cart`;
            updateQuote();
        } catch (failure) {
            showLookupError(failure.message);
        }
        codeField.focus();
    }

    function showBatches(product) {
        const heading = document.createElement("h2");
        heading.textContent = product.name;
        batchDetails.replaceChildren(heading);
        batchDetails.hidden = false;
        const choosing = !product.batch;
        if (choosing) {
            const instructions = document.createElement("p");
            instructions.textContent = "Select or scan the batch printed on the item.";
            batchDetails.append(instructions);
        }
        for (const batch of choosing ? product.batches : [product.batch]) {
            const detail = document.createElement("p");
            detail.textContent = `${batch.label} · ${batch.remaining_label} remaining · ${batch.expiry_text}`;
            batchDetails.append(detail);
            if (batch.alert) {
                const alert = document.createElement("p");
                alert.className = "form-error";
                alert.setAttribute("role", "alert");
                alert.textContent = batch.alert;
                batchDetails.append(alert);
            } else if (choosing) {
                batchDetails.append(batchButton(`Select batch ${batch.label}`, () => addToCart(product, batch)));
            }
        }
        if (choosing && Number(product.unbatched_remaining) > 0) {
            const detail = document.createElement("p");
            detail.textContent = `${product.unbatched_label} without a batch label · Unknown expiry`;
            batchDetails.append(detail, batchButton("Select stock without a batch label", () => addToCart(product)));
        }
    }

    function batchButton(label, action) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "row-button";
        button.textContent = label;
        button.addEventListener("click", action);
        return button;
    }

    function lookupCode(code, mode) {
        if (submitting || !code.trim()) return;
        const locationId = location.value;
        pendingLookups++;
        updateConfirm();
        lookupQueue = lookupQueue.then(async () => {
            batchDetails.hidden = true;
            lastAdded.textContent = "";
            showLookupError();
            try {
                const search = new URLSearchParams({ code, mode, location_id: locationId });
                const product = await request("/admin/checkout/lookup?" + search);
                if (locationId !== location.value) return;
                if (product.batch || product.batches.length) showBatches(product);
                if (product.batch) {
                    if (!product.batch.alert) {
                        if (Number(product.batch.remaining) > 0) addToCart(product, product.batch);
                        else showLookupError(`Batch ${product.batch.label} is out of stock.`);
                    }
                } else if (!product.batches.length) {
                    addToCart(product);
                }
                codeField.focus();
            } catch (failure) {
                showLookupError(failure.message);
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
    location.addEventListener("change", () => {
        stopCamera();
        window.location.assign("/admin/checkout?location_id=" + encodeURIComponent(location.value));
    });

    function cents(value) {
        const match = /^(\d*)(?:\.(\d{0,2}))?$/.exec(value || "0");
        if (!match || !(match[1] || match[2])) throw new Error("Enter payment amounts with up to two decimal places.");
        return BigInt(match[1] || "0") * 100n + BigInt((match[2] || "").padEnd(2, "0"));
    }

    function paisaAmount(value) {
        return `${value / 100n}.${String(value % 100n).padStart(2, "0")}`;
    }

    function paymentBreakdown() {
        const cardAmount = cents(card?.value);
        const walletAmount = cents(wallet?.value);
        if (!cardAmount && !walletAmount) return null;
        const cashAmount = cents(quotedTotal) - cardAmount - walletAmount;
        if (cashAmount < 0n || cents(cash.value) < cashAmount) {
            throw new Error("The card, wallet and cash portions must cover the total due.");
        }
        return [["cash", cashAmount, "cash"], ["card", cardAmount, card?.dataset.provider],
                ["wallet", walletAmount, wallet?.dataset.provider]]
            .filter(([, amount]) => amount > 0n)
            .map(([method, amount, provider]) => ({ method, amount: paisaAmount(amount), provider }));
    }

    function displayPayment(result) {
        if (result.receipt_url) {
            window.location.assign(result.receipt_url);
            return;
        }
        const waiting = result.status === "pending";
        const unsettled = result.payments.some((payment) => ["pending", "timed_out", "refund_pending"].includes(payment.status));
        checkPayment.hidden = !waiting && !unsettled;
        newCheckout.hidden = waiting;
        paymentStatus.textContent = waiting ? "Payment is pending. Check it before starting another checkout."
            : `Checkout ${result.status}. ` + result.payments.filter((payment) => payment.method !== "cash")
                .map((payment) => `${payment.method}: ${payment.status.replace("_", " ")}`).join(", ");
    }

    checkPayment.addEventListener("click", async () => {
        checkPayment.disabled = true;
        try {
            displayPayment(await request(`/api/payments/checkouts/${cart.dataset.token}/check`, {}));
        } catch (failure) {
            showError(failure.message);
        } finally {
            checkPayment.disabled = false;
        }
    });

    confirm.addEventListener("click", async () => {
        if (confirm.disabled) return;
        submitting = true;
        confirm.disabled = true;
        stopCamera();
        const payload = {
            items: cartPayload(), expected_total: quotedTotal, request_id: cart.dataset.token,
            shift_id: Number(cart.dataset.shift), cash_tendered: cash.value || "0",
            location_id: Number(location.value),
        };
        const controls = [cash, card, wallet, start, ...lookup.querySelectorAll("input, select, button"),
            ...batchDetails.querySelectorAll("button"), ...rows.querySelectorAll("input, select, button")];
        const available = controls.filter((control) => control && !control.disabled);
        available.forEach((control) => { control.disabled = true; });
        try {
            const payments = paymentBreakdown();
            if (payments) displayPayment(await request("/api/payments/checkouts", { ...payload, payments }));
            else window.location.assign((await request("/admin/checkout", payload)).receipt_url);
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
