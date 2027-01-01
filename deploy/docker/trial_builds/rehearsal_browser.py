"""Capture the actual Queue and History served by the disposable rehearsal app."""

from hashlib import sha256
import json
from pathlib import Path
import re
from socket import gethostbyname
import sys
from time import monotonic, sleep
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

from playwright.sync_api import expect, sync_playwright

# Chromium upgrades the `app` alias to HTTPS, but the fixture serves HTTP.
BASE = f"http://{gethostbyname('app')}:8796"
ARTIFACTS = Path("/artifacts")
VIEWPORTS = {
    "desktop": {"width": 1440, "height": 1050},
    "phone": {"width": 390, "height": 844},
}


def control(action):
    request = Request(
        f"{BASE}/rehearsal/{action}/",
        data=b"{}",
        headers={
            "Authorization": "Bearer trial-rehearsal-runner",
            "Content-Type": "application/json",
        },
    )
    with build_opener(ProxyHandler({})).open(request, timeout=10) as response:
        return json.load(response)


def wait_for_open_pull():
    deadline = monotonic() + 1200
    while monotonic() < deadline:
        try:
            if control("wait-captures")["ready"]:
                return
        except URLError:
            pass
        sleep(1)
    raise RuntimeError("The app did not reach the open pull request phase.")


def open_page(page, path, heading):
    response = page.goto(f"{BASE}{path}", wait_until="load", timeout=12000)
    if response is None or response.status != 200 or page.url != f"{BASE}{path}":
        raise RuntimeError("The rehearsal app did not serve the expected page.")
    title = page.get_by_role("heading", name=heading, exact=True, level=1)
    expect(title).to_be_visible()


def capture(page, name, viewport, *, element=None, full_page=True):
    if not page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"):
        raise RuntimeError("The rehearsal page overflows its viewport.")
    filename = f"{name}.png"
    options = {"path": str(ARTIFACTS / filename), "timeout": 12000}
    if element is None:
        content = page.screenshot(full_page=full_page, **options)
    else:
        content = element.screenshot(**options)
    return {
        "path": filename,
        "url": page.url,
        "viewport": viewport,
        "bytes": len(content),
        "sha256": sha256(content).hexdigest(),
    }


def queue_captures(page, name, viewport, proof):
    open_page(page, f"/queue/?project={proof['project_id']}&readiness=waiting", "Queue")
    row = page.get_by_role("row").filter(has_text="Implement the shared frame protocol")
    expect(row.locator(".queue-readiness .status-pill")).to_have_text(
        "Waiting for dependency"
    )
    expect(row.locator(".readiness-reason")).to_have_text(
        "Waiting for verified merge of #1."
    )
    summary = row.locator(".readiness-details > summary")
    summary.focus()
    expect(summary).to_be_focused()
    page.keyboard.press("Enter")
    details = row.locator(".readiness-detail-body")
    expect(details).to_contain_text("Prerequisites #1.")
    expect(details).to_contain_text("A human must merge the prerequisite pull request.")
    blocker = details.get_by_role(
        "link", name="Issue #1 · blocking prerequisite", exact=True
    )
    page.keyboard.press("Tab")
    expect(blocker).to_be_focused()
    expect(blocker).to_have_attribute(
        "href", "https://github.com/example/project/issues/1"
    )
    expect(details.get_by_role("button", name="Ignore", exact=True)).to_be_visible()
    expect(details.get_by_role("button")).to_have_count(1)
    style = page.request.get(f"{BASE}/static/work_queue/queue.css", timeout=5000)
    if style.status != 200 or "text/css" not in style.headers.get("content-type", ""):
        raise RuntimeError("The app image did not serve Queue styles.")
    captures = [capture(page, f"queue-waiting-{name}", viewport)]
    run_id = delivered_runs(proof)[1]
    open_page(page, f"/runner/runs/{run_id}/", "Bootstrap paired frame readers")
    execution = page.locator("section:has(> #execution)")
    review = execution.get_by_text("Awaiting human review")
    expect(review).to_be_visible()
    review.scroll_into_view_if_needed()
    captures.append(
        capture(page, f"history-awaiting-review-{name}", viewport, full_page=False)
    )
    return captures


def delivered_runs(proof):
    return {
        entry["number"]: entry["id"]
        for entry in proof["runs"]
        if entry["outcome"] == "delivered"
    }


