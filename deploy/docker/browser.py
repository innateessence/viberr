"""Capture real browser PNGs from the disposable Docker application."""

import asyncio
import json
import os
from pathlib import Path
from uuid import uuid4

from playwright.async_api import async_playwright, expect
from vibearr_runner.browser_receipts import capture_receipt, png_bytes, validate_binding


ROOT = Path("/artifacts")
BASE = os.environ.get("VIBEARR_BROWSER_BASE_URL", "http://vibearr:8000")


def image_record(path, *, binding, url, viewport, theme):
    if binding is None:
        return {"path": path.name, "bytes": len(png_bytes(path))}
    return capture_receipt(
        binding,
        path,
        receipt_path=Path("/screenshots") / path.relative_to(ROOT),
        url=url,
        viewport=viewport,
        theme=theme,
    )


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
            "Coding Runner dropdowns did not submit the three selected model IDs."
        )

    await review.select_option(label="Use implementation model")
    await provider.select_option("claude")
    options = await implementation.locator("option").evaluate_all(
        "options => options.map(option => option.value)"
    )
    if "claude-sonnet-5-5" not in options or "gpt-6.2-sol" in options:
        raise RuntimeError(
            "Coding Runner model choices did not follow the selected provider."
        )
    if await provider.evaluate(submitted_models) != [
        ["gpt-6.2-sol"],
        [""],
        ["custom-analysis.v2"],
    ]:
        raise RuntimeError(
            "Coding Runner did not preserve model values or submit a blank inherited model."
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


async def main():
    os.umask(0o077)
    ROOT.mkdir(mode=0o700, exist_ok=True)
    raw_binding = os.environ.get("VIBEARR_BROWSER_SOURCE_BINDING", "")
    if len(raw_binding) > 8192:
        raise ValueError("Browser source binding exceeds its byte limit.")
    binding = validate_binding(json.loads(raw_binding)) if raw_binding else None
    capture = ROOT
    if binding is not None:
        capture = ROOT / ("capture-" + uuid4().hex)
        capture.mkdir(mode=0o700)
    errors, requests, images = [], [], []
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            args=["--no-sandbox", "--disable-dev-shm-usage"]
        )
        for name, width, height in (("desktop", 1440, 1000), ("mobile", 390, 844)):
            viewport = {"width": width, "height": height}
            context = await browser.new_context(viewport=viewport, color_scheme="light")
            page = await context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("requestfailed", lambda request: requests.append(request.url))
            response = await page.goto(BASE + "/", wait_until="networkidle")
            if response is None or response.status != 200 or page.url != BASE + "/":
                raise RuntimeError(
                    "The Docker application did not serve its Projects home page."
                )
            await page.get_by_role("heading", name="Projects", exact=True).wait_for()
            response = await page.goto(
                BASE + "/queue/?theme=light", wait_until="networkidle"
            )
            if response is None or response.status != 200:
                raise RuntimeError(
                    "The Docker application did not serve its queue page."
                )
            await page.get_by_role("heading", name="Queue", exact=True).wait_for()
            style = await context.request.get(BASE + "/static/work_queue/queue.css")
            if style.status != 200 or "text/css" not in style.headers.get(
                "content-type", ""
            ):
                raise RuntimeError(
                    "Released static styles are missing from the application image."
                )
            light = capture / ("queue-" + name + "-light.png")
            await page.screenshot(path=str(light), full_page=True)
            images.append(
                image_record(
                    light,
                    binding=binding,
                    url=page.url,
                    viewport=viewport,
                    theme="light",
                )
            )
            await page.get_by_role("button", name="Switch to dark theme").click()
            await page.get_by_role("button", name="Switch to light theme").wait_for()
            dark = capture / ("queue-" + name + "-dark.png")
            await page.screenshot(path=str(dark), full_page=True)
            images.append(
                image_record(
                    dark, binding=binding, url=page.url, viewport=viewport, theme="dark"
                )
            )
            await page.goto(
                BASE + "/credentials/?theme=light", wait_until="networkidle"
            )
            await page.get_by_role("link", name="Add credential", exact=True).click()
            await page.locator("#id_provider").select_option("codex")
            await page.locator("#id_kind").select_option("login")
            await page.locator("#id_name").fill("ChatGPT subscription")
            login = capture / ("subscription-" + name + ".png")
            await page.screenshot(path=str(login), full_page=True)
            images.append(
                image_record(
                    login,
                    binding=binding,
                    url=page.url,
                    viewport=viewport,
                    theme="light",
                )
            )
            await page.locator("#id_provider").select_option("opencode")
            await page.locator("#id_kind").select_option("connection")
            await page.locator("#id_name").fill("External Ollama")
            await page.locator("#id_connection_endpoint").fill(
                "http://192.168.1.20:11434"
            )
            ollama = capture / ("external-ollama-" + name + ".png")
            await page.screenshot(path=str(ollama), full_page=True)
            images.append(
                image_record(
                    ollama,
                    binding=binding,
                    url=page.url,
                    viewport=viewport,
                    theme="light",
                )
            )
            await page.goto(
                BASE + "/token-budgets/?theme=light", wait_until="networkidle"
            )
            await page.get_by_role("link", name="Add token budget", exact=True).click()
            budget_name = "Weekly reserve " + name + " " + uuid4().hex[:8]
            await page.locator("#id_name").fill(budget_name)
            await page.locator("#id_weekly_remaining_percent").fill("40")
            await page.locator("#id_five_hour_remaining_percent").fill("0")
            budget_form = capture / ("token-budget-edit-" + name + ".png")
            await page.screenshot(path=str(budget_form), full_page=True)
            images.append(
                image_record(
                    budget_form,
                    binding=binding,
                    url=page.url,
                    viewport=viewport,
                    theme=await page.locator("html").get_attribute("data-theme"),
                )
            )
            await page.get_by_role(
                "button", name="Save token budget", exact=True
            ).click()
            await page.get_by_role("status").filter(
                has_text="Token budget saved."
            ).wait_for()
            await page.goto(
                BASE + "/coding-runners/1/?theme=light", wait_until="networkidle"
            )
            await page.locator("#id_runner-token_budget").select_option(
                label=budget_name
            )
            await page.get_by_role(
                "button", name="Save coding runner settings", exact=True
            ).click()
            await page.get_by_role("status").filter(
                has_text="Coding runner settings saved."
            ).wait_for()
            await check_task_models(page)
            await page.goto(
                BASE + "/token-budgets/?theme=light", wait_until="networkidle"
            )
            row = page.get_by_role("row").filter(has_text=budget_name)
            await row.get_by_role("link", name="Default runner", exact=True).wait_for()
            budget_list = capture / ("token-budgets-" + name + ".png")
            await page.screenshot(path=str(budget_list), full_page=True)
            images.append(
                image_record(
                    budget_list,
                    binding=binding,
                    url=page.url,
                    viewport=viewport,
                    theme="light",
                )
            )
            await check_schedule_ranges(page, name)
            await context.close()
        await browser.close()
    if errors or requests:
        raise RuntimeError(
            "Browser errors or failed requests: "
            + json.dumps({"errors": errors, "requests": requests})
        )
    report = {
        "schema_version": 2 if binding else 1,
        "kind": "docker-browser-acceptance" if binding else "docker-browser-smoke",
        "browser": "chromium",
        "screenshots": images,
        "page_errors": errors,
        "failed_requests": requests,
    }
    if binding:
        report["source_binding"] = binding
        report["report_path"] = str(
            Path("/screenshots") / capture.relative_to(ROOT) / "browser.json"
        )
    (capture / "browser.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
