const orderForm = document.querySelector("[data-runner-order]");

if (orderForm && "PointerEvent" in window && "requestSubmit" in orderForm) {
    const rows = Array.from(orderForm.querySelectorAll("[data-profile]"));
    const handles = orderForm.querySelectorAll("[data-drag-handle]");
    let drag = null;
    let target = null;
    let side = null;

    function clearTarget() {
        if (target) delete target.dataset.drop;
        target = null;
        side = null;
    }

    function stopDrag() {
        if (!drag) return;
        const { handle, pointer, row } = drag;
        drag = null;
        clearTarget();
        delete row.dataset.dragging;
        if (handle.hasPointerCapture(pointer)) handle.releasePointerCapture(pointer);
    }

    function markTarget(event) {
        clearTarget();
        const hovered = document.elementFromPoint(event.clientX, event.clientY)?.closest("[data-profile]");
        if (!rows.includes(hovered) || hovered === drag.row) return;
        const bounds = hovered.getBoundingClientRect();
        target = hovered;
        side = event.clientY < (bounds.top + bounds.bottom) / 2 ? "before" : "after";
        target.dataset.drop = side;
    }

    function submitDrop(event) {
        if (drag?.pointer !== event.pointerId) return;
        markTarget(event);
        const source = drag.row;
        const destination = target;
        const insertAfter = side === "after";
        stopDrag();
        if (!destination) return;
        const changed = rows.filter((row) => row !== source);
        const position = changed.indexOf(destination) + Number(insertAfter);
        if (position === rows.indexOf(source)) return;
        changed.splice(position, 0, source);
        const order = orderForm.elements.namedItem("order");
        const moved = orderForm.elements.namedItem("moved");
        order.value = changed.map((row) => row.dataset.profile).join(",");
        moved.value = source.dataset.profile;
        moved.disabled = order.disabled = false;
        orderForm.requestSubmit();
        moved.disabled = order.disabled = true;
    }

    for (const handle of handles) {
        handle.hidden = false;
        handle.addEventListener("pointerdown", (event) => {
            if (drag || !event.isPrimary || event.button !== 0) return;
            const row = handle.closest("[data-profile]");
            drag = { handle, row, pointer: event.pointerId };
            row.dataset.dragging = "";
            handle.setPointerCapture(event.pointerId);
            event.preventDefault();
        });
        handle.addEventListener("pointermove", (event) => {
            if (drag?.pointer === event.pointerId) markTarget(event);
        });
        handle.addEventListener("pointerup", submitDrop);
        handle.addEventListener("pointercancel", stopDrag);
        handle.addEventListener("lostpointercapture", stopDrag);
    }
    if (handles.length) {
        orderForm.querySelector("[data-arrow-help]").hidden = true;
        orderForm.querySelector("[data-drag-help]").hidden = false;
        document.addEventListener("keydown", (event) => {
            if (event.key === "Escape") stopDrag();
        });
    }
}
