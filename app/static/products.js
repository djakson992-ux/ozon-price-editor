for (const form of document.querySelectorAll("form[data-pending]")) {
    const button = form.querySelector("button");
    const progress = form.querySelector("[data-sync-progress]") || document.querySelector("#sync-progress");

    form.addEventListener("submit", () => {
        button.disabled = true;
        progress.textContent = form.dataset.pending;
    });
    window.addEventListener("pageshow", () => {
        button.disabled = false;
        progress.textContent = "";
    });
}

const restoreForm = document.querySelector("#restore-prices");
if (restoreForm) {
    const selectAll = document.querySelector("#select-restore-rows");
    const choices = Array.from(restoreForm.elements).filter(input => input.name === "product_ids");
    const button = restoreForm.querySelector("button");
    const count = restoreForm.querySelector("output");
    function updateRestorationSelection() {
        const selected = choices.filter(input => input.checked).length;
        selectAll.checked = selected === choices.length;
        selectAll.indeterminate = selected > 0 && !selectAll.checked;
        button.disabled = selected === 0;
        count.textContent = selected ? `Выбрано ${selected}` : "";
    }
    selectAll.addEventListener("change", () => {
        for (const input of choices) input.checked = selectAll.checked;
        updateRestorationSelection();
    });
    for (const input of choices) input.addEventListener("change", updateRestorationSelection);
    window.addEventListener("pageshow", updateRestorationSelection);
    updateRestorationSelection();
}

function placeTablePopover(panel, trigger) {
    const anchor = trigger.getBoundingClientRect();
    const left = Math.min(anchor.left, document.documentElement.clientWidth - panel.offsetWidth - 8);
    const below = anchor.bottom + 6;
    const top = below + panel.offsetHeight <= window.innerHeight ? below : anchor.top - panel.offsetHeight - 6;
    panel.style.left = `${Math.max(8, left)}px`;
    panel.style.top = `${Math.max(8, top)}px`;
}

const filterForm = document.querySelector("#catalog-filter");
if (filterForm) {
    const account = filterForm.closest(".catalog").dataset.account;
    if (account && !location.hash && location.pathname === new URL(filterForm.action).pathname) {
        const key = `ozon-price-editor:catalog-view:${account}`;
        try {
            const saved = localStorage.getItem(key);
            if (!location.search && saved) {
                const destination = new URL(filterForm.action);
                destination.search = saved;
                location.replace(destination.href);
            } else {
                const view = new URLSearchParams(filterForm.dataset.viewQuery);
                view.delete("page_size");
                if (filterForm.elements.status.value !== "ALL") view.set("status", filterForm.elements.status.value);
                if (filterForm.elements.only_discounted.value === "true") view.set("only_discounted", "true");
                if (filterForm.elements.q?.value) view.set("q", filterForm.elements.q.value);
                localStorage.setItem(key, view.toString());
            }
        } catch {
            // Explicit catalog URLs still work when browser storage is unavailable.
        }
    }
    for (const button of document.querySelectorAll(".column-sort")) {
        button.addEventListener("click", () => {
            filterForm.elements.sort.value = button.dataset.sort;
            filterForm.elements.dir.value = button.dataset.direction;
            filterForm.requestSubmit();
        });
    }
    for (const trigger of document.querySelectorAll(".column-filter")) {
        const panel = document.getElementById(trigger.getAttribute("popovertarget"));
        for (const operator of panel.querySelectorAll(".filter-operator")) {
            operator.addEventListener("change", () => {
                const fields = operator.closest("label").parentElement;
                const between = operator.value === "between";
                fields.querySelector(".filter-range-end").hidden = !between;
                const start = fields.querySelector("[data-range-start]");
                const unit = fields.querySelector("[data-unit]").dataset.unit;
                start.textContent = `${between ? "От" : "Значение"}, ${unit}`;
            });
        }
        const priceFilter = panel.querySelector("[data-price-filter]");
        const priceSort = panel.querySelector("[data-price-sort]");
        const priceDirection = panel.querySelector("[data-price-direction]");
        if (priceFilter) {
            priceFilter.addEventListener("change", () => {
                for (const rule of panel.querySelectorAll("[data-price-rule]")) {
                    rule.hidden = rule.dataset.priceRule !== priceFilter.value;
                }
                placeTablePopover(panel, trigger);
            });
            function updatePriceSort() {
                priceDirection.disabled = !priceSort.value;
                filterForm.elements.sort.value = priceSort.value;
                filterForm.elements.dir.value = priceSort.value ? priceDirection.value : "";
            }
            priceSort.addEventListener("change", updatePriceSort);
            priceDirection.addEventListener("change", updatePriceSort);
        }
        panel.addEventListener("toggle", event => {
            if (event.newState !== "open") return;
            placeTablePopover(panel, trigger);
            panel.querySelector("input, select, button")?.focus();
        });
        panel.querySelector("[data-clear-filter]").addEventListener("click", () => {
            if (priceSort?.value) {
                filterForm.elements.sort.value = "";
                filterForm.elements.dir.value = "";
            }
            const controls = priceFilter ? "[data-price-rule] input, [data-price-rule] select" : "input, select";
            for (const input of panel.querySelectorAll(controls)) {
                if (input.type === "checkbox") input.checked = false;
                else input.value = input.classList.contains("filter-operator") ? "gte" : "";
            }
            filterForm.requestSubmit();
        });
    }
    filterForm.addEventListener("formdata", ({ formData }) => {
        for (const key of new Set(formData.keys())) {
            if (formData.getAll(key).every(value => !value.trim())) formData.delete(key);
        }
        for (const operator of document.querySelectorAll(".filter-operator")) {
            const key = operator.name.slice(0, -3);
            if (operator.value !== "between") formData.delete(`${key}_end`);
            if (!formData.has(`${key}_value`) && !formData.has(`${key}_end`)) formData.delete(operator.name);
        }
    });
}

