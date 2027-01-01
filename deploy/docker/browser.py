"""Capture real browser PNGs from the disposable Docker application."""

import asyncio
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
from uuid import uuid4
from zipfile import ZipFile, ZipInfo

from playwright.async_api import async_playwright, expect
from viberr_runner.browser_receipts import (
    APP_RECEIPT_SCHEMA,
    COLOR_PREFERENCES,
    VIEWPORTS,
    capture_app_receipt,
    png_bytes,
    validate_binding,
    validate_capture_receipts,
)

ROOT = Path("/artifacts")
BASE = os.environ.get("VIBERR_BROWSER_BASE_URL", "http://viberr:8000")
BROWSER_LOOPBACK = "http://127.0.0.1:8000"


async def forward_loopback_browser(route):
    url = BASE + route.request.url.removeprefix(BROWSER_LOOPBACK)
    response = await route.fetch(url=url, max_redirects=0)
    await route.fulfill(response=response)


async def check_task_models(page):
    async def catalog_fixture(route):
        response = await route.fetch()
        catalog = """
for (const connection of document.querySelectorAll("[data-route-connection]")) {
  for (const [id, provider, account] of [
    ["90001", "opencode", "Home Ollama"], ["90002", "opencode", "Second Ollama"],
    ["90003", "codex", "Personal Codex"], ["90004", "claude", "Studio Claude"],
  ]) {
    const option = new Option(account, id);
    option.dataset.provider = provider;
    connection.append(option);
  }
}
for (const [id, model] of [["90001", "first:latest"], ["90002", "second:latest"]]) {
  const option = new Option(model, model);
  Object.assign(option.dataset, {backend: "opencode", connection: id});
  document.getElementById("runner-claude-models").append(option);
}
"""
        await route.fulfill(
            status=response.status,
            content_type="application/javascript",
            body=catalog + (await response.text()),
        )

    await page.route(
        "**/static/runner_control/model_choices.js", catalog_fixture, times=1
    )
    await page.reload(wait_until="networkidle")
    fixes = page.get_by_role("group", name="Fix issues", exact=True)
    review = page.get_by_role("group", name="Review PRs", exact=True)
    analysis = page.get_by_role("group", name="Analyze project", exact=True)
    fix_connection = fixes.get_by_label("Connection", exact=True)
    fix_model = fixes.get_by_label("Model", exact=True)
    review_model = review.get_by_label("Model", exact=True)
    analysis_model = analysis.get_by_label("Model", exact=True)

    await fix_connection.select_option("90001")
    await fix_model.select_option("first:latest")
    await review.get_by_label("Connection", exact=True).select_option("90003")
    await review_model.select_option("gpt-6.3-astra")
    await analysis.get_by_label("Connection", exact=True).select_option("inherit")
    await analysis_model.select_option(label="Enter a custom model ID")
    await analysis.get_by_label("Custom model ID", exact=True).fill(
        "custom-analysis:v2"
    )
    submitted = await fix_connection.evaluate("""connection => {
        const data = new FormData(connection.form);
        return ["implementation_model", "review_model", "analysis_model"]
            .map(field => data.getAll(`runner-${field}`));
    }""")
    if submitted != [["first:latest"], ["gpt-6.3-astra"], ["custom-analysis:v2"]]:
        raise RuntimeError("Task model controls did not submit the selected IDs.")

    await fix_connection.select_option("90002")
    await expect(fix_model).to_have_value("")
    await expect(fix_model.locator('option[value="second:latest"]')).to_have_count(1)
    await expect(analysis_model.locator('option[value="second:latest"]')).to_have_count(
        1
    )
    await expect(review_model).to_have_value("gpt-6.3-astra")
    await fix_connection.select_option("90003")
    await expect(analysis_model).to_have_value("")
    await expect(analysis_model.locator('option[value="gpt-6.2-sol"]')).to_have_count(1)
    await fix_model.select_option("gpt-6.2-sol")
    await review.get_by_label("Connection", exact=True).select_option("inherit")
    await review_model.select_option(label="Same as fixes")
    inherited = await fix_connection.evaluate(
        'connection => new FormData(connection.form).getAll("runner-review_model")'
    )
    if inherited != [""]:
        raise RuntimeError("A model inherited from fixes must submit one blank value.")
    await fix_connection.select_option("90004")
    await expect(fix_model).to_have_value("")
    await expect(fix_model.locator('option[value="claude-sonnet-5-5"]')).to_have_count(
        1
    )
    await expect(fix_model.locator('option[value="gpt-6.2-sol"]')).to_have_count(0)
    await fix_connection.select_option("disabled")
    await expect(fix_model).to_be_hidden()


async def check_schedule_ranges(page, name):
    await page.goto(BASE + "/schedules/", wait_until="networkidle")
    await page.get_by_role("link", name="Add schedule", exact=True).click()
    mode = page.get_by_label("Processing mode", exact=True)
    editor = page.get_by_role("region", name="Time ranges", exact=True)
    await expect(editor).to_be_hidden()
    await page.get_by_label("Name", exact=True).fill(
        f"Time ranges {name} {uuid4().hex[:8]}"
    )
    await page.get_by_label("Timezone", exact=True).fill("America/Los_Angeles")
    await mode.select_option(label="Scheduled time ranges")
    await expect(editor).to_be_visible()

    first = editor.get_by_role("group", name="Time range 1", exact=True)
    await first.get_by_role("button", name="Every day", exact=True).click()
    await expect(
        first.get_by_role("checkbox", name="Sunday", exact=True)
    ).to_be_checked()
    await first.get_by_label("Start time", exact=True).fill("03:00")
    await first.get_by_label("End time", exact=True).fill("10:00")

    add = editor.get_by_role("button", name="Add time range", exact=True)
    await add.click()
    await editor.get_by_role("button", name="Remove time range 2", exact=True).click()
    await add.click()
    second = editor.get_by_role("group", name="Time range 2", exact=True)
    monday = second.get_by_role("checkbox", name="Monday", exact=True)
    await expect(monday).to_be_focused()
    await second.get_by_role("button", name="Weekends", exact=True).click()
    await expect(monday).not_to_be_checked()
    await second.get_by_role("checkbox", name="Sunday", exact=True).uncheck()
    await second.get_by_label("Start time", exact=True).fill("22:00")

    save = page.get_by_role("button", name="Save schedule", exact=True)
    await save.click()
    await expect(second.get_by_text("Enter an end time.", exact=True)).to_be_visible()
    await expect(first.get_by_label("Start time", exact=True)).to_have_value("03:00")
    await expect(
        second.get_by_role("checkbox", name="Saturday", exact=True)
    ).to_be_checked()
    await second.get_by_label("End time", exact=True).fill("06:00")
    await expect(second.get_by_text("Ends the next day", exact=True)).to_be_visible()
    await mode.select_option("continuous")
    await expect(editor).to_be_hidden()
    await mode.select_option("windows")
    await expect(second.get_by_label("End time", exact=True)).to_have_value("06:00")
    await save.click()
    await page.get_by_role("status").filter(has_text="Schedule saved.").wait_for()
    await expect(first.get_by_label("End time", exact=True)).to_have_value("10:00")
    await expect(second.get_by_label("Start time", exact=True)).to_have_value("22:00")
    await expect(second.get_by_label("End time", exact=True)).to_have_value("06:00")


async def assert_dark_rendering(page, preference):
    appearance = await page.evaluate(
        """preference => {
        const style = getComputedStyle(document.documentElement);
        const channels = style.backgroundColor.match(/[0-9]+/g).slice(0, 3).map(Number);
        return {
            prefers: matchMedia(`(prefers-color-scheme: ${preference})`).matches,
            dark: style.colorScheme.split(" ").includes("dark") &&
                !style.colorScheme.split(" ").includes("light") &&
                channels.every(channel => channel < 80)
        };
    }""",
        preference,
    )
    if appearance != {"prefers": True, "dark": True}:
        raise RuntimeError(
            f"Viberr must render dark with a {preference} browser preference."
        )
    return "dark"