def open_automatic_checks(page):
    link = page.get_by_role("link", name="Automatic checks", exact=True)
    link.focus()
    expect(link).to_be_focused()
    page.keyboard.press("Enter")
    expect(page).to_have_url(re.compile(r"#automatic-checks$"))
    evidence = page.get_by_role("region", name="Automatic checks", exact=True)
    expect(
        evidence.get_by_role("heading", name="Automatic checks", exact=True)
    ).to_be_in_viewport()
    return evidence


def history_captures(page, name, viewport, proof):
    open_page(page, "/runner/runs/", "History")
    history = page.get_by_role("region", name="Run history table", exact=True)
    expect(history.get_by_text("Fixed privately", exact=True)).to_be_visible()
    expect(history.get_by_text("delivered", exact=True)).to_have_count(2)
    captures = [capture(page, f"history-{name}", viewport)]
    runs = delivered_runs(proof)
    open_page(page, f"/runner/runs/{runs[1]}/", "Bootstrap paired frame readers")
    execution = page.locator("section:has(> #execution)")
    merge = execution.get_by_text("Verified human merge")
    expect(merge).to_be_visible()
    merge.scroll_into_view_if_needed()
    captures.append(capture(page, f"history-merge-{name}", viewport, full_page=False))
    inherited = (
        open_automatic_checks(page)
        .get_by_role("heading", name="Inherited intake checks", exact=True)
        .locator("..")
    )
    expect(inherited).to_contain_text("required checks frozen by the original intake.")
    expect(inherited.get_by_text("Observed setup", exact=True)).to_have_count(0)
    expect(inherited.get_by_text("Reused downloads", exact=True)).to_have_count(0)
    open_page(page, f"/runner/runs/{runs[2]}/", "Implement the shared frame protocol")
    execution = page.locator("section:has(> #execution)")
    expect(execution.get_by_text("Validation passed", exact=False)).to_be_visible()
    expect(execution.get_by_role("link", name="Delivered pull request")).to_be_visible()
    execution.scroll_into_view_if_needed()
    captures.append(
        capture(page, f"history-protocol-{name}", viewport, full_page=False)
    )
    evidence = open_automatic_checks(page)
    dependent_run = next(entry for entry in proof["runs"] if entry["id"] == runs[2])
    candidate = dependent_run["factory_proof"]["build"]["head_sha"]
    expect(evidence.get_by_text(candidate, exact=True)).to_be_visible()
    expect(
        evidence.get_by_role("heading", name="Intake setup", exact=True)
    ).to_be_visible()
    for label in ("Builder checks", "Independent verification"):
        section = evidence.get_by_role("heading", name=label, exact=True).locator("..")
        expect(section.get_by_text("Passed", exact=True)).to_be_visible()
        expect(section.get_by_text("Observed setup", exact=True)).to_be_visible()
        expect(
            section.get_by_text("Reused downloads", exact=True)
            .locator("..")
            .locator("dd")
        ).to_have_text("0")
        expect(section.get_by_text("Tests 2", exact=False)).to_have_count(2)
        expect(section.get_by_text("Observed outputs 1", exact=True)).to_have_count(1)
        expect(section.get_by_text("Tests 0", exact=False)).to_have_count(0)
    for token in (
        "trial-rehearsal-writer",
        "trial-rehearsal-runner",
        "trial-rehearsal-operator",
    ):
        if token in page.content():
            raise RuntimeError("The rehearsal exposed a credential fragment.")
    captures.append(
        capture(page, f"history-project-setup-{name}", viewport, element=evidence)
    )
    return captures


def main():
    phase = sys.argv[1]
    if phase == "waiting":
        wait_for_open_pull()
        check = queue_captures
    elif phase == "history":
        check = history_captures
    else:
        raise RuntimeError("Select the waiting or history browser phase.")
    proof = control("proof")
    captures = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for name, viewport in VIEWPORTS.items():
            context = browser.new_context(
                viewport=viewport, is_mobile=name == "phone", has_touch=name == "phone"
            )
            context.route(
                "**/*",
                lambda route: (
                    route.continue_()
                    if route.request.url.startswith(f"{BASE}/")
                    else route.abort()
                ),
            )
            page = context.new_page()
            try:
                captures.extend(check(page, name, viewport, proof))
            finally:
                context.close()
        browser.close()
    (ARTIFACTS / f"rehearsal-{phase}.json").write_text(
        json.dumps({"schema_version": 1, "captures": captures}, indent=2) + "\n"
    )
    if phase == "waiting":
        control("captures-complete")


if __name__ == "__main__":
    main()
