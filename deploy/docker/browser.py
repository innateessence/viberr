"""Capture real browser PNGs from the disposable Docker application."""

import asyncio
import json
import os
from pathlib import Path
from uuid import uuid4

from playwright.async_api import async_playwright, expect
from vibearr_runner.browser_receipts import (
    APP_RECEIPT_SCHEMA,
    COLOR_PREFERENCES,
    VIEWPORTS,
    capture_app_receipt,
    png_bytes,
    validate_binding,
    validate_capture_receipts,
)


ROOT = Path("/artifacts")
BASE = os.environ.get("VIBEARR_BROWSER_BASE_URL", "http://vibearr:8000")


async def check_task_models(page):
    await page.wait_for_load_state("domcontentloaded")
    provider = page.get_by_role("combobox", name="Provider", exact=True)
    implementation = page.get_by_role(
        "combobox", name="Implementation model", exact=True
    )
    review = page.get_by_role("combobox", name="Review model", exact=True)
    analysis = page.get_by_role("combobox", name="Analysis model", exact=True)
    submitted_models = """provider => {
        const data = new FormData(provider.form);
        return ["implementation_model", "review_model", "analysis_model"]
            .map(field => data.getAll(`runner-${field}`));
    }"""

    await provider.select_option("codex")
    await implementation.select_option("gpt-6.2-sol")
    await review.select_option("gpt-6.3-astra")
    await analysis.select_option(label="Enter a custom model ID")
    await page.get_by_label("Custom analysis model ID", exact=True).fill(
        "custom-analysis.v2"
    )
    if await provider.evaluate(submitted_models) != [
        ["gpt-6.2-sol"],
        ["gpt-6.3-astra"],
        ["custom-analysis.v2"],
    ]:
        raise RuntimeError(
            "Code Runner dropdowns did not submit the three selected model IDs."
        )

    await review.select_option(label="Use implementation model")
    await provider.select_option("claude")
    options = await implementation.locator("option").evaluate_all(
        "options => options.map(option => option.value)"
    )
    if "claude-sonnet-5-5" not in options or "gpt-6.2-sol" in options:
        raise RuntimeError(
            "Code Runner model choices did not follow the selected provider."
        )
    if await provider.evaluate(submitted_models) != [
        ["gpt-6.2-sol"],
        [""],
        ["custom-analysis.v2"],
    ]:
        raise RuntimeError(
            "Code Runner did not preserve model values or submit a blank inherited model."
        )


async def check_ollama_model_switch(page):
    async def catalog_fixture(route):
        response = await route.fetch()
        catalog = """
for (const [id, model] of [["90001", "first:latest"], ["90002", "second:latest"]]) {
  document.querySelector("[data-model-connection]").append(new Option(model, id));
  const choice = new Option(model, model);
  Object.assign(choice.dataset, {backend: "opencode", connection: id});
  document.getElementById("runner-claude-models").append(choice);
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
    await page.get_by_role("combobox", name="Provider", exact=True).select_option(
        "opencode"
    )
    account = page.get_by_role("combobox", name="Provider credential", exact=True)
    implementation = page.locator("#id_runner-implementation_model_choice")
    await account.select_option("90001")
    await implementation.select_option("first:latest")
    await account.select_option("90002")
    await expect(implementation).to_have_value("")
    await expect(implementation.locator('option[value="second:latest"]')).to_have_count(
        1
    )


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
            f"Vibearr must render dark with a {preference} browser preference."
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
    await page.locator("#id_weekly_remaining_percent").fill("40")
    await page.locator("#id_five_hour_remaining_percent").fill("0")
    await expect(page.get_by_role("group", name="Weekly drain")).to_be_visible()
    await expect(page.get_by_label("Drain tokens at")).to_have_value("24")
    await expect(page.get_by_label("Drain target (%)")).to_have_value("5")
    await screenshot("token-budget-edit")
    if not disposable:
        return captures

    await page.get_by_label("Drain target (%)").fill("0")
    await page.get_by_role("button", name="Save token budget", exact=True).click()
    await page.get_by_role("status").filter(has_text="Token budget saved.").wait_for()
    await page.goto(BASE + "/credentials/", wait_until="networkidle")
    await page.get_by_role("link", name=f"Manage {account_name}").click()
    await page.get_by_label("Token budget", exact=True).select_option(label=budget_name)
    await page.get_by_role("button", name="Save budget selection").click()
    await expect(page.get_by_text("Subscription token budget saved.")).to_be_visible()
    await screenshot("subscription-budget")
    await page.get_by_role("link", name="Edit selected budget").click()
    await expect(page.get_by_label("Drain target (%)")).to_have_value("0")
    await expect(
        page.get_by_role("link", name=account_name, exact=True)
    ).to_be_visible()

    await page.goto(BASE + "/coding-runners/1/", wait_until="networkidle")
    await expect(page.locator("#id_runner-token_budget")).to_have_count(0)
    await page.get_by_role(
        "button", name="Save code runner settings", exact=True
    ).click()
    await page.get_by_role("status").filter(
        has_text="Code runner settings saved."
    ).wait_for()
    await check_task_models(page)
    await check_ollama_model_switch(page)

    await page.goto(BASE + "/token-budgets/", wait_until="networkidle")
    row = page.get_by_role("row").filter(has_text=budget_name)
    await expect(row.get_by_role("link", name=account_name, exact=True)).to_be_visible()
    await expect(row).to_contain_text("24h before reset · 0% target")
    await screenshot("token-budgets")
    await check_schedule_ranges(page, name)
    return captures


async def route_read_only(route):
    if route.request.method in {"GET", "HEAD"}:
        await route.continue_()
    else:
        await route.abort()


async def main():
    os.umask(0o077)
    ROOT.mkdir(mode=0o700, exist_ok=True)
    raw_binding = os.environ.get("VIBEARR_BROWSER_SOURCE_BINDING", "")
    if len(raw_binding) > 8192:
        raise ValueError("Browser source binding exceeds its byte limit.")
    binding = validate_binding(json.loads(raw_binding)) if raw_binding else None
    disposable = os.environ.get("VIBEARR_DISPOSABLE_ACCEPTANCE") == "1"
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