async def check_navigation(page, *, mobile):
    nav = page.get_by_role("navigation", name="Main navigation")
    menu = page.locator(".app-navigation > summary")
    if mobile:
        await expect(menu).to_be_visible()
        await expect(nav).to_be_hidden()
        for _ in range(3):
            await page.keyboard.press("Tab")
        await expect(menu).to_be_focused()
        await page.keyboard.press("Enter")
    await expect(nav).to_be_visible()
    await expect(nav.locator('[aria-current="page"]')).to_have_text("Queue")
    if mobile:
        await page.keyboard.press("Tab")
        await expect(nav.get_by_role("link").first).to_be_focused()
        await page.keyboard.press("Escape")
        await expect(nav).to_be_hidden()
        await expect(menu).to_be_focused()


async def capture_queue(context, page, *, path, binding, viewport, preference):
    response = await page.goto(BASE + "/", wait_until="networkidle")
    if response is None or response.status != 200 or page.url != BASE + "/":
        raise RuntimeError(
            "The Docker application did not serve its Dashboard home page."
        )
    await page.get_by_role("heading", name="Dashboard", exact=True).wait_for()
    await assert_dark_rendering(page, preference)

    bookmarked_url = BASE + "/queue/?theme=light"
    response = await page.goto(bookmarked_url, wait_until="networkidle")
    if response is None or response.status != 200 or page.url != bookmarked_url:
        raise RuntimeError(
            "The Docker application did not serve its bookmarked Queue page."
        )
    await page.get_by_role("heading", name="Queue", exact=True).wait_for()
    style = await context.request.get(BASE + "/static/work_queue/queue.css")
    if style.status != 200 or "text/css" not in style.headers.get("content-type", ""):
        raise RuntimeError(
            "Released static styles are missing from the application image."
        )
    theme = await assert_dark_rendering(page, preference)
    await page.evaluate("window.scrollTo(0, 0)")
    await page.screenshot(path=str(path), full_page=True)
    if binding is None:
        return {
            "path": str(path.relative_to(ROOT)),
            "bytes": len(png_bytes(path)),
            "viewport": viewport,
            "theme": theme,
            "color_preference": preference,
        }
    return capture_app_receipt(
        binding,
        path,
        receipt_path=Path("/screenshots") / path.relative_to(ROOT),
        url=page.url,
        viewport=viewport,
        theme=theme,
        color_preference=preference,
    )


async def check_configuration(page, name, folder, *, disposable):
    captures = []

    async def screenshot(prefix):
        path = folder / f"{prefix}-{name}.png"
        await page.screenshot(path=str(path), full_page=True)
        captures.append(
            {"path": str(path.relative_to(ROOT)), "bytes": len(png_bytes(path))}
        )

    await page.goto(BASE + "/credentials/", wait_until="networkidle")
    await page.get_by_role("link", name="Add connection", exact=True).click()
    await page.locator("#id_provider").select_option("codex")
    await expect(page.locator("#id_kind")).to_have_value("login")
    await page.locator("#id_name").fill("ChatGPT subscription")
    await screenshot("subscription")
    if disposable:
        account_name = f"ChatGPT subscription {name} {uuid4().hex[:8]}"
        await page.locator("#id_name").fill(account_name)
        await page.get_by_role("button", name="Save connection", exact=True).click()
        await page.get_by_role("link", name=f"Manage {account_name}").click()
        await expect(
            page.get_by_role("link", name="Open Codex usage")
        ).to_have_attribute("href", "https://chatgpt.com/codex/settings/usage")
        await page.get_by_role("button", name="Test connection", exact=True).click()
        await expect(
            page.get_by_role("heading", name="Codex sign-in", exact=True)
        ).to_be_visible()
        await expect(page.get_by_role("status")).to_have_text(
            "The runner has no usable login for this connection."
        )
        await page.get_by_role("link", name="Back to connection", exact=True).click()
        await expect(
            page.get_by_role("heading", name=account_name, exact=True)
        ).to_be_visible()
        await expect(
            page.get_by_role("button", name="Connect", exact=True)
        ).to_be_visible()
        await page.goto(BASE + "/credentials/", wait_until="networkidle")
        await page.get_by_role("link", name="Add connection", exact=True).click()

    await page.locator("#id_provider").select_option("opencode")
    await expect(page.locator("#id_kind")).to_have_value("connection")
    await page.locator("#id_name").fill("External Ollama")
    await page.locator("#id_connection_endpoint").fill("http://192.168.1.20:11434")
    await screenshot("external-ollama")

    await page.goto(BASE + "/token-budgets/", wait_until="networkidle")
    await page.get_by_role("link", name="Add token budget", exact=True).click()
    budget_name = "Weekly reserve " + name + " " + uuid4().hex[:8]
    await page.locator("#id_name").fill(budget_name)
    await page.get_by_label("Window", exact=True).select_option("weekly")
    kind = page.get_by_label("Kind", exact=True)
    await kind.select_option("drain")
    await page.get_by_label("Minutes before reset").fill("60")
    await kind.select_option("reserve")
    await expect(page.get_by_label("Minutes before reset")).to_be_disabled()
    await page.get_by_label("Minimum remaining (%)").fill("40")
    await screenshot("token-budget-edit")
    if not disposable:
        return captures

    await page.get_by_role("button", name="Save token budget", exact=True).click()
    await page.get_by_role("status").filter(has_text="Token budget saved.").wait_for()
    await page.goto(BASE + "/token-budgets/add/", wait_until="networkidle")
    drain_name = "Final weekly stage " + name + " " + uuid4().hex[:8]
    await page.locator("#id_name").fill(drain_name)
    await page.get_by_label("Kind", exact=True).select_option("drain")
    await page.get_by_label("Hours before reset").fill("12")
    await page.get_by_label("Minutes before reset").fill("30")
    await page.get_by_label("Minimum remaining (%)").fill("5")
    await page.get_by_role("button", name="Save token budget", exact=True).click()
    await page.get_by_role("status").filter(has_text="Token budget saved.").wait_for()

    await page.goto(BASE + "/coding-runners/1/#token-budgets", wait_until="networkidle")
    reserve = page.get_by_label("Weekly reserve", exact=True)
    await reserve.select_option(label=budget_name + " · 40%")
    for previous in await page.get_by_label("Final weekly stage", exact=False).all():
        await previous.uncheck()
    await page.get_by_label(drain_name, exact=False).check()
    preview = page.get_by_role("list", name="Weekly targets in time order")
    await expect(preview).to_contain_text("From 12h 30m before reset · 5% target")
    await page.get_by_role(
        "button", name="Save code runner settings", exact=True
    ).click()
    await page.get_by_role("status").filter(
        has_text="Code runner settings saved."
    ).wait_for()
    await expect(preview).to_contain_text("From 12h 30m before reset · 5% target")
    await screenshot("runner-budgets")
    await check_task_models(page)

    await page.goto(BASE + "/token-budgets/", wait_until="networkidle")
    row = page.get_by_role("row").filter(has_text=drain_name)
    await expect(row.get_by_role("link", name=drain_name, exact=True)).to_be_visible()
    await expect(row).to_contain_text("12h 30m before reset · 5% target")
    await screenshot("token-budgets")
    await check_schedule_ranges(page, name)
    captures.extend(await capture_diagnostics(page, name, folder))
    captures.extend(await capture_shared_github_connection(page, name, folder))
    captures.extend(await capture_automatic_checks(page, name, folder))
    captures.extend(await capture_build_outputs(page, name, folder))
    captures.extend(await capture_documentation_approval(page, name, folder))
    captures.extend(await capture_issue_assessment(page, name, folder))
    captures.extend(await capture_queue_readiness(page, name, folder))
    captures.extend(await capture_visual_review(page, name, folder))
    captures.extend(await capture_retained_history(page, name, folder))
    return captures