const gridRegion = document.querySelector(".table-scroll");
const columnPanel = document.querySelector("#catalog-columns");
if (gridRegion && columnPanel) {
    const hiddenKey = "ozon-price-editor:hidden-columns";
    const orderKey = "ozon-price-editor:column-order";
    const table = gridRegion.querySelector(".pricing-grid");
    const columns = [...table.querySelectorAll("colgroup > col")];
    const rows = [...table.querySelectorAll("thead > tr, tbody > .pricing-row")];
    const spanningCells = table.querySelectorAll("tbody > tr > td[colspan]");
    const list = columnPanel.querySelector(".catalog-column-options");
    const entries = new Map([...list.children].map((option, index) => [option.dataset.column, {
        option,
        checkbox: option.querySelector('input[type="checkbox"]'),
        nodes: [option, columns[index], ...rows.map(row => row.cells[index])],
    }]));
    const movable = [...entries.values()].filter(entry => !entry.checkbox.disabled);
    const defaultOrder = movable.map(entry => entry.option.dataset.column);

    function applyColumns() {
        for (const {checkbox, nodes} of movable) {
            if (nodes[1].hidden === !checkbox.checked) continue;
            for (const node of nodes.slice(1)) node.hidden = !checkbox.checked;
        }
        const visible = columns.filter(col => !col.hidden).length;
        for (const cell of spanningCells) cell.colSpan = visible;
    }

    function saveColumns() {
        applyColumns();
        try {
            localStorage.setItem(hiddenKey, JSON.stringify(movable.filter(({checkbox}) => !checkbox.checked).map(({checkbox}) => checkbox.value)));
        } catch {
            // Keep the current layout if the browser has disabled storage.
        }
    }

    try {
        const saved = JSON.parse(localStorage.getItem(hiddenKey));
        if (Array.isArray(saved)) {
            for (const {checkbox} of movable) checkbox.checked = !saved.includes(checkbox.value);
            applyColumns();
        }
    } catch {
        // Use the default layout if saved settings are unavailable.
    }
    columnPanel.addEventListener("change", saveColumns);
    columnPanel.querySelector(".reset-columns").addEventListener("click", () => {
        for (const {checkbox} of movable) checkbox.checked = true;
        saveColumns();
    });

    function isMovable(option) {
        return Boolean(option?.querySelector(".column-drag-handle"));
    }

    function moveColumn(option, before) {
        if (option === before || option.nextElementSibling === before) return;
        const target = before ? entries.get(before.dataset.column) : null;
        entries.get(option.dataset.column).nodes.forEach((node, index) => {
            node.parentNode.insertBefore(node, target?.nodes[index] ?? null);
        });
    }

    function applyOrder(order) {
        const keys = [...new Set([...order, ...defaultOrder])].filter(key => defaultOrder.includes(key));
        let before = null;
        for (const key of keys.reverse()) {
            const option = entries.get(key).option;
            moveColumn(option, before);
            before = option;
        }
    }

    function saveOrder() {
        try {
            const order = [...list.children].filter(isMovable).map(option => option.dataset.column);
            localStorage.setItem(orderKey, JSON.stringify(order));
        } catch {
            // The new order is still applied to the current table.
        }
    }

    try {
        const saved = JSON.parse(localStorage.getItem(orderKey));
        if (Array.isArray(saved)) applyOrder(saved);
    } catch {
        // Use the default order if stored settings are unavailable.
    }
    columnPanel.querySelector(".reset-column-order").addEventListener("click", () => {
        applyOrder(defaultOrder);
        saveOrder();
    });
    list.addEventListener("click", event => {
        const button = event.target.closest(".column-move");
        if (!button) return;
        const option = button.closest(".catalog-column-option");
        const up = button.dataset.direction === "up";
        const neighbor = up ? option.previousElementSibling : option.nextElementSibling;
        if (!isMovable(neighbor)) return;
        moveColumn(option, up ? neighbor : neighbor.nextElementSibling);
        saveOrder();
        button.focus({preventScroll: true});
    });

    let dragged = null;
    let dropTarget = null;
    function clearDropTarget() {
        dropTarget?.classList.remove("drop-before", "drop-after");
        dropTarget = null;
    }
    function finishDrag() {
        clearDropTarget();
        dragged?.classList.remove("is-dragging");
        dragged = null;
    }
    list.addEventListener("dragstart", event => {
        const handle = event.target.closest(".column-drag-handle");
        if (!handle) return;
        dragged = handle.closest(".catalog-column-option");
        dragged.classList.add("is-dragging");
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData("text/plain", dragged.dataset.column);
    });
    list.addEventListener("dragover", event => {
        if (!dragged) return;
        const option = event.target.closest(".catalog-column-option");
        if (!isMovable(option) || option === dragged) {
            clearDropTarget();
            return;
        }
        event.preventDefault();
        event.dataTransfer.dropEffect = "move";
        clearDropTarget();
        dropTarget = option;
        const bounds = option.getBoundingClientRect();
        option.classList.add(event.clientY < bounds.top + bounds.height / 2 ? "drop-before" : "drop-after");
    });
    list.addEventListener("drop", event => {
        if (!dragged || !dropTarget) return;
        event.preventDefault();
        moveColumn(dragged, dropTarget.classList.contains("drop-before") ? dropTarget : dropTarget.nextElementSibling);
        saveOrder();
        finishDrag();
    });
    list.addEventListener("dragend", finishDrag);
    columnPanel.addEventListener("toggle", event => {
        if (event.newState !== "open") return;
        placeTablePopover(columnPanel, document.querySelector(".edit-columns"));
        list.querySelector('input:not(:disabled)')?.focus({preventScroll: true});
    });
}

