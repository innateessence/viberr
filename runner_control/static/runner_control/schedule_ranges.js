(() => {
  const editor = document.querySelector("[data-schedule-ranges]");
  if (!editor) return;

  const mode = editor.closest("form").querySelector("#id_schedule_mode");
  const fields = editor.querySelector("[data-range-fields]");
  const list = editor.querySelector("[data-range-list]");
  const template = editor.querySelector("[data-range-template]");
  const add = editor.querySelector("[data-add-range]");
  const limit = editor.querySelector("[data-range-limit]");
  const maxRanges = Number(editor.dataset.maxRanges);
  let nextIndex = list.children.length;

  function syncMode() {
    fields.disabled = mode.value !== "windows";
  }

  function syncRanges() {
    Array.from(list.children).forEach((range, index) => {
      const title = `Time range ${index + 1}`;
      const remove = range.querySelector("[data-remove-range]");
      range.querySelector("[data-range-title]").textContent = title;
      range.querySelector("[data-day-presets]").hidden = false;
      remove.setAttribute("aria-label", `Remove ${title.toLowerCase()}`);
      remove.hidden = false;
    });
    add.disabled = list.children.length >= maxRanges;
    limit.hidden = !add.disabled;
  }

  function syncOvernight(range) {
    const start = range.querySelector("[data-start-time]").value;
    const end = range.querySelector("[data-end-time]").value;
    range.querySelector("[data-overnight]").hidden = !(start && end && end < start);
  }

  add.addEventListener("click", () => {
    const fragment = template.content.cloneNode(true);
    for (const input of fragment.querySelectorAll("input")) {
      input.name = input.name.replace("__index__", String(nextIndex));
      if (input.type === "hidden") input.value = String(nextIndex);
    }
    nextIndex += 1;
    const firstDay = fragment.querySelector("[data-range-day]");
    list.append(fragment);
    syncRanges();
    firstDay.focus();
  });

  list.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    const range = button.closest("[data-time-range]");
    if (button.matches("[data-remove-range]")) {
      const nearby = range.nextElementSibling || range.previousElementSibling;
      range.remove();
      syncRanges();
      (nearby?.querySelector("[data-remove-range]") || add).focus();
    } else if (button.matches("[data-day-preset]")) {
      const preset = button.dataset.dayPreset;
      for (const day of range.querySelectorAll("[data-range-day]")) {
        const weekday = Number(day.value) < 5;
        day.checked = preset === "all" || (preset === "weekdays" ? weekday : !weekday);
      }
    }
  });

  list.addEventListener("input", (event) => {
    if (event.target.type === "time") syncOvernight(event.target.closest("[data-time-range]"));
  });
  mode.addEventListener("change", syncMode);
  window.addEventListener("pageshow", syncMode);
  add.hidden = false;
  syncMode();
  syncRanges();
})();