async def capture_shared_github_connection(page, name, folder):
    connection = "Shared GitHub connection"
    captures = []

    async def screenshot(label, element):
        path = folder / f"github-connection-{label}-{name}.png"
        await element.screenshot(path=str(path))
        captures.append(
            {"path": str(path.relative_to(ROOT)), "bytes": len(png_bytes(path))}
        )

    await page.goto(BASE + "/credentials/", wait_until="networkidle")
    await page.get_by_role("link", name=f"Manage {connection}").click()
    usage = page.get_by_role("region", name="Used by", exact=True)
    discovery = usage.get_by_role("link", name="Settings · GitHub discovery")
    runner = usage.get_by_role(
        "link", name="Shared GitHub profile · source read and publication"
    )
    await expect(discovery).to_be_visible()
    await expect(runner).to_be_visible()
    await screenshot("use", page.locator(".connection-layout"))
    await discovery.click()
    discovery_choice = page.get_by_label("GitHub API credential", exact=True)
    await expect(discovery_choice.locator("option:checked")).to_have_text(connection)
    await page.go_back(wait_until="networkidle")
    await runner.click()
    github_access = page.get_by_role("group", name="Instructions and GitHub access")
    for label in ("GitHub read credential", "Repository credential"):
        selected = github_access.get_by_label(label, exact=True)
        await expect(selected.locator("option:checked")).to_have_text(connection)
    await screenshot("runner", github_access)

    await page.goto(
        BASE + "/projects/?search=Connection+reuse", wait_until="networkidle"
    )
    project = f"Connection reuse {name}"
    other = (
        "Connection reuse mobile" if name == "desktop" else "Connection reuse desktop"
    )
    row = page.get_by_role("row").filter(has_text=project)
    other_row = page.get_by_role("row").filter(has_text=other)
    await row.get_by_role("link", name=project, exact=True).click()
    mode = page.get_by_label("Project mode", exact=True)
    write = page.get_by_label("Post reviews on GitHub", exact=True)
    await expect(mode).to_have_value("private")
    await expect(write).not_to_be_checked()
    await mode.select_option("contribute")
    await write.check()
    await page.get_by_role("button", name="Save changes", exact=True).click()
    review = page.get_by_role("region", name="Review project access", exact=True)
    await expect(review.locator("dd").filter(has_text=connection)).to_have_count(3)
    await expect(review).to_contain_text("Also selected for discovery or source reads")
    await expect(review.get_by_role("listitem")).to_have_text(
        ["Post reviews on GitHub"]
    )
    await expect(review).not_to_contain_text("shared-github-browser-fixture-secret")
    await screenshot("review", review)
    await review.get_by_role("button", name="Confirm project access").click()
    await expect(row).to_contain_text("Contribute")
    await expect(row).to_contain_text("GitHub reviews paused")
    await expect(other_row).to_contain_text("Private PR reviews")

    await row.get_by_role("link", name=project, exact=True).click()
    await expect(write).to_be_checked()
    await mode.select_option("private")
    await page.get_by_role("button", name="Save changes", exact=True).click()
    await expect(row).to_contain_text("Private PR reviews")
    return captures