const photoPreview = document.querySelector("#product-photo-preview");
if (gridRegion && photoPreview) {
    const image = photoPreview.querySelector("img");
    let activeThumb = null;
    let closeTimer;

    function closePhoto() {
        clearTimeout(closeTimer);
        if (!activeThumb) return;
        activeThumb.setAttribute("aria-expanded", "false");
        activeThumb = null;
        photoPreview.hidePopover();
    }

    function openPhoto(thumb) {
        clearTimeout(closeTimer);
        if (thumb === activeThumb || thumb.disabled) return;
        const thumbnail = thumb.querySelector("img");
        const anchor = thumb.getBoundingClientRect();
        const table = gridRegion.getBoundingClientRect();
        const left = Math.max(8, table.left);
        const right = Math.min(document.documentElement.clientWidth - 8, table.right);
        const top = Math.max(8, table.top);
        const bottom = Math.min(window.innerHeight - 8, table.bottom);
        const size = Math.min(248, right - left, bottom - top);
        if (size < 60) return;
        const gap = 8;
        const side = anchor.right + gap + size <= right ? anchor.right + gap : anchor.left - gap - size;
        const fixedSide = Math.max(left, Math.min(side, right - size));
        const alignedTop = Math.max(top, Math.min(anchor.top, bottom - size));

        activeThumb?.setAttribute("aria-expanded", "false");
        activeThumb = thumb;
        thumb.setAttribute("aria-expanded", "true");
        photoPreview.style.left = `${fixedSide}px`;
        photoPreview.style.top = `${alignedTop}px`;
        photoPreview.style.width = photoPreview.style.height = `${size}px`;
        const url = new URL(thumbnail.src);
        url.pathname = url.pathname.replace("/wc100/", "/wc400/");
        if (image.src !== url.href) image.src = url.href;
        photoPreview.showPopover();
    }

    function leavePhoto(event) {
        if (!activeThumb || photoPreview.contains(event.relatedTarget) || activeThumb.contains(event.relatedTarget)) return;
        if (!activeThumb.matches(":focus-visible")) closeTimer = setTimeout(closePhoto, 120);
    }

    gridRegion.addEventListener("pointerover", event => {
        const thumb = event.target.closest("button.product-thumb");
        if (event.pointerType === "mouse" && thumb) openPhoto(thumb);
    });
    gridRegion.addEventListener("pointerout", event => {
        if (event.pointerType === "mouse" && event.target.closest("button.product-thumb") === activeThumb) leavePhoto(event);
    });
    gridRegion.addEventListener("focusin", event => {
        if (event.target.matches("button.product-thumb:focus-visible")) openPhoto(event.target);
    });
    gridRegion.addEventListener("focusout", event => {
        if (event.target === activeThumb) closePhoto();
    });
    gridRegion.addEventListener("click", event => {
        const thumb = event.target.closest("button.product-thumb");
        if (thumb && thumb !== activeThumb) openPhoto(thumb);
        else if (activeThumb) closePhoto();
    });
    gridRegion.addEventListener("error", event => {
        if (event.target.matches?.(".product-thumb img")) {
            event.target.hidden = true;
            event.target.closest("button").disabled = true;
        }
    }, true);
    image.addEventListener("error", () => {
        const thumbnail = activeThumb?.querySelector("img");
        if (thumbnail && image.src !== thumbnail.src) image.src = thumbnail.src;
        else closePhoto();
    });
    photoPreview.addEventListener("pointerenter", () => clearTimeout(closeTimer));
    photoPreview.addEventListener("pointerleave", leavePhoto);
    gridRegion.addEventListener("scroll", closePhoto, {passive: true});
    window.addEventListener("scroll", closePhoto, {passive: true});
    window.addEventListener("resize", closePhoto);
    document.addEventListener("keydown", event => {
        if (event.key === "Escape" && activeThumb) closePhoto();
    });
}
const schemeSelector = filterForm?.elements.payout_scheme;
const catalog = filterForm?.closest(".catalog");
const pageSize = document.querySelector("#catalog-page-size");
const schemeDraftKey = "ozon-price-editor:scheme-comparison";
const rowEditors = new Map();
let schemeDraft;
if (catalog) {
    try {
        const saved = JSON.parse(sessionStorage.getItem(schemeDraftKey));
        sessionStorage.removeItem(schemeDraftKey);
        if (saved?.destination === location.href && saved.account === catalog.dataset.account) schemeDraft = saved;
    } catch {
        // The table can still be used when session storage is unavailable.
    }
}
const comparisonRows = new Map(schemeDraft?.rows);

