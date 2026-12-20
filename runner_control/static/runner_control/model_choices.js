(() => {
  const backend = document.querySelector("[data-model-backend]");
  const models = document.getElementById("runner-claude-models");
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
    function updateChoices() {
      const matching = choices.filter((option) => !backend.value || option.dataset.backend === backend.value);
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
      input.hidden = !usesCustomModel;
      if (usesCustomModel) input.focus();
    });

    backend.addEventListener("change", updateChoices);
    updateChoices();
  }
})();