async def capture_queue_readiness(page, name, folder):
    project_name, slug = (
        ("Harbor Web", "harbor-web")
        if name == "mobile"
        else ("Harbor API", "harbor-api")
    )
    await page.goto(BASE + "/queue/", wait_until="networkidle")
    table = page.get_by_role("table")
    filters = page.get_by_role("search", name="Search work items")
    projects = filters.get_by_label("Filter by project")
    readiness = filters.get_by_label("Filter by readiness")
    search = filters.get_by_label("Search title and instructions")
    filter_button = filters.get_by_role("button", name="Filter", exact=True)
    await projects.select_option(label=project_name)
    await filter_button.click()

    def row(title):
        return table.get_by_role("row").filter(has=page.get_by_text(title, exact=True))

    def summary(title):
        return row(title).locator(".readiness-details > summary")

    def badge(title):
        return row(title).locator(".queue-readiness .status-pill")

    await expect(
        table.get_by_role("columnheader", name="Readiness", exact=True)
    ).to_have_count(1)
    await expect(readiness.locator("option")).to_have_count(9)
    for title, state in (
        ("Publish registry metadata", "Ready"),
        ("Load registry snapshots", "Waiting for dependency"),
        ("Resolve cache precedence", "Needs input"),
        ("Track legacy fallback", "Skipped"),
        ("Refresh retry timeout", "Stale"),
        ("Remove experimental logging", "Ignored"),
        ("Validate header parsing", "Awaiting triage"),
        ("Check the runbook", "Waiting"),
    ):
        await expect(badge(title)).to_have_text(state)
    await expect(
        row("Set up the registry").locator(".readiness-unavailable")
    ).to_have_count(1)
    await expect(row("Check the runbook").locator(".readiness-actions")).to_have_count(
        0
    )
    await expect(
        row("Publish registry metadata").get_by_text("Queued", exact=True)
    ).to_be_visible()
    for title, state, reason in (
        (
            "Run the registry snapshot checks",
            "Waiting for environment",
            "The original Automatic run uses a retired setup recipe. "
            "Reconcile its existing operations with the matching worker image.",
        ),
        (
            "Acquire the approved registry SDK",
            "Waiting for environment",
            "Download approval is required for SDK [redacted].",
        ),
        (
            "Verify cache behavior offline",
            "Needs input",
            "Choose the command that verifies cache precedence offline.",
        ),
    ):
        blocked = row(title)
        status = blocked.get_by_role("link", name=state, exact=True)
        await expect(status).to_have_attribute(
            "href", re.compile(r"/runner/runs/.+#automatic-checks$")
        )
        await expect(
            blocked.locator(".queue-readiness").get_by_text(reason, exact=True)
        ).to_be_visible()

    setup = page.get_by_role("region", name="Project setup", exact=True)
    await expect(setup.get_by_role("link")).to_have_count(1)
    await expect(
        setup.get_by_role("link", name=project_name, exact=True)
    ).to_have_attribute("href", "/projects/")
    await expect(
        setup.get_by_text(
            "Confirm the runner, account and source access in Projects.", exact=False
        )
    ).to_have_count(1)

    waiting = row("Load registry snapshots")
    await summary("Load registry snapshots").focus()
    await page.keyboard.press("Enter")
    await expect(summary("Load registry snapshots").locator("..")).to_have_attribute(
        "open", ""
    )
    await page.keyboard.press("Tab")
    blocker = waiting.get_by_role(
        "link", name="Issue #1 · blocking prerequisite", exact=True
    )
    await expect(blocker).to_be_focused()
    repository = f"https://github.com/example/queue-readiness-{slug}"
    await expect(blocker).to_have_attribute("href", repository + "/issues/1")
    await expect(
        waiting.get_by_role("link", name="Issue #2 · blocking prerequisite", exact=True)
    ).to_have_attribute("href", repository + "/issues/2")
    await expect(
        waiting.get_by_text(
            "Prerequisites #2. Keep <registry> as literal text.", exact=True
        )
    ).to_be_visible()
    await expect(waiting.locator("registry")).to_have_count(0)
    await expect(
        waiting.get_by_text("Assessment text withheld.", exact=True)
    ).to_be_visible()
    await expect(
        waiting.get_by_text(
            "A human must merge the prerequisite pull request.", exact=False
        )
    ).to_be_visible()
    assert "queue_browser_fixture_placeholder" not in await page.content()
    assert "fixture-registry-sdk-authority" not in await page.content()

    await summary("Resolve cache precedence").press("Space")
    clarification = row("Resolve cache precedence")
    await expect(clarification.locator(".readiness-reason")).to_contain_text("…")
    details = clarification.locator(".readiness-detail-body")
    await expect(details.get_by_text("Question", exact=True)).to_be_visible()
    question = details.locator("p").filter(
        has_text="Should the client prefer the fresh response"
    )
    await expect(question).to_have_count(1)
    await expect(question).to_have_text(
        "Should the client prefer the fresh response when the cached response declares "
        "CacheControlWithoutExplicitRevalidationForRegistryMetadata?"
    )
    await summary("Refresh retry timeout").press("Enter")
    stale = row("Refresh retry timeout")
    await expect(stale.get_by_text("Previous assessment", exact=True)).to_be_visible()
    await expect(stale.locator(".readiness-blockers")).to_have_count(0)
    previous_prerequisite = stale.get_by_role(
        "link", name="Issue #2 · previous assessment evidence", exact=True
    )
    await expect(previous_prerequisite).to_have_attribute(
        "href", repository + "/issues/2"
    )
    await page.keyboard.press("Tab")
    await expect(previous_prerequisite).to_be_focused()
    await expect(
        stale.get_by_text("The original acceptance criteria were ready.", exact=True)
    ).to_be_visible()
    await expect(
        stale.get_by_text("Assessment became stale", exact=False)
    ).to_be_visible()

    async def screenshot(prefix):
        await page.evaluate("window.scrollTo(0, 0)")
        assert await page.evaluate(
            "document.documentElement.scrollWidth <= window.innerWidth"
        )
        path = folder / f"{prefix}-{name}.png"
        await page.screenshot(path=str(path), full_page=True)
        return {"path": str(path.relative_to(ROOT)), "bytes": len(png_bytes(path))}

    archived = row("Run the registry snapshot checks")
    await archived.get_by_text("Run the registry snapshot checks", exact=True).press(
        "Enter"
    )
    await expect(
        archived.get_by_role("button", name="Retry after changes")
    ).to_have_count(0)
    current = row("Verify cache behavior offline")
    await current.get_by_text("Verify cache behavior offline", exact=True).press(
        "Enter"
    )
    await expect(
        current.get_by_role("button", name="Retry after changes")
    ).to_be_visible()
    captures = [await screenshot("queue-readiness")]
    queue_url = page.url
    for title, status, filename in (
        (
            "Acquire the approved registry SDK",
            "Waiting for environment",
            "automatic-environment-hold",
        ),
        ("Verify cache behavior offline", "Needs input", "automatic-checks-input"),
        (
            "Decide when to serve cached registry data",
            "Needs product input",
            "automatic-product-question",
        ),
    ):
        blocked = row(title)
        link = blocked.get_by_role("link", name=status, exact=True)
        if status == "Needs product input":
            await expect(link.locator("..")).to_contain_text(
                "The issue leaves the cache fallback policy open."
            )
        path = folder / f"queue-{filename}-{name}.png"
        await blocked.screenshot(path=str(path))
        captures.append(
            {"path": str(path.relative_to(ROOT)), "bytes": len(png_bytes(path))}
        )

        await link.focus()
        await expect(link).to_be_focused()
        await page.keyboard.press("Enter")
        evidence = page.get_by_role("region", name="Automatic checks", exact=True)
        await expect(evidence.get_by_text(status, exact=True)).to_be_visible()
        await expect(evidence.get_by_text("Next action", exact=True)).to_be_visible()
        if status == "Waiting for environment":
            await expect(
                evidence.get_by_text(
                    "Download approval is required for SDK [redacted].", exact=True
                )
            ).to_be_visible()
            await expect(
                evidence.get_by_text(
                    "Review the environment requirement above.", exact=False
                )
            ).to_be_visible()
            assert "fixture-registry-sdk-authority" not in await page.content()
        elif status == "Needs product input":
            await expect(
                evidence.get_by_role("heading", name="Intake questions", exact=True)
            ).to_be_visible()
            await expect(
                evidence.get_by_text(
                    "Should the registry return cached data when an upstream request times out?",
                    exact=True,
                )
            ).to_be_visible()
            await expect(
                evidence.get_by_text(
                    "Answer the product question in the issue before retrying.",
                    exact=True,
                )
            ).to_be_visible()
        else:
            await expect(
                evidence.get_by_text(
                    "Review the reported requirement before retrying.", exact=True
                )
            ).to_be_visible()
        await expect(
            evidence.get_by_role("button", name="Retry after changes", exact=True)
        ).to_have_count(0 if status == "Needs product input" else 1)
        path = folder / f"history-{filename}-{name}.png"
        await evidence.screenshot(path=str(path))
        captures.append(
            {"path": str(path.relative_to(ROOT)), "bytes": len(png_bytes(path))}
        )
        await page.goto(queue_url, wait_until="networkidle")

    await current.get_by_text("Verify cache behavior offline", exact=True).press(
        "Enter"
    )
    await current.get_by_role("button", name="Retry after changes").click()
    await expect(
        page.get_by_text("Work queued for a new attempt.", exact=True)
    ).to_be_visible()
    await page.goto(queue_url, wait_until="networkidle")
    await expect(current.get_by_text("Queued", exact=True)).to_be_visible()
    await expect(
        archived.get_by_role("link", name="Waiting for environment", exact=True)
    ).to_be_visible()
    await summary("Resolve cache precedence").press("Enter")
    await clarification.get_by_role("button", name="Reassess", exact=True).press(
        "Enter"
    )
    await expect(badge("Resolve cache precedence")).to_have_text("Awaiting triage")
    await summary("Fix casing in the index").press("Enter")
    await row("Fix casing in the index").get_by_role(
        "button", name="Reset", exact=True
    ).press("Enter")
    await expect(badge("Fix casing in the index")).to_have_text("Awaiting triage")

    await summary("Publish registry metadata").press("Enter")
    await row("Publish registry metadata").get_by_role(
        "button", name="Ignore", exact=True
    ).click()
    await expect(badge("Publish registry metadata")).to_have_text("Ignored")
    await summary("Publish registry metadata").press("Enter")
    await row("Publish registry metadata").get_by_role(
        "button", name="Restore", exact=True
    ).click()
    await expect(badge("Publish registry metadata")).to_have_text("Awaiting triage")
    await summary("Publish registry metadata").press("Enter")
    await expect(
        row("Publish registry metadata").get_by_text(
            "Restored by operator", exact=False
        )
    ).to_be_visible()

    await search.fill("Refresh retry timeout")
    await filters.get_by_label("Filter by status").select_option("queued")
    await filters.get_by_label("Filter by priority").select_option("normal")
    await readiness.select_option("stale")
    await filter_button.click()
    await expect(table.locator("tbody tr")).to_have_count(1)
    bulk = page.locator("#queue-stale-reset")
    disclosure = bulk.locator("summary")
    confirm = bulk.get_by_role("button", name="Reset 3 stale issues", exact=True)
    await expect(disclosure).to_have_text("Reset stale issues (3)")
    await expect(confirm).to_be_hidden()
    await disclosure.press("Enter")
    await expect(bulk.locator("#stale-reset-scope")).to_contain_text(
        project_name + " · 3"
    )
    cancel = bulk.get_by_role("button", name="Cancel", exact=True)
    await cancel.press("Enter")
    await expect(disclosure).to_be_focused()
    await expect(confirm).to_be_hidden()
    await expect(badge("Refresh retry timeout")).to_have_text("Stale")
    await disclosure.press("Space")
    captures.append(await screenshot("queue-reset-scope"))
    await confirm.press("Enter")
    await expect(
        page.get_by_text("Reset 3 stale issues for assessment.", exact=True)
    ).to_be_visible()
    await expect(
        page.get_by_text("No matching work items.", exact=True)
    ).to_be_visible()
    await expect(search).to_have_value("Refresh retry timeout")
    await expect(readiness).to_have_value("stale")
    await expect(filters.get_by_label("Filter by status")).to_have_value("queued")
    await expect(filters.get_by_label("Filter by priority")).to_have_value("normal")
    await expect(projects.locator("option:checked")).to_have_text(project_name)

    await search.fill("")
    await readiness.select_option("awaiting_triage")
    await filter_button.click()
    for title in (
        "Refresh retry timeout",
        "Review duplicate handling",
        "Update cache acceptance criteria",
    ):
        await expect(badge(title)).to_have_text("Awaiting triage")

    await projects.select_option(label="Tide CLI")
    await readiness.select_option("stale")
    await filter_button.click()
    await expect(badge("Update argument parsing")).to_have_text("Stale")
    return captures