let navigateCatalog;
if (catalog) {
    const status = document.querySelector("#scheme-switch-status");
    const showStatus = message => {
        status.textContent = message;
        status.hidden = !message;
    };
    if (schemeDraft) {
        const visible = new Set([...document.querySelectorAll(".pricing-row")].map(row => row.id));
        const hidden = [...comparisonRows.keys()].filter(id => !visible.has(id)).length;
        if (hidden) showStatus(`Товаров с галочками или черновиками вне текущей страницы: ${hidden}.`);
        if (gridRegion) {
            gridRegion.scrollLeft = schemeDraft.scrollLeft;
            gridRegion.scrollTop = schemeDraft.scrollTop;
        }
        if (schemeDraft.focusScheme) schemeSelector.focus({ preventScroll: true });
    }
    navigateCatalog = (destination, {selectFiltered = false, focusScheme = false, page = "1", rememberPageSize = false} = {}) => {
        for (const [id, readDraft] of rowEditors) {
            const draft = readDraft();
            if (draft.checked || draft.price || draft.minimum || draft.percent || draft.choice === "leave_all") comparisonRows.set(id, draft);
            else comparisonRows.delete(id);
        }
        const nextDraft = {
            account: catalog.dataset.account,
            destination: destination.href,
            page,
            selectFiltered,
            focusScheme,
            rows: [...comparisonRows],
            scrollLeft: gridRegion?.scrollLeft || 0,
            scrollTop: gridRegion?.scrollTop || 0,
        };
        try {
            sessionStorage.setItem(schemeDraftKey, JSON.stringify(nextDraft));
        } catch {
            if (comparisonRows.size) {
                showStatus("Браузер не дал сохранить черновики при переходе. Введённые значения остались в таблице.");
                return false;
            }
        }
        if (rememberPageSize) {
            document.cookie = `ozon_editor_page_size=${pageSize.value}; Path=/; Max-Age=31536000; SameSite=Lax`;
        }
        location.assign(destination.href);
        return true;
    };
    const previousScheme = schemeSelector.value;
    schemeSelector.addEventListener("change", () => {
        const destination = new URL(filterForm.action);
        const query = new URLSearchParams(new FormData(filterForm));
        const page = schemeDraft?.page || catalog.dataset.page;
        if (Number(page) > 1) query.set("page", page);
        destination.search = query;
        if (!navigateCatalog(destination, {focusScheme: true, page})) schemeSelector.value = previousScheme;
    });
    const previousSize = pageSize.value;
    pageSize.addEventListener("change", () => {
        const destination = new URL(location.href);
        destination.searchParams.set("page_size", pageSize.value);
        destination.searchParams.delete("page");
        if (!navigateCatalog(destination, {rememberPageSize: true})) pageSize.value = previousSize;
    });
    for (const link of catalog.querySelectorAll(".pagination a")) {
        link.addEventListener("click", event => {
            if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
            event.preventDefault();
            const destination = new URL(link.href);
            navigateCatalog(destination, {page: destination.searchParams.get("page") || "1"});
        });
    }
}

