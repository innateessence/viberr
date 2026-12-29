(() => {
  const {protocol, hostname, origin} = window.location;
  const loopback = ["localhost", "127.0.0.1", "[::1]"].includes(hostname);
  if (!window.isSecureContext || !(protocol === "https:" || (protocol === "http:" && loopback))) {
    return;
  }

  async function discardErrorBody(response) {
    if (response.body === null) return;
    const reader = response.body.getReader();
    let remaining = 4096;
    for (;;) {
      const {done, value} = await reader.read();
      if (done) return;
      remaining -= value.byteLength;
      if (remaining < 0) {
        await reader.cancel();
        return;
      }
    }
  }

  async function download(response, {digestHeader, downloadName, downloadSha256, downloadSize}) {
    const expected = response.headers.get(digestHeader);
    if (!expected || !/^[0-9a-f]{64}$/.test(expected)) return false;
    if (downloadSha256 !== undefined && expected !== downloadSha256) return false;
    const bytes = await response.arrayBuffer();
    if (downloadSize !== undefined && bytes.byteLength !== Number(downloadSize)) return false;
    const hash = await crypto.subtle.digest("SHA-256", bytes);
    const actual = Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, "0")).join("");
    if (actual !== expected) return false;
    const link = document.createElement("a");
    const url = URL.createObjectURL(new Blob([bytes], {type: "application/octet-stream"}));
    link.href = url;
    link.download = downloadName;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    return true;
  }

  for (const group of document.querySelectorAll("[data-private-actions]")) {
    const form = group.querySelector("form");
    const token = form.querySelector("[data-private-token]");
    const status = group.querySelector("[data-private-action-status]");
    let submitting = false;

    form.addEventListener("submit", async event => {
      event.preventDefault();
      if (submitting) return;
      const button = event.submitter;
      if (!button || button.disabled) return;
      const publication = Boolean(button.dataset.privateRequest);
      const path = button.dataset.privateRequest || button.dataset.privateDownload;
      const url = new URL(path, origin);
      if (url.origin !== origin || url.username || url.password) {
        token.value = "";
        status.textContent = "This protected action is unavailable.";
        return;
      }
      const credential = token.value.trim();
      token.value = "";
      if (!credential || /\s/.test(credential)) {
        status.textContent = "Enter the operator API token.";
        token.focus();
        return;
      }

      submitting = true;
      form.setAttribute("aria-busy", "true");
      status.textContent = publication ? "Requesting a PR…" : "Verifying download…";
      try {
        const response = await fetch(url, {
          method: publication ? "POST" : "GET",
          headers: {Authorization: `Bearer ${credential}`},
          mode: "same-origin",
          redirect: "error",
          credentials: "omit",
          cache: "no-store",
          referrerPolicy: "no-referrer",
        });
        if (!response.ok) {
          // The HTTP status determines the outcome even if the error body stalls or fails.
          void discardErrorBody(response).catch(() => {});
        }
        if (response.status === 401) {
          status.textContent = "The operator API token was rejected.";
          token.focus();
        } else if (response.status === 503) {
          status.textContent = "The operator API is unavailable.";
        } else if (response.status === 404 || response.status === 409) {
          status.textContent = "This action is no longer available. Refresh History for the current status.";
          button.disabled = true;
        } else if (!response.ok) {
          throw new Error();
        } else if (publication) {
          const result = await response.json();
          if (!/^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(result.request_id)) throw new Error();
          button.disabled = true;
          status.textContent = "PR requested.";
          window.location.reload();
        } else {
          status.textContent = await download(response, button.dataset)
            ? "Download started."
            : "The download failed digest verification.";
        }
      } catch {
        if (publication) {
          button.disabled = true;
          status.textContent = "The request could not be confirmed. Refresh History before requesting again.";
        } else {
          status.textContent = "The download failed. Enter the operator API token to try again.";
        }
      } finally {
        submitting = false;
        form.removeAttribute("aria-busy");
      }
    });

    window.addEventListener("pagehide", () => { token.value = ""; });
    window.addEventListener("pageshow", event => {
      if (event.persisted) window.location.reload();
    });
    status.textContent = "";
    token.disabled = false;
    form.hidden = false;
  }
})();