async def capture_visual_review(page, name, folder):
    title = "Review the native screen"
    reason = "Required review blocked: The captured window does not render the Watch preferences screen."
    history_url = BASE + "/runner/runs/"
    await page.goto(history_url, wait_until="networkidle")
    row = page.get_by_role("row").filter(has_text=title)
    await expect(row.get_by_text("Failed", exact=True)).to_be_visible()
    await expect(row.get_by_text("Private fix", exact=True)).to_be_visible()
    await expect(row.get_by_text(reason, exact=True)).to_be_visible()
    await expect(row.get_by_role("link", name="View pull request")).to_have_count(0)
    attempt = row.get_by_role("link", name=title, exact=True)
    href = await attempt.get_attribute("href")
    assert href and href.startswith("/runner/runs/")
    await attempt.click()
    await expect(page).to_have_url(BASE + href)
    await expect(page.get_by_role("heading", name=title, exact=True)).to_be_visible()
    await expect(page.get_by_role("status").filter(has_text=reason)).to_be_visible()
    await expect(page.get_by_role("link", name="Delivered pull request")).to_have_count(
        0
    )

    sections = page.get_by_role("navigation", name="Run sections")
    await sections.get_by_role("link", name="Role evidence", exact=True).click()
    await expect(page).to_have_url(BASE + href + "#role-evidence-heading")
    evidence = page.get_by_role("region", name="Factory rounds and evidence")
    await expect(evidence.get_by_text("Current evidence incomplete")).to_be_visible()
    visual = evidence.locator("summary").filter(has_text="Round 1 · Visual evidence ·")
    await visual.click()
    artifact = visual.locator("..")
    await artifact.get_by_text("Saved role payload", exact=True).click()
    payload = json.loads(await artifact.locator("pre").inner_text())
    assert set(payload) == {"native"}
    assert set(payload["native"]) == {"operation_id", "artifact_digest"}
    assert payload["native"]["artifact_digest"] == "a" * 64
    await expect(artifact.locator("a, img")).to_have_count(0)
    assert await page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth"
    )
    path = folder / f"history-visual-evidence-{name}.png"
    await page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
    await page.screenshot(path=str(path), full_page=True)
    await page.get_by_role("link", name="Back to History", exact=True).click()
    await expect(page).to_have_url(history_url)
    return [{"path": str(path.relative_to(ROOT)), "bytes": len(png_bytes(path))}]


async def capture_retained_history(page, name, folder):
    await page.goto(BASE + "/runner/runs/", wait_until="networkidle")
    candidate = page.get_by_role(
        "link", name="Retained private candidate example", exact=True
    )
    expired = page.get_by_role(
        "link", name="Expired private candidate example", exact=True
    )
    candidate_path = urlsplit(await candidate.get_attribute("href")).path
    expired_path = urlsplit(await expired.get_attribute("href")).path
    await candidate.click()
    token = page.get_by_label("Operator API token", exact=True)
    await expect(token).to_be_hidden()
    status = page.locator("[data-private-action-status]")
    await expect(status).to_contain_text("HTTPS or a loopback address.")

    controlled_token = "controlled-retained-browser-token"
    contents = b"controlled complete candidate download\x00\xff"
    digest = sha256(contents).hexdigest()
    downloads = 0
    requests = 0

    async def controlled_route(route):
        # The app supplies History HTML and real rejection of an invalid token.
        # Keep successful writes and binary transport under browser-test control.
        nonlocal downloads, requests
        request = route.request
        path = urlsplit(request.url).path
        auth = (await request.all_headers()).get("authorization")
        controlled = auth == f"Bearer {controlled_token}"
        if controlled and path.endswith("/retained-fix/") and request.method == "GET":
            downloads += 1
            await route.fulfill(
                content_type="application/octet-stream",
                headers={
                    "X-Viberr-Bundle-Digest": "0" * 64 if downloads == 1 else digest
                },
                body=contents,
            )
        elif (
            controlled
            and path.endswith("/retained-fix/request-pr/")
            and request.method == "POST"
        ):
            if request.post_data:
                raise RuntimeError(
                    "The operator token must be sent only in its header."
                )
            requests += 1
            await route.fulfill(json={"request_id": str(uuid4())})
        elif requests and path == candidate_path:
            current = await route.fetch(url=BASE + expired_path, max_redirects=0)
            await route.fulfill(response=current)
        else:
            await forward_loopback_browser(route)

    pattern = BROWSER_LOOPBACK + "/**"
    await page.route(pattern, controlled_route)
    try:
        await page.goto(
            BROWSER_LOOPBACK + candidate_path + "#retained-candidate",
            wait_until="networkidle",
        )
        await expect(token).to_be_visible()
        await expect(
            page.get_by_role("button", name="Request PR", exact=True)
        ).to_be_visible()
        panel = page.get_by_role("region", name="Private fix", exact=True)
        before = folder / f"retained-private-fix-{name}.png"
        await token.focus()
        await panel.screenshot(path=before)

        await token.fill("invalid-retained-browser-token")
        async with page.expect_event(
            "requestfinished",
            predicate=lambda request: request.method == "GET"
            and urlsplit(request.url).path.endswith("/retained-fix/"),
        ):
            await token.press("Enter")
        await expect(status).to_have_text("The operator API token was rejected.")
        await expect(token).to_have_value("")

        await token.fill(controlled_token)
        await token.press("Enter")
        await expect(status).to_have_text("The download failed digest verification.")
        await expect(token).to_have_value("")

        await token.fill(controlled_token)
        async with page.expect_download() as pending_download:
            await token.press("Enter")
        downloaded = await pending_download.value
        if (
            not downloaded.suggested_filename.endswith(".bundle")
            or (await downloaded.path()).read_bytes() != contents
        ):
            raise RuntimeError("The complete verified response was not downloaded.")
        await expect(status).to_have_text("Download started.")
        await expect(token).to_have_value("")

        await token.fill(controlled_token)
        await token.press("Tab")
        await page.keyboard.press("Tab")
        publish = page.get_by_role("button", name="Request PR", exact=True)
        await expect(publish).to_be_focused()
        await page.keyboard.press("Enter")
        expiry = panel.get_by_text(
            "The retained bundle expired under artifact retention."
        )
        await expect(expiry).to_have_count(1)
        await expect(expiry).to_be_visible()
        await expect(panel.get_by_text("PR requested.", exact=False)).to_be_visible()
        await expect(token).to_have_count(0)
        if requests != 1:
            raise RuntimeError(
                "The explicit keyboard action did not submit one request."
            )
        after = folder / f"retained-private-expired-{name}.png"
        await panel.screenshot(path=after)
        return [
            {"path": str(path.relative_to(ROOT)), "bytes": len(png_bytes(path))}
            for path in (before, after)
        ]
    finally:
        await page.unroute(pattern, controlled_route)