document.querySelector("#price-review")?.addEventListener("formdata", ({formData}) => {
    const fields = ["product_ids", "discount_modes", "new_prices", "new_min_prices", "percentages", "promo_choices"];
    const columns = fields.map(name => formData.getAll(name));
    if (columns.some(column => column.length !== columns[0].length)) return;
    const changes = [];
    for (let i = 0; i < columns[0].length; i++) {
        const entry = columns.map(column => column[i]);
        if (entry[2].trim() || entry[3].trim() || entry[4].trim() || entry[5] !== "price") changes.push(entry);
    }
    for (const field of fields) formData.delete(field);
    // Pack edited rows so large pages fit the form parser's limits on individual fields.
    for (let i = 0; i < changes.length || i === 0; i += 100) {
        formData.append("drafts", JSON.stringify(changes.slice(i, i + 100)));
    }
});

for (const button of document.querySelectorAll(".cost-toggle")) {
    const breakdown = document.getElementById(button.getAttribute("aria-controls"));
    button.addEventListener("click", () => {
        const open = breakdown.hidden;
        breakdown.hidden = !open;
        button.setAttribute("aria-expanded", String(open));
    });
}

function discountBasisPoints(rawPercent) {
    const percent = rawPercent.trim().replace(/%$/, "").trim().replace(",", ".").match(/^(\d{1,2})(?:\.(\d{1,2}))?$/);
    return percent ? BigInt(percent[1] + (percent[2] || "").padEnd(2, "0")) : 0n;
}

function priceFromDiscount(rawPrice, rawPercent) {
    const price = rawPrice.match(/^(\d+)(?:\.(\d+))?$/);
    const rate = discountBasisPoints(rawPercent);
    if (!price || rate === 0n) return "";
    const fraction = price[2] || "";
    const denominator = 10000n * 10n ** BigInt(fraction.length);
    const minor = (BigInt(price[1] + fraction) * (10000n - rate) * 100n + denominator / 2n) / denominator;
    if (minor <= 0n) return "";
    return `${minor / 100n},${(minor % 100n).toString().padStart(2, "0")}`;
}

