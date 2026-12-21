(() => {
  const routes = Array.from(document.querySelectorAll("[data-route]"));
  const catalog = Array.from(document.getElementById("runner-claude-models").options);
  const fixes = routes[0].querySelector("[data-route-connection]");

  for (const route of routes) {
    const connection = route.querySelector("[data-route-connection]");
    const input = route.querySelector("[data-route-model]");
    const label = input.labels[0];
    const select = document.createElement("select");
    const custom = "__custom__";
    select.id = `${input.id}_choice`;
    for (const name of ["aria-describedby", "aria-invalid"]) {
      if (input.hasAttribute(name)) select.setAttribute(name, input.getAttribute(name));
    }
    label.htmlFor = select.id;
    input.setAttribute("aria-label", "Custom model ID");
    input.before(select);

    let provider;
    let account;
    let models = [];
    function updateChoices() {
      const inherits = connection.value === "inherit";
      const active = inherits ? fixes : connection;
      const nextAccount = active.value;
      const nextProvider = active.selectedOptions[0]?.dataset.provider ||
        (nextAccount === "" ? active.dataset.savedProvider : "");
      const matching = catalog.filter((option) =>
        option.dataset.backend === nextProvider &&
        (!option.dataset.connection || option.dataset.connection === nextAccount)
      );
      const current = matching.some((option) => option.value === input.value);
      if (!current && (provider !== undefined && provider !== nextProvider ||
          account !== nextAccount && models.some((option) => option.value === input.value))) {
        input.value = "";
      }
      provider = nextProvider;
      account = nextAccount;
      models = matching;
      select.replaceChildren(
        new Option(inherits ? "Same as fixes" : "Choose a model", ""),
        ...matching.map((option) => new Option(option.value, option.value)),
        new Option("Enter a custom model ID", custom),
      );
      const isCustom = input.value !== "" && !matching.some((option) => option.value === input.value);
      select.value = isCustom ? custom : input.value;
      input.hidden = !isCustom;
    }

    select.addEventListener("change", () => {
      const isCustom = select.value === custom;
      if (!isCustom || input.hidden) input.value = isCustom ? "" : select.value;
      input.hidden = !isCustom;
      if (isCustom) input.focus();
    });
    connection.addEventListener("change", updateChoices);
    if (connection !== fixes) {
      fixes.addEventListener("change", () => {
        if (connection.value === "inherit") updateChoices();
      });
    }
    updateChoices();
  }
})();
