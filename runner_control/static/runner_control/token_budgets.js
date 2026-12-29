(() => {
  const payload = document.getElementById("budget-preview-options");
  const options = payload ? JSON.parse(payload.textContent) : {};

  function beforeReset(offset) {
    const hours = Math.floor(offset / 60);
    const minutes = offset % 60;
    const parts = [hours && `${hours}h`, minutes && `${minutes}m`].filter(Boolean);
    return `${parts.join(" ")} before reset`;
  }

  for (const windowFields of document.querySelectorAll("[data-budget-window]")) {
    const preview = windowFields.querySelector("[data-budget-preview]");
    windowFields.addEventListener("change", () => {
      const reserve = windowFields.querySelector("[data-budget-reserve] select");
      const target = options[reserve.value]?.target ?? 0;
      const drains = Array.from(windowFields.querySelectorAll("[data-budget-drains] input:checked"))
        .map((input) => options[input.value])
        .filter(Boolean)
        .sort((a, b) => b.minutes - a.minutes);
      const lines = drains.length ? [
        `Earlier than ${beforeReset(drains[0].minutes)} · ${target}% reserve`,
        ...drains.map((stage) => `From ${beforeReset(stage.minutes)} · ${stage.target}% target`),
        `After reset with a fresh reading · ${target}% reserve`,
      ] : [`Usual reserve · ${target}% remaining`];
      preview.replaceChildren(...lines.map((line) => {
        const item = document.createElement("li");
        item.textContent = line;
        return item;
      }));
    });
  }

  const kind = document.querySelector("[data-budget-kind] select");
  const timing = document.querySelector("[data-budget-timing]");
  if (kind && timing) {
    const showTiming = () => {
      timing.hidden = kind.value !== "drain";
      for (const input of timing.querySelectorAll("input")) {
        input.disabled = timing.hidden;
      }
    };
    kind.addEventListener("change", showTiming);
    showTiming();
  }
})();