const bulkForm = document.querySelector("#bulk-discount");
if (bulkForm) {
    const selectAll = document.querySelector("#select-discount-rows");
    const choices = Array.from(document.querySelectorAll(".discount-row-choice"));
    const count = bulkForm.querySelector(".bulk-count");
    const feedback = bulkForm.querySelector(".bulk-feedback");
    const applyDiscount = bulkForm.querySelector(".bulk-apply-discount");
    const applyPayout = bulkForm.querySelector(".bulk-apply-payout");
    const bulkExit = bulkForm.querySelector(".bulk-exit");
    const bulkPercent = bulkForm.querySelector("#bulk-percent");
    const bulkPayout = bulkForm.querySelector("#bulk-payout");
    const selectionOffer = catalog.querySelector(".bulk-selection-offer");

    function selectedRows() {
        return choices.filter(choice => choice.checked).map(choice => choice.closest("tr"));
    }

    function updateSelection() {
        const selectedCount = choices.filter(choice => choice.checked).length;
        selectAll.checked = selectedCount === choices.length;
        selectAll.indeterminate = selectedCount > 0 && selectedCount < choices.length;
        count.textContent = `Выбрано ${selectedCount}`;
        applyDiscount.disabled = selectedCount === 0;
        applyPayout.disabled = selectedCount === 0;
        bulkExit.disabled = selectedCount === 0;
        bulkForm.hidden = selectedCount === 0;
        selectionOffer.hidden = !selectAll.checked || Number(catalog.dataset.selectableCount) <= choices.length;
    }

    for (const choice of choices) {
        const saved = comparisonRows.get(choice.closest("tr").id);
        if (schemeDraft?.selectFiltered || saved) choice.checked = Boolean(schemeDraft?.selectFiltered || saved.checked);
        choice.addEventListener("change", updateSelection);
    }
    selectAll.addEventListener("change", () => {
        for (const choice of choices) choice.checked = selectAll.checked;
        updateSelection();
    });
    bulkForm.querySelector(".clear-selection").addEventListener("click", () => {
        for (const choice of choices) choice.checked = false;
        for (const draft of comparisonRows.values()) draft.checked = false;
        feedback.textContent = "";
        updateSelection();
        selectAll.focus({ preventScroll: true });
    });
    selectionOffer.querySelector("button").addEventListener("click", () => {
        const destination = new URL(location.href);
        destination.searchParams.set("page_size", "all");
        destination.searchParams.delete("page");
        navigateCatalog(destination, {selectFiltered: true});
    });
    for (const input of [bulkPercent, bulkPayout]) {
        input.addEventListener("input", () => {
            input.setCustomValidity("");
            feedback.textContent = "";
        });
    }
    bulkPayout.addEventListener("keydown", event => {
        if (event.key !== "Enter" || event.isComposing) return;
        event.preventDefault();
        bulkForm.requestSubmit(applyPayout);
    });
    bulkForm.addEventListener("submit", event => {
        event.preventDefault();
        if (event.submitter === applyPayout) {
            preparePayoutPrices();
            return;
        }
        const value = bulkPercent.value.trim();
        const percent = value.replace(/%$/, "").trim();
        if (discountBasisPoints(percent) === 0n) {
            bulkPercent.setCustomValidity("Введите скидку больше 0 и меньше 100%.");
            bulkPercent.reportValidity();
            return;
        }
        const selected = selectedRows();
        if (selected.some(row => !priceFromDiscount(row.dataset.oldPrice, percent))) {
            feedback.textContent = "У одного из выбранных товаров цена после округления равна нулю. Уменьшите скидку.";
            return;
        }
        for (const row of selected) {
            const exit = row.querySelector(".promo-exit");
            if (row.querySelector('[name="promo_choices"]').value === "leave_all") exit.click();
            const input = row.querySelector('input.percent-input[name="percentages"]');
            input.value = percent;
            input.dispatchEvent(new Event("input"));
        }
        feedback.textContent = `Скидка подставлена в строки: ${selected.length}.`;
    });
    function preparePayoutPrices() {
        const target = bulkPayout.value.trim().replace(/%$/, "").trim().replace(",", ".");
        if (!/^\d{1,8}(?:\.\d{1,2})?$/.test(target) || Number(target) <= 0) {
            bulkPayout.setCustomValidity("Введите процент больше нуля, до двух знаков после запятой.");
            bulkPayout.reportValidity();
            return;
        }
        const [numerator, scale] = decimalRatio(target);
        const messages = [];
        let prepared = 0;
        let alreadySet = 0;
        let missing = 0;
        let unreachable = 0;
        for (const row of selectedRows()) {
            if (!row.dataset.payoutRrpLow) {
                missing++;
                continue;
            }
            const minor = priceForPayout(row, numerator, scale);
            if (minor === null) {
                unreachable++;
                continue;
            }
            const price = row.querySelector('input[name="new_prices"]');
            const minimum = row.querySelector(".min-price-input");
            if (row.querySelector('[name="promo_choices"]').value === "leave_all") row.querySelector(".promo-exit").click();
            const value = `${minor / 100n},${(minor % 100n).toString().padStart(2, "0")}`;
            price.value = value;
            price.dispatchEvent(new Event("input"));
            minimum.value = value;
            minimum.dispatchEvent(new Event("input"));
            if (Number(value.replace(",", ".")) === Number(row.dataset.currentPrice)
                && Number(value.replace(",", ".")) === Number(row.dataset.currentMinPrice)) alreadySet++;
            else prepared++;
        }
        if (prepared) messages.push(`Цены подставлены: ${prepared}. Нажмите «Проверить изменения».`);
        if (alreadySet) messages.push(`Цена и ограничение уже совпадают с расчётом: ${alreadySet}.`);
        if (missing) messages.push(`Нет РРЦ или данных о затратах: ${missing}.`);
        if (unreachable) messages.push(`Цель недостижима в пределах допустимой цены: ${unreachable}.`);
        feedback.textContent = messages.join(" ");
    }
    bulkExit.addEventListener("click", () => {
        const selected = selectedRows();
        for (const row of selected) {
            if (row.querySelector('[name="promo_choices"]').value !== "leave_all") row.querySelector(".promo-exit").click();
        }
        feedback.textContent = `Выход подготовлен для товаров: ${selected.length}. Нажмите «Проверить изменения».`;
    });
    updateSelection();
    window.addEventListener("pageshow", updateSelection);
}

const percentFormat = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 1 });

function amount(raw) {
    const normalized = raw.trim().replace(/₽$/, "").replace(/\s/g, "").replace(",", ".");
    return /^\d{1,12}(?:\.\d{1,2})?$/.test(normalized) && Number(normalized) > 0 ? normalized : "";
}

function estimatedBoost(offer, price) {
    if (offer.max_boost == null || !offer.max_price || !offer.limit || price > Number(offer.limit)) return null;
    const high = Number(offer.max_boost);
    const low = Number(offer.min_boost);
    const maxAt = Number(offer.max_price);
    const minAt = Number(offer.min_price);
    if (high <= 0) return null;
    if (price <= maxAt) return high;
    if (offer.min_boost == null || low > high || minAt <= maxAt || price > minAt) return null;
    return low + ((minAt - price) / (minAt - maxAt)) * (high - low);
}

function decimalRatio(value) {
    const [whole, fraction = ""] = value.split(".");
    return [BigInt(whole + fraction), 10n ** BigInt(fraction.length)];
}

function roundRatio(numerator, denominator) {
    return (numerator + denominator / 2n) / denominator;
}

function toMinorUnits(value) {
    const [number, scale] = decimalRatio(value);
    return roundRatio(number * 100n, scale);
}

function payoutFees(tariff, referencePrice) {
    const [reference, referenceScale] = decimalRatio(referencePrice);
    const [rate, rateScale] = decimalRatio(tariff.rate);
    const [fee, feeScale] = decimalRatio(tariff.acquiring ?? "0");
    return {
        commissionRate: rate,
        commissionScale: 100n * rateScale,
        acquiringRate: fee * referenceScale,
        acquiringScale: feeScale * reference,
        fixedLow: toMinorUnits(tariff.fixed_low),
        fixedHigh: toMinorUnits(tariff.fixed_high),
    };
}

