"""Run explicitly in a Playwright container against a disposable UI preview."""

import os
from pathlib import Path
import unittest
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import expect, sync_playwright


class OperationsBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base_url = os.environ["VIBEARR_UI_PREVIEW_URL"].rstrip("/")
        cls.artifacts = Path(
            os.environ.get("VIBEARR_UI_ARTIFACTS", "/tmp/ui-screenshots")
        )
        cls.artifacts.mkdir(parents=True, exist_ok=True)
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.context = self.browser.new_context(
            viewport={"width": 1440, "height": 1100}
        )
        self.page = self.context.new_page()
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))

    def tearDown(self):
        self.context.close()
        self.assertEqual(self.errors, [])

    def visit(self, path):
        response = self.page.goto(self.base_url + path)
        self.assertEqual(response.status, 200)

    def screenshot(self, name):
        self.page.screenshot(path=str(self.artifacts / name), full_page=True)

    def test_queue_status_navigation_preserves_filters_and_clear_keeps_status(self):
        self.visit("/queue/?q=queue&priority=high&status=queued")
        self.page.get_by_role("navigation", name="Filter by status").get_by_role(
            "link", name="Failed"
        ).click()
        query = parse_qs(urlparse(self.page.url).query)
        self.assertEqual(
            query, {"q": ["queue"], "priority": ["high"], "status": ["failed"]}
        )
        expect(self.page.locator("#status-filter")).to_have_value("failed")
        self.page.locator(".filter-summary").get_by_role(
            "link", name="Clear filters"
        ).click()
        self.assertEqual(
            parse_qs(urlparse(self.page.url).query), {"status": ["failed"]}
        )
        rows = self.page.get_by_role("region", name="Work items table").locator(
            "tbody tr"
        )
        expect(rows).to_have_count(1)
        expect(
            rows.get_by_text("Handle malformed queue filters", exact=True)
        ).to_be_visible()

    def test_configuration_queue_activity_and_history_navigation(self):
        self.visit("/system/")
        self.page.get_by_role("link", name="Configure runners", exact=True).click()
        expect(
            self.page.get_by_role("heading", name="Coding Runners", exact=True)
        ).to_be_visible()
        self.page.get_by_role("navigation", name="Main navigation").get_by_role(
            "link", name="Queue", exact=True
        ).click()
        row = (
            self.page.get_by_role("region", name="Work items table")
            .get_by_role("row")
            .filter(has_text="Improve queue navigation")
        )
        row.locator("summary").click()
        row.get_by_role("link", name="View latest attempt and controls").click()
        expect(
            self.page.get_by_role("button", name="Request cancellation")
        ).to_be_visible()
        expect(self.page.get_by_role("button", name="Stop and retry")).to_be_visible()
        self.page.get_by_role("navigation", name="Main navigation").get_by_role(
            "link", name="Activity", exact=True
        ).click()
        expect(
            self.page.get_by_text("Waiting for required CI checks", exact=False)
        ).to_be_visible()
        self.screenshot("activity-desktop.png")
        self.page.get_by_role("navigation", name="Main navigation").get_by_role(
            "link", name="History", exact=True
        ).click()
        self.page.locator("#run-state").select_option("completed")
        self.page.get_by_role("button", name="Filter", exact=True).click()
        expect(self.page.get_by_text("succeeded", exact=True)).to_be_visible()
        expect(
            self.page.get_by_role("link", name="View pull request")
        ).to_have_attribute("href", "https://github.com/example/ui/pull/7")
        self.screenshot("history-desktop.png")

    def test_queue_desktop_and_mobile_fit_viewport(self):
        self.visit("/queue/")
        self.screenshot("queue-desktop.png")
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.reload()
        expect(
            self.page.get_by_role("navigation", name="Main navigation")
        ).to_be_visible()
        self.assertLessEqual(
            self.page.evaluate("document.documentElement.scrollWidth"), 390
        )
        self.screenshot("queue-mobile.png")

    def test_projects_home_links_to_pending_work_and_controls_monitoring(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.visit("/?search=example%2Fui")
        expect(
            self.page.get_by_role("heading", name="Projects", exact=True)
        ).to_be_visible()
        project = "vibearr UI preview"
        row = self.page.get_by_role("row").filter(has_text=project)
        row.get_by_role("button", name=f"Resume monitoring for {project}").click()
        expect(self.page.get_by_label("Search projects")).to_have_value("example/ui")
        row.get_by_role("button", name=f"Pause monitoring for {project}").click()
        expect(self.page.get_by_label("Search projects")).to_have_value("example/ui")
        expect(
            row.get_by_role("button", name=f"Resume monitoring for {project}")
        ).to_be_visible()
        self.assertLessEqual(
            self.page.evaluate("document.documentElement.scrollWidth"), 390
        )
        row.get_by_role("link", name=f"1 pending work item for {project}").click()
        target = urlparse(self.page.url)
        self.assertEqual(target.path, "/queue/")
        self.assertEqual(parse_qs(target.query)["status"], ["queued"])
        rows = self.page.get_by_role("region", name="Work items table").locator(
            "tbody tr"
        )
        expect(rows).to_have_count(1)
        expect(
            rows.get_by_text("Add keyboard shortcuts to the queue", exact=True)
        ).to_be_visible()
        self.page.get_by_role("link", name="vibearr home").click()
        self.assertEqual(urlparse(self.page.url).path, "/")

    def test_projects_overview_filters_and_opens_findings_and_history(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.visit("/")
        self.page.get_by_role("button", name="Switch to light theme").click()
        search = self.page.get_by_label("Search projects")
        workflow = self.page.get_by_label("Workflow", exact=True)
        state = self.page.get_by_label("State", exact=True)
        count = self.page.locator(".project-count")
        rows = self.page.locator(".projects-table tbody tr")
        expect(count).to_have_text("2 projects")

        search.fill("EXAMPLE/PLAYER")
        workflow.select_option("review")
        state.select_option("findings")
        search.press("Enter")
        expect(count).to_have_text("Showing 1 of 2 projects")
        expect(search).to_have_value("EXAMPLE/PLAYER")
        expect(workflow).to_have_value("review")
        expect(state).to_have_value("findings")
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text("Community player")
        expect(self.page.locator("html")).to_have_attribute("data-theme", "light")
        self.assertLessEqual(
            self.page.evaluate("document.documentElement.scrollWidth"), 390
        )
        self.screenshot("projects-filtered-mobile-light.png")
        self.page.set_viewport_size({"width": 320, "height": 844})
        expect(self.page.get_by_role("link", name="Clear filters")).to_be_in_viewport(
            ratio=1
        )
        self.assertLessEqual(
            self.page.evaluate("document.documentElement.scrollWidth"), 320
        )

        rows.get_by_role("link", name="1 active finding for Community player").click()
        self.assertEqual(urlparse(self.page.url).path, "/findings/")
        expect(
            self.page.get_by_text("An empty playlist crashes on import.")
        ).to_be_visible()
        self.page.go_back()
        rows.locator(".project-last-activity").get_by_role("link").click()
        expect(self.page.get_by_role("heading", name="Review PR #17")).to_be_visible()
        self.page.go_back()

        search.fill("missing repository")
        self.page.get_by_role("button", name="Filter", exact=True).click()
        expect(count).to_have_text("Showing 0 of 2 projects")
        expect(
            self.page.get_by_role("heading", name="No projects match these filters.")
        ).to_be_visible()
        self.page.get_by_role("link", name="Clear filters").click()
        expect(count).to_have_text("2 projects")
        expect(search).to_have_value("")
        expect(workflow).to_have_value("")
        expect(state).to_have_value("")
        expect(rows).to_have_count(2)

        state.select_option("waiting")
        self.page.get_by_role("button", name="Filter", exact=True).click()
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text("vibearr UI preview")
        expect(rows.locator(".project-wait")).to_contain_text("Active work is waiting")

    def test_system_mobile_dark_theme_and_unknown_state(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.visit("/system/?theme=dark")
        expect(self.page.locator("html")).to_have_attribute("data-theme", "dark")
        expect(
            self.page.get_by_text(
                "Free space and worker health are unknown", exact=False
            )
        ).to_be_visible()
        self.assertLessEqual(
            self.page.evaluate("document.documentElement.scrollWidth"), 390
        )
        self.screenshot("system-mobile-dark.png")

    def test_private_review_shows_read_only_history_on_mobile(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.visit("/")
        row = self.page.get_by_role("row").filter(has_text="Community player")
        expect(row.get_by_text("Review PRs on", exact=True)).to_be_visible()
        expect(row.get_by_text("Private PR reviews", exact=True)).to_be_visible()
        row.get_by_role("link", name="View queue", exact=True).click()
        self.page.get_by_role("link", name="Latest private review attempt").click()
        expect(self.page.get_by_role("heading", name="Review PR #17")).to_be_visible()
        expect(
            self.page.get_by_text("Private review · Community player")
        ).to_be_visible()
        expect(self.page.get_by_text("player/playlist.py:12")).to_be_visible()
        expect(self.page.get_by_text("b" * 40)).to_be_visible()
        expect(
            self.page.get_by_role("button", name="Request cancellation")
        ).to_have_count(0)
        self.assertLessEqual(
            self.page.evaluate("document.documentElement.scrollWidth"), 390
        )
        self.screenshot("private-review-mobile.png")

    def test_operator_forms_send_csrf_and_task_text_is_escaped(self):
        self.visit("/activity/")
        expect(self.page.locator(".run-card script")).to_have_count(0)
        self.page.get_by_role("link", name="Details, evidence and controls").click()
        form = self.page.locator('form[action$="/cancel/"]')
        expect(form.locator('input[name="csrfmiddlewaretoken"]')).not_to_have_value("")
        self.assertEqual(form.get_attribute("method"), "post")
        self.screenshot("run-detail-desktop.png")


if __name__ == "__main__":
    unittest.main()