async def capture_issue_assessment(page, name, folder):
    await page.goto(
        BASE + "/projects/?search=Assessment+example", wait_until="networkidle"
    )
    for label, outcome, wait in (
        ("failed", "failed", "A queued issue needs selection review. See Queue."),
        (
            "waiting",
            "completed",
            "A queued issue is waiting on dependencies. See Queue.",
        ),
        ("stale", "completed", "A queued issue changed since assessment. See Queue."),
    ):
        project = page.get_by_role("row").filter(has_text=f"Assessment example {label}")
        await expect(
            project.get_by_role(
                "link", name=f"Issue #2 assessment {outcome}", exact=True
            )
        ).to_be_visible()
        await expect(project.get_by_text(wait, exact=True)).to_be_visible()
    content = await page.content()
    assert "Private issue assessment sample" not in content
    assert "Prerequisites #1" not in content
    assert await page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth"
    )
    path = folder / f"projects-issue-assessment-{name}.png"
    await page.screenshot(path=str(path), full_page=True)

    failed = page.get_by_role("link", name="Issue #2 assessment failed", exact=True)
    href = await failed.get_attribute("href")
    assert href and href.startswith("/runner/runs/")
    await failed.click()
    await expect(page).to_have_url(BASE + href)
    await expect(
        page.get_by_role("heading", name="Private issue assessment sample", exact=True)
    ).to_be_visible()
    await expect(
        page.get_by_role("heading", name="Issue assessment", exact=True)
    ).to_be_visible()
    await expect(page.get_by_text("Assessment failed", exact=True)).to_be_visible()
    await expect(
        page.get_by_text("Assessment fixture profile", exact=True)
    ).to_be_visible()
    routes = page.locator("details.stage-routes").get_by_role("listitem")
    await expect(routes).to_have_text(
        ["Issue assessment · Assessment fixture connection · Codex / gpt-6.2-sol"]
    )
    await expect(
        page.get_by_text(
            "Read-only assessments leave issues in the queue for a separate readiness decision.",
            exact=True,
        )
    ).to_be_visible()
    await expect(
        page.get_by_role("heading", name="Run evidence", exact=True)
    ).to_be_visible()
    await expect(
        page.get_by_role("button", name="Retry task", exact=True)
    ).to_have_count(0)
    await expect(page.locator('form[action*="/retry/"]')).to_have_count(0)
    content = await page.content()
    for hidden in (
        "Verify the scoped change.",
        "Assess whether the supplied GitHub issue can be worked on.",
        "triage_input",
        "Execution and delivery",
        "Validation not started",
        "Repairs 0 / 2",
        "Factory rounds and evidence",
        "Frozen task and validation",
        "No plan saved",
        'href="#role-evidence-heading"',
        'href="#frozen-task"',
    ):
        assert hidden not in content
    assert await page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth"
    )
    detail = folder / f"history-issue-assessment-{name}.png"
    await page.screenshot(path=str(detail), full_page=True)

    await page.goto(BASE + "/runner/runs/", wait_until="networkidle")
    run_path = href.split("?", 1)[0]
    history_row = page.get_by_role("row").filter(
        has=page.locator(f'a[href^="{run_path}"]')
    )
    await expect(
        history_row.get_by_text("Issue assessment", exact=True).first
    ).to_be_visible()
    await expect(
        history_row.get_by_role("link", name="Automatic checks")
    ).to_have_count(0)
    await expect(history_row).not_to_contain_text("Repairs:")
    assert await page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth"
    )
    history = folder / f"history-issue-assessment-list-{name}.png"
    await page.screenshot(path=str(history), full_page=True)
    return [
        {"path": str(capture.relative_to(ROOT)), "bytes": len(png_bytes(capture))}
        for capture in (path, detail, history)
    ]


async def capture_automatic_checks(page, name, folder):
    captures = []

    async def screenshot(filename, element):
        assert await page.evaluate(
            "document.documentElement.scrollWidth <= window.innerWidth"
        )
        path = folder / f"{filename}-{name}.png"
        await element.screenshot(path=str(path))
        captures.append(
            {"path": str(path.relative_to(ROOT)), "bytes": len(png_bytes(path))}
        )

    await page.goto(BASE + "/projects/", wait_until="networkidle")
    await expect(
        page.get_by_role("heading", name="Projects", exact=True)
    ).to_be_visible()
    await page.get_by_role("link", name="Add project", exact=True).click()
    add_project = page.get_by_role("region", name="Add a project", exact=True)
    await add_project.locator("summary").filter(has_text="Advanced settings").click()
    await expect(
        add_project.get_by_role("combobox", name="Checks optional", exact=True)
    ).to_have_value("unsupported")
    await expect(add_project.get_by_label("Build outputs")).to_have_value("")
    await add_project.get_by_role("button", name="Close add project").click()
    await page.get_by_role("link", name="Automatic checks example", exact=True).click()
    advanced = page.locator("summary").filter(has_text="Advanced settings")
    await advanced.click()
    checks = page.get_by_role("combobox", name="Checks optional", exact=True)
    await expect(checks).to_have_value("automatic-v1")
    await expect(checks.locator("option")).to_have_text(
        ["Automatic", "Viberr", "Python 3.12 unittest", "No supported checks"]
    )
    await screenshot("project-automatic-checks", advanced.locator(".."))

    await page.goto(BASE + "/projects/", wait_until="networkidle")
    saved = page.get_by_role(
        "link", name=f"Saved unavailable checks {name}", exact=True
    )
    await saved.click()
    await advanced.click()
    await expect(checks).to_have_value("__keep_saved_checks__")
    await expect(checks.locator("option:checked")).to_have_text(
        "Keep saved checks (unavailable)"
    )
    assert "archived-browser-fixture-recipe" not in await checks.inner_html()
    await screenshot("project-unavailable-saved-checks", advanced.locator(".."))
    await page.get_by_role("button", name="Save changes", exact=True).click()
    await saved.click()
    await advanced.click()
    await expect(checks).to_have_value("__keep_saved_checks__")
    await checks.select_option(label="Python 3.12 unittest")
    await page.get_by_role("button", name="Save changes", exact=True).click()
    await saved.click()
    await advanced.click()
    await expect(checks.locator("option:checked")).to_have_text("Python 3.12 unittest")
    await expect(checks.locator('option[value="__keep_saved_checks__"]')).to_have_count(
        0
    )

    await page.goto(BASE + "/runner/runs/", wait_until="networkidle")
    attempt = page.get_by_role("row").filter(has_text="Verify API and watch tests")
    await attempt.get_by_role("link", name="Automatic checks", exact=True).click()
    evidence = page.get_by_role("region", name="Automatic checks", exact=True)
    await expect(
        evidence.get_by_role("heading", name="Builder checks", exact=True)
    ).to_be_visible()
    await expect(
        evidence.get_by_text("'${TOOLS}/bin/go' test ./...", exact=True)
    ).to_be_visible()
    await expect(
        evidence.get_by_text("'${TOOLS}/bin/node' --test", exact=True)
    ).to_be_visible()
    await expect(evidence.get_by_text("Passed · exit 0", exact=True)).to_be_visible()
    await expect(evidence.get_by_text("Failed · exit 1", exact=True)).to_be_visible()
    await expect(evidence.get_by_text("Tests 6", exact=False)).to_be_visible()
    await expect(
        evidence.get_by_text("The watch interval assertion failed.", exact=True)
    ).to_be_visible()
    await screenshot("history-automatic-checks", evidence)

    await page.goto(BASE + "/runner/runs/", wait_until="networkidle")
    attempt = page.get_by_role("row").filter(
        has_text="Restore the watch verification script"
    )
    await attempt.get_by_role("link", name="Automatic checks", exact=True).click()
    await expect(
        evidence.get_by_role("heading", name="Verification pre-check", exact=True)
    ).to_be_visible()
    await expect(evidence.get_by_text("Failed", exact=True)).to_be_visible()
    await expect(
        evidence.get_by_text("watch/[redacted]/check.sh", exact=True)
    ).to_be_visible()
    await expect(
        evidence.get_by_role(
            "heading", name="Planned verification commands", exact=True
        )
    ).to_be_visible()
    await expect(
        evidence.get_by_text("No command results were recorded.", exact=True)
    ).to_be_visible()
    assert "fixture-redaction-segment" not in await page.content()
    await screenshot("history-automatic-pre-check", evidence)

    for title, filename in (
        ("Verify the registry snapshot", "history-project-setup"),
        ("Verify the archived registry snapshot", "history-project-setup-archived"),
        ("Catch a registry assertion failure", "history-project-check-failure"),
    ):
        await page.goto(BASE + "/runner/runs/", wait_until="networkidle")
        attempt = page.get_by_role("row").filter(
            has=page.get_by_text(title, exact=True)
        )
        link = attempt.get_by_role("link", name="Automatic checks", exact=True)
        await link.focus()
        await expect(link).to_be_focused()
        await page.keyboard.press("Enter")
        independent = evidence.get_by_role(
            "heading", name="Independent verification", exact=True
        ).locator("..")
        await expect(independent.get_by_text("Tests 6", exact=False)).to_be_visible()
        if title == "Catch a registry assertion failure":
            await expect(independent.get_by_text("Failed", exact=True)).to_be_visible()
            await expect(independent.get_by_text("Exit 1", exact=True)).to_be_visible()
            await expect(
                independent.get_by_text(
                    "A required project check command failed.", exact=True
                )
            ).to_be_visible()
            await expect(independent.get_by_text("Passed", exact=True)).to_have_count(0)
            await expect(
                independent.get_by_text("Reused downloads", exact=True)
            ).to_have_count(0)
            await expect(
                evidence.get_by_role("heading", name="Next action", exact=True)
            ).to_be_visible()
            content = await page.content()
            raw = b"secret registry value from the failed test"
            assert (
                raw.decode() not in content and sha256(raw).hexdigest() not in content
            )
        else:
            await expect(independent.get_by_text("Passed", exact=True)).to_be_visible()
        if title == "Verify the registry snapshot":
            builder = evidence.get_by_role(
                "heading", name="Builder checks", exact=True
            ).locator("..")
            for section, reused in ((builder, 0), (independent, 2)):
                await expect(
                    section.get_by_text("Observed setup", exact=True)
                ).to_be_visible()
                for metric, value in (
                    ("Offline setup runs", 1),
                    ("Setup commands launched", 2),
                    ("Acquisition batches", 1),
                    ("Verified inputs", 2),
                    ("Reused downloads", reused),
                    ("Fresh downloads", 2 - reused),
                ):
                    count = (
                        section.get_by_text(metric, exact=True)
                        .locator("..")
                        .locator("dd")
                    )
                    await expect(count).to_have_text(str(value))
                await expect(section.get_by_text("Passed", exact=True)).to_be_visible()
                await expect(
                    section.get_by_text("Behavioral cases 2", exact=False)
                ).to_be_visible()
        else:
            await expect(
                independent.get_by_text("Download reuse was not recorded.", exact=True)
            ).to_be_visible()
            await expect(
                independent.get_by_text("Reused downloads", exact=True)
            ).to_have_count(0)
        await screenshot(filename, evidence)
    return captures