function feesAtPrice(price, fees) {
    return {
        commission: roundRatio(price * fees.commissionRate, fees.commissionScale),
        acquiring: roundRatio(price * fees.acquiringRate, fees.acquiringScale),
    };
}

function priceForPayout(row, percent, scale) {
    const { rrpPrice, currentPrice, payoutRrpLow, payoutScheme, costModel } = row.dataset;
    const fees = payoutFees(JSON.parse(costModel)[payoutScheme], currentPrice);
    const rrp = toMinorUnits(rrpPrice);
    const divisor = 100n * scale;
    const required = (rrp * percent + divisor - 1n) / divisor;
    const maxPrice = 10n ** 14n - 1n;
    const current = toMinorUnits(currentPrice);
    const [reference, referenceScale] = decimalRatio(currentPrice);
    const matchesCurrent = current * referenceScale === reference * 100n;
    const [lower, lowerScale] = decimalRatio(payoutRrpLow);
    const currentMeetsTarget = matchesCurrent && lower * scale >= percent * lowerScale;
    const bestCurrent = currentMeetsTarget && current > 0n && current <= maxPrice ? current : null;
    const ceiling = bestCurrent === null ? maxPrice : bestCurrent - 1n;
    const denominator = fees.commissionScale * fees.acquiringScale;
    const retained = denominator - fees.commissionRate * fees.acquiringScale - fees.acquiringRate * fees.commissionScale;
    if (retained <= 0n) return bestCurrent;

    const total = required + fees.fixedHigh;
    // The two rounded fees differ from their exact sum by less than one cent on the low side.
    let price = (total - 1n) * denominator / retained + 1n;
    for (let attempt = 0; attempt < 256 && price <= ceiling; attempt++) {
        const { commission, acquiring } = feesAtPrice(price, fees);
        const next = total + commission + acquiring;
        if (next <= price) {
            if (!matchesCurrent || price !== current) return price;
            price++;
        } else {
            // Fees never fall as price increases, so nothing before next can cover them.
            price = next;
        }
    }
    if (price > ceiling) return bestCurrent;

    // For near-zero retained rates, use a conservative bound to cap the search time.
    const safe = ((total + 1n) * denominator + retained - 1n) / retained;
    price = safe < ceiling ? safe : ceiling;
    if (matchesCurrent && price === current) price += price < ceiling ? 1n : -1n;
    const { commission, acquiring } = feesAtPrice(price, fees);
    return price > 0n && price >= (total - 1n) * denominator / retained + 1n
        && price - commission - acquiring >= total ? price : bestCurrent;
}

function bindPayoutForecast(row) {
    if (!row.dataset.costModel) return null;
    const tariffs = Object.entries(JSON.parse(row.dataset.costModel)).map(([scheme, tariff]) =>
        [scheme, tariff, payoutFees(tariff, row.dataset.currentPrice)]);
    const detail = document.getElementById(row.querySelector(".cost-toggle").getAttribute("aria-controls"));
    const groups = [[row, row.dataset.costPrimary], ...[...detail.querySelectorAll("[data-scheme]")]
        .map(section => [section, section.dataset.scheme])];
    const fields = groups.map(([group, scheme]) => [scheme, [...group.querySelectorAll("[data-cost-value]")]]);
    const base = detail.querySelector('[data-cost-value="base"]');
    const original = new Map([base, ...fields.flatMap(([, elements]) => elements)].map(element => [element, element.textContent]));
    const rrp = row.dataset.rrpPrice ? toMinorUnits(row.dataset.rrpPrice) : 0n;
    const captions = [...row.querySelectorAll(".payout-scenario"), ...detail.querySelectorAll(".payout-scenario")];
    const currency = row.dataset.currency === "RUB" ? "₽" : row.dataset.currency;
    const money = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });
    const format = value => money.format(Number(value) / 100).replace(/^-/, "−");
    const withCurrency = value => `${format(value)} ${currency}`;
    const range = (low, high, unit = currency) => `≈ ${low === high ? "" : `${format(low)}–`}${format(high)} ${unit}`;
    const shareOfRrp = payout => {
        const numerator = payout * 10000n;
        return (numerator < 0n ? numerator - rrp + 1n : numerator) / rrp;
    };
    let lastPrice = "";

    return planned => {
        if (planned === lastPrice) return;
        lastPrice = planned;
        for (const caption of captions) caption.hidden = !planned;
        if (!planned) {
            for (const [element, text] of original) element.textContent = text;
            return;
        }
        const price = toMinorUnits(planned);
        base.textContent = withCurrency(price);
        const results = {};
        for (const [scheme, tariff, fees] of tariffs) {
            const { commission, acquiring } = feesAtPrice(price, fees);
            const low = commission + acquiring + fees.fixedLow;
            const high = commission + acquiring + fees.fixedHigh;
            const payoutLow = price - high;
            const payoutHigh = price - low;
            results[scheme] = {
                commission: withCurrency(commission),
                acquiring: tariff.acquiring === null ? "—" : withCurrency(acquiring),
                total: range(low, high),
                payout: range(payoutLow, payoutHigh),
                payout_rrp: rrp > 0n ? range(shareOfRrp(payoutLow), shareOfRrp(payoutHigh), "%") : "—",
            };
        }
        for (const [scheme, elements] of fields) {
            for (const element of elements) {
                element.textContent = results[element.dataset.costScheme || scheme][element.dataset.costValue];
            }
        }
    };
}

