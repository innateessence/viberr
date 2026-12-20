(() => {
  const backend = document.querySelector("[data-model-backend]");
  const models = document.getElementById("runner-claude-models");
  const connection = document.querySelector("[data-model-connection]");
  const choices = Array.from(models.options);
  const customValue = "__custom__";

  for (const input of backend.form.querySelectorAll("[data-model-blank]")) {
    const label = input.labels[0];
    const select = document.createElement("select");
    select.id = `${input.id}_choice`;
    select.setAttribute("aria-describedby", input.getAttribute("aria-describedby"));
    label.htmlFor = select.id;
    input.setAttribute("aria-label", `Custom ${label.textContent.trim().toLowerCase()} ID`);
    input.removeAttribute("list");
    input.before(select);

    let customModel = "";
    let catalogModel = "";
    function updateChoices(initial = false) {
      const matching = choices.filter((option) =>
        (!backend.value || option.dataset.backend === backend.value) &&
        (!option.dataset.connection || option.dataset.connection === connection.value)
      );
      const selected = matching.find((option) => option.value === input.value);
      if (catalogModel && !selected) input.value = "";
      if (initial || catalogModel) {
        catalogModel = selected?.dataset.connection ? selected.value : "";
      }
      select.replaceChildren(
        new Option(input.dataset.modelBlank, ""),
        ...matching.map((option) => new Option(option.value, option.value)),
        new Option("Enter a custom model ID", customValue),
      );
      const usesCustomModel = input.value !== "" && !matching.some((option) => option.value === input.value);
      select.value = usesCustomModel ? customValue : input.value;
      input.hidden = !usesCustomModel;
      if (usesCustomModel) customModel = input.value;
    }

    select.addEventListener("change", () => {
      if (!input.hidden) customModel = input.value;
      const usesCustomModel = select.value === customValue;
      input.value = usesCustomModel ? customModel : select.value;
      catalogModel = choices.some((option) =>
        option.dataset.connection === connection.value && option.value === select.value
      ) ? select.value : "";
      input.hidden = !usesCustomModel;
      if (usesCustomModel) input.focus();
    });

    backend.addEventListener("change", () => updateChoices());
    connection.addEventListener("change", () => updateChoices());
    updateChoices(true);
  }
})();
