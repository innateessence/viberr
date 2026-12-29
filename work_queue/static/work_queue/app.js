(function () {
  var root = document.documentElement;
  var navigation = document.querySelector(".app-navigation");
  if (navigation) {
    var menu = navigation.querySelector("summary");
    var narrow = window.matchMedia("(max-width: 800px)");
    function updateNavigation() {
      var returnFocus = narrow.matches && navigation.contains(document.activeElement);
      navigation.open = !narrow.matches;
      if (returnFocus) { menu.focus(); }
    }
    navigation.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && narrow.matches && navigation.open) {
        event.preventDefault();
        navigation.open = false;
        menu.focus();
      }
    });
    narrow.addEventListener("change", updateNavigation);
    updateNavigation();
  }
  function openPanel(id, focus) {
    var panel = document.getElementById(id);
    if (!panel || !panel.matches('details.add-panel')) { return; }
    panel.open = true;
    if (focus) {
      panel.scrollIntoView({block: 'start'});
      var input = panel.querySelector('input:not([type="hidden"]), select, textarea');
      if (input) { input.focus({preventScroll: true}); }
    }
  }
  document.querySelectorAll('[data-open-panel]').forEach(function (link) {
    link.addEventListener('click', function (event) {
      event.preventDefault();
      openPanel(link.dataset.openPanel, true);
    });
  });
  document.querySelectorAll('[data-close-panel]').forEach(function (button) {
    button.addEventListener('click', function () {
      var panel = button.closest('details');
      panel.open = false;
      var opener = document.querySelector('[data-open-panel="' + panel.id + '"]') || panel.querySelector('summary');
      if (opener) { opener.focus(); }
    });
  });
  function openHash() { openPanel(location.hash.slice(1), false); }
  window.addEventListener('hashchange', openHash);
  openHash();

  document.querySelectorAll('[data-project-editor] [data-publication-workflow]').forEach(function (control) {
    var publish = control.querySelector('input');
    var workflow = publish.form.elements[control.dataset.publicationWorkflow];
    var mode = publish.form.elements.mode;
    if (!workflow) { return; }
    function updatePublicationSwitch() {
      publish.disabled = !workflow.checked || (mode && mode.value !== 'contribute');
      if (publish.disabled) { publish.checked = false; }
    }
    workflow.addEventListener('change', updatePublicationSwitch);
    if (mode) { mode.addEventListener('change', updatePublicationSwitch); }
    updatePublicationSwitch();
  });

  var accessReview = document.querySelector('[data-access-review]');
  if (accessReview) { accessReview.focus(); }

  document.querySelectorAll('[data-copy-finding]').forEach(function (button) {
    var finding = button.closest('[data-finding]');
    var code = finding.querySelector('[data-finding-code]');
    var status = finding.querySelector('[data-copy-status]');
    var fallback = finding.querySelector('[data-copy-fallback]');
    button.hidden = false;
    button.addEventListener('click', async function () {
      var parts = [
        'Impact: ' + finding.querySelector('[data-finding-impact]').textContent.trim(),
        'Evidence: ' + finding.querySelector('[data-finding-evidence]').textContent.trim(),
        code.textContent.trim() + '\n' + code.href
      ];
      if (finding.querySelector('[data-finding-sensitive]')) {
        parts.unshift('Sensitive finding');
      }
      var text = parts.join('\n\n');
      if (window.isSecureContext && navigator.clipboard) {
        try {
          await navigator.clipboard.writeText(text);
          fallback.parentElement.hidden = true;
          status.textContent = 'Copied.';
          return;
        } catch (error) {
          // Use the selectable field when the browser denies clipboard access.
        }
      }
      fallback.value = text;
      fallback.parentElement.hidden = false;
      fallback.focus();
      fallback.select();
      try {
        if (document.execCommand('copy')) {
          fallback.parentElement.hidden = true;
          button.focus();
          status.textContent = 'Copied.';
          return;
        }
      } catch (error) {
        // Keep the selected text available when legacy copy is unavailable.
      }
      status.textContent = 'Copy the selected text.';
    });
  });
  root.classList.add('js');
})();