async def capture_build_outputs(page, name, folder):
    await page.goto(BASE + "/runner/runs/", wait_until="networkidle")
    await page.get_by_role("link", name="Build the example package", exact=True).click()
    verification = page.get_by_role("region", name="Automatic checks", exact=True)
    await expect(
        verification.get_by_role("heading", name="Independent verification", exact=True)
    ).to_be_visible()
    await expect(verification.get_by_text("Passed", exact=True)).to_be_visible()
    section = page.get_by_role("region", name="Build outputs", exact=True)
    await expect(section.get_by_role("heading", name="site.zip")).to_be_visible()
    await expect(section.get_by_text("Passed", exact=True)).to_be_visible()
    await expect(section.get_by_text("4" * 40, exact=True)).to_be_visible()
    await expect(section.get_by_role("status")).to_contain_text(
        "Build downloads require JavaScript and HTTPS or a loopback address."
    )
    token = section.get_by_label("Operator API token")
    await expect(token).to_be_hidden()

    archive_bytes = BytesIO()
    with ZipFile(archive_bytes, "w") as archive:
        archive.writestr(ZipInfo("app.txt"), "Fixture package\n")
    package = archive_bytes.getvalue()
    digest = sha256(package).hexdigest()
    await expect(section.get_by_text(digest, exact=True)).to_be_visible()
    await expect(
        section.get_by_text(f"{len(package)} bytes", exact=True)
    ).to_be_visible()

    button = section.get_by_role(
        "button", name="Download site.zip", include_hidden=True
    )
    endpoint = await button.get_attribute("data-private-download")
    assert endpoint and endpoint.startswith("/api/v1/operator/runs/")
    blocked_token = "bad-browser-build-fixture"
    tampered_token = "tampered-browser-build-fixture"
    allowed_token = "accepted-browser-build-fixture"

    async def routes(route):
        if route.request.url == BROWSER_LOOPBACK + endpoint:
            bearer = await route.request.header_value("authorization")
            if bearer in {f"Bearer {tampered_token}", f"Bearer {allowed_token}"}:
                body = (
                    package
                    if bearer == f"Bearer {allowed_token}"
                    else b"0" * len(package)
                )
                await route.fulfill(
                    status=200,
                    content_type="application/octet-stream",
                    headers={"X-Viberr-Sha256": digest},
                    body=body,
                )
                return
        await forward_loopback_browser(route)

    loopback_routes = BROWSER_LOOPBACK + "/**"
    await page.route(loopback_routes, routes)
    try:
        await page.goto(
            BROWSER_LOOPBACK + page.url.removeprefix(BASE), wait_until="networkidle"
        )
        await expect(token).to_be_visible()
        await expect(token).to_have_value("")
        assert await page.evaluate(
            "document.documentElement.scrollWidth <= window.innerWidth"
        )
        if name == "mobile":
            assert await button.evaluate("""button => {
                    const label = button.querySelector("span");
                    const original = label.textContent;
                    label.textContent = "Download scratch/" + "a".repeat(255) + "/site.zip";
                    const fits = label.scrollWidth <= label.clientWidth
                        && button.scrollWidth <= button.clientWidth
                        && document.documentElement.scrollWidth <= window.innerWidth;
                    label.textContent = original;
                    return fits;
                }""")
        screenshot = folder / f"history-build-outputs-{name}.png"
        await section.screenshot(path=str(screenshot))

        await token.fill(blocked_token)
        await button.click()
        await expect(section.get_by_role("status")).to_have_text(
            "The operator API token was rejected."
        )
        await expect(token).to_have_value("")

        await token.fill(tampered_token)
        await button.click()
        await expect(section.get_by_role("status")).to_have_text(
            "The download failed digest verification."
        )
        await expect(token).to_have_value("")

        await token.fill(allowed_token)
        async with page.expect_download() as downloaded:
            await button.click()
        download = await downloaded.value
        assert download.suggested_filename == "site.zip"
        assert (await download.path()).read_bytes() == package
        await expect(token).to_have_value("")
        await expect(section.get_by_role("status")).to_have_text("Download started.")
        content = await page.content()
        assert all(
            value not in page.url and value not in content
            for value in (blocked_token, tampered_token, allowed_token)
        )
    finally:
        await page.unroute(loopback_routes, routes)
    return [
        {"path": str(screenshot.relative_to(ROOT)), "bytes": len(png_bytes(screenshot))}
    ]