for (const row of document.querySelectorAll(".pricing-row")) {
    const price = row.querySelector('input[name="new_prices"]');
    const minimum = row.querySelector(".min-price-input");
    const percent = row.querySelector('input.percent-input[name="percentages"]');
    const exit = row.querySelector(".promo-exit");
    const exitWarning = row.querySelector(".promo-exit-reason");
    const choice = row.querySelector('input[name="promo_choices"]');
    const target = row.querySelector(".boost-target");
    const discount = row.querySelector(".calculated-discount");
    const boost = row.querySelector(".boost-forecast");
    const boostEmpty = row.querySelector(".boost-empty");
    const offers = JSON.parse(row.dataset.promoOffers);
    const isMarkdown = row.dataset.markdown === "true";
    const isResult = row.dataset.mode === "result";
    const updatePayout = bindPayoutForecast(row);
    const saved = price && comparisonRows.get(row.id);
    const draft = saved && saved.isMarkdown === isMarkdown ? saved : null;
    let manualMinimum = draft?.minimum ?? minimum?.value ?? "";
    let beforeExit = draft?.beforeExit;
    if (draft) {
        price.value = draft.price;
        if (percent) percent.value = draft.percent;
        if (choice) choice.value = draft.choice;
    }
    if (price) {
        rowEditors.set(row.id, () => ({
            checked: Boolean(row.querySelector(".discount-row-choice")?.checked),
            price: price.value,
            minimum: manualMinimum,
            percent: percent?.value || "",
            choice: choice?.value || "price",
            beforeExit,
            isMarkdown,
        }));
    } else {
        comparisonRows.delete(row.id);
    }

    function updateForecast() {
        const leaving = (choice?.value || row.dataset.plannedChoice) === "leave_all";
        const planned = isMarkdown || isResult ? "" : amount(price?.value || row.dataset.plannedPrice || "");
        if (exit) {
            price.readOnly = leaving;
            if (percent) percent.readOnly = leaving;
            exit.textContent = leaving ? "Отменить выход" : "Выйти из всех";
        }
        if (exitWarning) exitWarning.hidden = !leaving;
        const previous = Number(row.dataset.currentPrice);
        const baseline = Number(row.dataset.oldPrice);
        const effective = planned ? Number(planned) : previous;
        updatePayout?.(effective === previous ? "" : planned);
        if (minimum) {
            minimum.readOnly = Boolean(planned && (leaving || Number(planned) !== previous));
            minimum.value = minimum.readOnly ? planned.replace(".", ",") : manualMinimum;
        }
        discount.textContent = baseline > 0 && effective > 0
            ? `${percentFormat.format(Math.max(0, (1 - effective / baseline) * 100))}%` : "—";
        const estimates = planned
            ? offers.map(offer => estimatedBoost(offer, Number(planned))).filter(value => value !== null) : [];
        boost.hidden = !estimates.length;
        boost.textContent = estimates.length ? `≈ ${percentFormat.format(Math.max(...estimates))}%` : "";
        boost.title = "Оценка по порогам Ozon. Фактический буст определяет Ozon.";
        if (boostEmpty) boostEmpty.hidden = !boost.hidden;
        if (target) target.hidden = leaving;
    }

    price?.addEventListener("input", () => {
        if (percent) percent.value = "";
        updateForecast();
    });
    percent?.addEventListener("input", () => {
        price.value = priceFromDiscount(row.dataset.oldPrice, percent.value);
        updateForecast();
    });
    minimum?.addEventListener("input", () => { manualMinimum = minimum.value; });
    exit?.addEventListener("click", () => {
        if (choice.value === "leave_all") {
            choice.value = "price";
            price.value = beforeExit?.price || "";
            if (percent) percent.value = beforeExit?.percent || "";
        } else {
            beforeExit = { price: price.value, percent: percent?.value };
            choice.value = "leave_all";
            price.value = row.dataset.oldPrice.replace(".", ",");
            if (percent) percent.value = "";
        }
        updateForecast();
    });
    if (exit) exit.hidden = false;
    target?.addEventListener("click", () => {
        price.value = target.dataset.price;
        if (percent) percent.value = "";
        price.focus();
        updateForecast();
    });
    updateForecast();
}
