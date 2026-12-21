(() => {
  const kinds = {github: "token", codex: "login", claude: "login", opencode: "connection"};

  for (const form of document.querySelectorAll("[data-provider-form]")) {
    const provider = form.elements.provider;
    const kind = form.elements.kind;
    const secret = form.elements.secret;
    const endpoint = form.elements.connection_endpoint;
    function updateFields(changeKind) {
      const selected = kinds[provider.value];
      if (changeKind && selected) kind.value = selected;
      kind.closest(".field").hidden = Boolean(selected && kind.value === selected && !kind.closest(".field").querySelector(".field-error"));
      secret.closest(".field").hidden = Boolean(
        provider.value && provider.value !== "github" && !secret.closest(".field").querySelector(".field-error")
      );
      endpoint.closest(".field").hidden = Boolean(
        provider.value !== "opencode" && !endpoint.closest(".field").querySelector(".field-error")
      );
      secret.disabled = secret.closest(".field").hidden;
      endpoint.disabled = endpoint.closest(".field").hidden;
    }
    provider.addEventListener("change", () => updateFields(true));
    updateFields(false);
  }

  const check = document.querySelector("[data-login-auto-check]");
  if (check) {
    const timer = window.setTimeout(() => check.requestSubmit(), 2500);
    for (const form of document.querySelectorAll(".subscription-login form")) {
      form.addEventListener("submit", () => window.clearTimeout(timer), {once: true});
    }
  }
})();