async def capture_documentation_approval(page, name, folder):
    captures = []

    async def screenshot(label, advanced):
        assert await page.evaluate(
            "document.documentElement.scrollWidth <= window.innerWidth"
        )
        await page.evaluate("window.scrollTo(0, 0)")
        region = advanced.locator("..")
        clip = await region.bounding_box()
        assert clip is not None
        path = folder / f"project-documentation-{label}-{name}.png"
        await page.screenshot(path=str(path), full_page=True, clip=clip)
        captures.append(
            {"path": str(path.relative_to(ROOT)), "bytes": len(png_bytes(path))}
        )

    await page.goto(BASE + "/projects/", wait_until="networkidle")
    await page.get_by_role("link", name="Add project", exact=True).click()
    add_project = page.get_by_role("region", name="Add a project", exact=True)
    suffix = uuid4().hex[:8]
    project_name = f"Documentation example {suffix}"
    await add_project.locator("#id_name").fill(project_name)
    await add_project.get_by_label("Upstream GitHub repository URL").fill(
        f"https://github.com/example/documentation-{suffix}"
    )
    label = "Approved documentation URLs"
    scope_label = "Approved documentation origins and paths"
    field = add_project.get_by_label(label)
    scope = add_project.get_by_label(scope_label)
    await expect(field).to_be_hidden()
    await expect(scope).to_be_hidden()
    await add_project.get_by_text("Advanced settings", exact=True).click()
    await expect(field).to_have_value("")
    await expect(scope).to_have_value("")
    urls = "https://developer.android.com/reference/android/os/Parcel\nhttps://docs.python.org/3/library/pathlib.html"
    scopes = "https://docs.zepp.com/docs/reference/\nhttps://example.org/"
    await field.fill(urls)
    await scope.fill(scopes)
    await add_project.get_by_role("button", name="Create project", exact=True).click()
    await expect(
        page.get_by_role("status").filter(has_text="Project created.")
    ).to_be_visible()

    async def open_editor():
        await page.get_by_role("link", name=project_name, exact=True).click()
        await page.get_by_text("Advanced settings", exact=True).click()

    await open_editor()
    advanced = page.locator("summary").filter(has_text="Advanced settings")
    field = page.get_by_label(label)
    scope = page.get_by_label(scope_label)
    await expect(field).to_have_value(urls)
    await expect(scope).to_have_value(scopes)
    await screenshot("approved", advanced)

    await field.fill(
        "https://hidden-fixture-password@docs.python.org/3/library/pathlib.html"
    )
    await scope.fill("https://docs.zepp.com/docs/?secret=hidden-fixture-password")
    await page.get_by_role("button", name="Save changes", exact=True).click()
    await expect(
        page.get_by_role("alert").filter(has_text="Please check your project details.")
    ).to_be_visible()
    await expect(field).to_be_visible()
    await expect(field).to_have_value("Invalid documentation URLs")
    await expect(scope).to_have_value("Invalid documentation scopes")
    assert "hidden-fixture-password" not in await page.content()
    await screenshot("invalid", advanced)

    await field.fill("")
    await scope.fill("")
    await page.get_by_role("button", name="Save changes", exact=True).click()
    await expect(
        page.get_by_role("status").filter(has_text="Project updated.")
    ).to_be_visible()
    await open_editor()
    await expect(field).to_have_value("")
    await expect(scope).to_have_value("")
    return captures


async def capture_diagnostics(page, name, folder):
    captures = []

    async def capture_subscription_details(region_name, filename):
        region = page.get_by_role("region", name=region_name, exact=True)
        for message in (
            "Weekly-only coverage confirmed.",
            "A 5-hour reading or Codex confirmation of weekly-only coverage is required.",
            "Weekly-only coverage requires a 0% 5-hour reserve and no 5-hour drains.",
            "Weekly drain active · 10% remaining · 10% target · Waiting at or below target",
            "Five-hour drain active · 20% remaining · 5% target",
        ):
            await expect(region.get_by_text(message, exact=True)).to_be_visible()
        assert await region.evaluate(
            "element => element.scrollWidth <= element.clientWidth"
        )
        await page.evaluate("window.scrollTo(0, 0)")
        clip = await region.bounding_box()
        assert clip is not None
        path = folder / f"{filename}-{name}.png"
        await page.screenshot(path=str(path), full_page=True, clip=clip)
        captures.append(
            {"path": str(path.relative_to(ROOT)), "bytes": len(png_bytes(path))}
        )

    for route, heading in [("/system/", "Health"), ("/activity/", "Activity")]:
        await page.goto(BASE + route, wait_until="networkidle")
        await expect(
            page.get_by_role("heading", name=heading, exact=True)
        ).to_be_visible()
        await expect(
            page.get_by_role("region", name="Worker and connection health")
        ).to_be_visible()
        await expect(
            page.get_by_role("region", name="Scheduler progress")
        ).to_be_visible()
        if heading == "Health":
            eligibility = await page.get_by_role(
                "region", name="Current runner eligibility"
            ).bounding_box()
            scheduler = await page.get_by_role(
                "region", name="Scheduler progress"
            ).bounding_box()
            worker = await page.get_by_role(
                "region", name="Worker and connection health"
            ).bounding_box()
            assert (
                eligibility is not None and scheduler is not None and worker is not None
            )
            assert eligibility["x"] == scheduler["x"]
            assert eligibility["y"] < scheduler["y"]
            if name == "mobile":
                assert worker["x"] == scheduler["x"] and worker["y"] > scheduler["y"]
            else:
                assert worker["x"] > scheduler["x"] and worker["y"] < scheduler["y"]
            await capture_subscription_details(
                "Schedule and processing diagnostics", "subscription-windows"
            )
        else:
            await capture_subscription_details(
                "Token budgets", "activity-budget-targets"
            )
        assert await page.evaluate(
            "document.documentElement.scrollWidth <= window.innerWidth"
        )
        path = folder / f"{heading.lower()}-{name}.png"
        await page.screenshot(path=str(path), full_page=True)
        captures.append(
            {"path": str(path.relative_to(ROOT)), "bytes": len(png_bytes(path))}
        )
    await page.goto(BASE + "/", wait_until="networkidle")
    assert await page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth"
    )
    badges = page.get_by_role("region", name="Account capacity").locator(
        ".dashboard-badge"
    )
    assert await badges.evaluate_all(
        """badges => badges.length >= 3 && badges.every(badge => {
            const text = document.createRange();
            text.selectNodeContents(badge);
            return text.getClientRects().length === 1 && badge.scrollWidth <= badge.clientWidth;
        })"""
    )
    await capture_subscription_details("Account capacity", "subscription-capacity")
    return captures


async def route_read_only(route):
    if route.request.method in {"GET", "HEAD"}:
        await route.continue_()
    else:
        await route.abort()


async def main():
    os.umask(0o077)
    ROOT.mkdir(mode=0o700, exist_ok=True)
    raw_binding = os.environ.get("VIBERR_BROWSER_SOURCE_BINDING", "")
    if len(raw_binding) > 8192:
        raise ValueError("Browser source binding exceeds its byte limit.")
    binding = validate_binding(json.loads(raw_binding)) if raw_binding else None
    disposable = os.environ.get("VIBERR_DISPOSABLE_ACCEPTANCE") == "1"
    capture = operations = ROOT
    if binding is not None:
        identity = uuid4().hex
        capture = ROOT / ("capture-" + identity)
        operations = ROOT / ("operations-" + identity)
        capture.mkdir(mode=0o700)
        operations.mkdir(mode=0o700)

    errors, requests, frames, operation_images = [], [], [], []
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            args=["--no-sandbox", "--disable-dev-shm-usage"]
        )
        for name, viewport in VIEWPORTS.items():
            for preference in COLOR_PREFERENCES:
                context = await browser.new_context(
                    viewport=viewport, color_scheme=preference
                )
                if not disposable:
                    await context.route("**/*", route_read_only)
                await context.add_init_script("localStorage.setItem('theme', 'light')")
                page = await context.new_page()
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.on("requestfailed", lambda request: requests.append(request.url))
                frame = await capture_queue(
                    context,
                    page,
                    path=capture / f"queue-{name}-{preference}.png",
                    binding=binding,
                    viewport=viewport,
                    preference=preference,
                )
                frames.append(frame)
                await check_navigation(page, mobile=name == "mobile")
                if preference == "dark":
                    operation_images.extend(
                        await check_configuration(
                            page, name, operations, disposable=disposable
                        )
                    )
                await context.close()
        await browser.close()
    if errors or requests:
        raise RuntimeError(
            "Browser errors or failed requests: "
            + json.dumps({"errors": errors, "requests": requests})
        )
    report = {
        "schema_version": APP_RECEIPT_SCHEMA if binding else 1,
        "kind": "docker-browser-acceptance" if binding else "docker-browser-smoke",
        "browser": "chromium",
        "screenshots": frames,
        "operations_screenshots": operation_images,
        "page_errors": errors,
        "failed_requests": requests,
    }
    if binding:
        validate_capture_receipts(
            frames,
            binding["revision"],
            expected_tree=binding["tree_sha"],
            storage_root=ROOT,
        )
        report["source_binding"] = binding
        report["report_path"] = str(
            Path("/screenshots") / capture.relative_to(ROOT) / "browser.json"
        )
    (capture / "browser.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
