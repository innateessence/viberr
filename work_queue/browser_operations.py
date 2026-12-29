"""Run explicitly in a Playwright container against a disposable UI preview."""

import os
from pathlib import Path
import unittest
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import expect, sync_playwright


class OperationsBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base_url = os.environ["VIBERR_UI_PREVIEW_URL"].rstrip("/")
        cls.artifacts = Path(
            os.environ.get("VIBERR_UI_ARTIFACTS", "/tmp/ui-screenshots")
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

    def screenshot(self, name, *, full_page=True):
        self.page.screenshot(path=str(self.artifacts / name), full_page=full_page)

    def test_subscription_budget_configuration_on_desktop_and_mobile(self):
        for device, width, height in (("desktop", 1440, 950), ("mobile", 390, 844)):
            with self.subTest(device=device):
                self.page.set_viewport_size({"width": width, "height": height})
                self.visit("/credentials/")
                rows = self.page.get_by_role(
                    "region", name="Saved connections"
                ).get_by_role("listitem")
                for name, status in (
                    ("Another Codex sign-in", "Duplicate sign-in"),
                    ("Migrated Claude subscription", "Unverified"),
                    ("Team Codex", "Connected"),
                ):
                    row = rows.filter(
                        has=self.page.get_by_role("link", name=name, exact=True)
                    )
                    expect(row.get_by_text(status, exact=True)).to_be_visible()
                self.assertNotIn("4382167a" * 8, self.page.content())
                self.screenshot(f"connections-{device}.png")
                self.page.get_by_role(
                    "link", name="Manage Migrated Claude subscription"
                ).click()
                expect(
                    self.page.get_by_role("heading", name="Subscription budget")
                ).to_have_count(0)
                self.screenshot(f"connection-{device}.png")
                self.visit("/token-budgets/")
                active = self.page.get_by_role("row").filter(
                    has_text="Use full weekly allowance"
                )
                expect(active).to_contain_text("12h before reset · 0% target")
                expect(
                    active.get_by_role("link", name="Subscription example")
                ).to_be_visible()
                self.assertTrue(
                    self.page.locator(".table-scroll").evaluate(
                        "node => node.scrollWidth <= node.clientWidth"
                    )
                )
                self.screenshot(f"token-budgets-{device}.png")
                active.get_by_role("link", name="Use full weekly allowance").click()
                expect(self.page.get_by_label("Hours before reset")).to_have_value("12")
                expect(self.page.get_by_label("Minutes before reset")).to_have_value(
                    "0"
                )
                expect(self.page.get_by_label("Minimum remaining (%)")).to_have_value(
                    "0"
                )
                self.screenshot(f"token-budget-edit-{device}.png")
                self.page.get_by_label("Minimum remaining (%)").fill("41")
                self.page.get_by_role("button", name="Save token budget").click()
                expect(
                    self.page.get_by_text(
                        "Weekly drain targets must stay at or below", exact=False
                    )
                ).to_be_visible()
                self.screenshot(f"token-budget-error-{device}.png")
                self.visit("/coding-runners/")
                self.page.get_by_role(
                    "link", name="Subscription example", exact=True
                ).click()
                expect(self.page.get_by_label("Tasks per turn")).to_have_value("6")
                expect(
                    self.page.locator("#id_runner-schedule option:checked")
                ).to_have_text("Weekday mornings")
                weekly = self.page.get_by_role(
                    "list", name="Weekly targets in time order"
                )
                expect(weekly.get_by_role("listitem")).to_have_text(
                    [
                        "Earlier than 24h before reset · 40% reserve",
                        "From 24h before reset · 10% target",
                        "From 12h before reset · 0% target",
                        "After reset with a fresh reading · 40% reserve",
                    ]
                )
                five_hour = self.page.get_by_role(
                    "list", name="Five-hour targets in time order"
                )
                expect(five_hour).to_contain_text("From 30m before reset · 5% target")
                drain = self.page.get_by_label(
                    "Use expiring five-hour allowance", exact=False
                )
                drain.uncheck()
                expect(five_hour).to_have_text("Usual reserve · 25% remaining")
                drain.check()
                self.assertTrue(
                    self.page.locator("body").evaluate(
                        "body => body.scrollWidth <= innerWidth"
                    )
                )
                self.screenshot(f"runner-budgets-{device}.png")
                self.visit("/coding-runners/")
                self.page.get_by_role(
                    "link", name="Resolve token budget conflict"
                ).click()
                expect(self.page.get_by_role("alert")).to_contain_text(
                    "Subscription work is on hold."
                )
                expect(
                    self.page.get_by_label(
                        "Resolve this budget conflict using these assignments"
                    )
                ).not_to_be_checked()

    def test_code_runner_priority_persists_and_restores_keyboard_focus(self):
        self.visit("/coding-runners/")
        rows = self.page.get_by_role("list", name="Runners in priority order")
        names = rows.locator(".runner-edit-link").all_text_contents()
        first, second, *rest = names
        down = rows.get_by_role("button", name=f"Move {first} down", exact=True)
        down.focus()
        self.page.keyboard.press("Enter")
        expect(rows.locator(".runner-edit-link")).to_have_text([second, first, *rest])
        expect(self.page.get_by_role("status")).to_contain_text("Priority order saved")
        self.page.reload()
        expect(rows.locator(".runner-edit-link")).to_have_text([second, first, *rest])
        up = rows.get_by_role("button", name=f"Move {first} up", exact=True)
        up.focus()
        self.page.keyboard.press("Enter")
        expect(rows.locator(".runner-edit-link")).to_have_text(names)
        expect(down).to_be_focused()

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
            self.page.get_by_role("heading", name="Code Runners", exact=True)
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
        ).to_be_hidden()
        self.assertLessEqual(
            self.page.evaluate("document.documentElement.scrollWidth"), 390
        )
        self.screenshot("queue-mobile.png")

    def test_workspace_wait_reflows_and_attempt_returns_to_filters(self):
        for width in (1024, 620, 390):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 844})
                self.visit("/queue/?q=shortcuts&status=queued")
                table = self.page.get_by_role("region", name="Work items table")
                expect(
                    table.get_by_text(
                        "Waiting for the active task to finish.", exact=False
                    )
                ).to_be_visible()
                self.assertEqual(
                    table.evaluate("element => element.scrollWidth"),
                    table.evaluate("element => element.clientWidth"),
                )
                table.get_by_role("link", name="Activity", exact=True).click()
                expect(
                    self.page.get_by_text("Waiting for required CI checks", exact=False)
                ).to_be_visible()

        self.visit("/queue/?q=Improve&priority=high&status=running")
        filtered = self.page.url
        self.page.locator(".item-details summary").focus()
        self.page.keyboard.press("Enter")
        self.page.get_by_role("link", name="View latest attempt and controls").click()
        expect(
            self.page.get_by_role("heading", name="Execution and delivery")
        ).to_be_visible()
        self.page.get_by_role("link", name="Back to Queue").click()
        self.assertEqual(
            parse_qs(urlparse(self.page.url).query), parse_qs(urlparse(filtered).query)
        )

    def test_workspace_findings_and_project_confirmation_keep_origin(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.visit("/projects/?search=example%2Fplayer&workflow=review")
        filtered = self.page.url
        self.page.get_by_role("link", name="Community player", exact=True).click()
        self.page.get_by_text("Delete project", exact=True).click()
        self.page.get_by_role("link", name="Review project deletion").click()
        expect(
            self.page.get_by_role("button", name="Delete project", exact=True)
        ).to_be_visible()
        self.page.get_by_role("link", name="Cancel", exact=True).click()
        self.assertEqual(self.page.url, filtered)
        self.page.get_by_role(
            "link", name="1 active finding for Community player"
        ).click()
        findings = self.page.url
        self.page.get_by_role("link", name="View in History").click()
        expect(
            self.page.get_by_role("heading", name="Evidence", exact=True)
        ).to_be_visible()
        self.page.get_by_role("link", name="Back to Findings").click()
        self.assertEqual(self.page.url, findings)

    def test_workspace_empty_status_can_return_to_all_work(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.visit("/queue/?status=closed")
        expect(
            self.page.get_by_role("heading", name="No matching work items.")
        ).to_be_visible()
        self.page.get_by_role("link", name="Show all work", exact=True).click()
        self.assertEqual(urlparse(self.page.url).query, "")
        expect(self.page.get_by_role("region", name="Work items table")).to_be_visible()

    def test_projects_home_links_to_pending_work_and_controls_monitoring(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.visit("/?search=example%2Fui")
        expect(
            self.page.get_by_role("heading", name="Projects", exact=True)
        ).to_be_visible()
        project = "Viberr UI preview"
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
        self.page.get_by_role("link", name="Viberr home").click()
        self.assertEqual(urlparse(self.page.url).path, "/")
        expect(
            self.page.get_by_role("heading", name="Dashboard", level=1)
        ).to_be_visible()

    def test_dashboard_period_links_and_responsive_layout(self):
        self.visit("/")
        expect(
            self.page.get_by_role("heading", name="Dashboard", level=1)
        ).to_be_visible()
        period = self.page.get_by_role("navigation", name="Contribution period")
        expect(period.get_by_role("link", name="24 hours")).to_have_attribute(
            "aria-current", "true"
        )
        expect(self.page.get_by_role("link", name="Opened PR #7")).to_have_attribute(
            "href", "https://github.com/example/ui/pull/7"
        )
        work = self.page.get_by_text("Improve queue navigation", exact=True)
        expect(work).to_be_visible()
        period.get_by_role("link", name="7 days").click()
        expect(period.get_by_role("link", name="7 days")).to_have_attribute(
            "aria-current", "true"
        )
        self.assertEqual(parse_qs(urlparse(self.page.url).query), {"period": ["7d"]})
        expect(work).to_be_visible()
        for width in (1024, 390, 320):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 844})
                self.assertLessEqual(
                    self.page.evaluate("document.documentElement.scrollWidth"), width
                )
                expect(
                    self.page.get_by_role("heading", name="Needs attention")
                ).to_be_visible()
                expect(
                    self.page.get_by_role("heading", name="Contributions")
                ).to_be_visible()
        run = self.page.get_by_role("link", name="View run", exact=True)
        run.focus()
        attention = self.page.get_by_role("region", name="Needs attention")
        for link in attention.get_by_role("link").all():
            self.page.keyboard.press("Tab")
            expect(link).to_be_focused()
        self.page.keyboard.press("Tab")
        expect(period.get_by_role("link", name="24 hours")).to_be_focused()
        run.click()
        expect(
            self.page.get_by_role("heading", name="Improve queue navigation")
        ).to_be_visible()

    def test_project_access_requires_a_verified_subscription(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.visit("/projects/?search=example%2Fplayer&workflow=review")
        self.page.get_by_role("link", name="Community player", exact=True).click()
        profile = self.page.locator(".project-access-runner").filter(
            has_text="Studio secondary profile"
        )
        expect(profile).to_contain_text("Verify the subscription login in Connections")
        expect(profile.get_by_role("link", name="Connections")).to_have_attribute(
            "href", "/credentials/"
        )
        allowed = profile.get_by_role("checkbox")
        expect(allowed).not_to_be_checked()
        profile.screenshot(path=self.artifacts / "project-access-unverified-phone.png")
        allowed.check()
        self.page.get_by_role("button", name="Save changes").click()
        expect(
            self.page.get_by_text(
                "Verify the subscription login in Connections before allowing source access.",
                exact=True,
            ).first
        ).to_be_visible()
        expect(
            self.page.get_by_role("heading", name="Review project access")
        ).to_have_count(0)

    def test_project_access_reviews_before_allowing_recipients_and_github_writes(self):
        path = "/projects/?search=example%2Fplayer&workflow=review"
        for viewport, width in (("desktop", 1280), ("phone", 390)):
            with self.subTest(viewport=viewport):
                self.page.set_viewport_size({"width": width, "height": 844})
                self.visit(path)
                self.page.get_by_role(
                    "link", name="Community player", exact=True
                ).click()
                mode = self.page.get_by_label("Project mode", exact=True)
                review = self.page.get_by_label("Post reviews on GitHub", exact=True)
                allowed = self.page.get_by_label(
                    "Studio review profile · docker-worker-preview", exact=True
                )
                expect(mode).to_have_value("private")
                expect(review).to_be_disabled()
                expect(review).not_to_be_checked()
                expect(allowed).not_to_be_checked()
                if viewport == "desktop":
                    self.page.evaluate(
                        "() => { document.activeElement.blur(); window.scrollTo(0, 0); }"
                    )
                    self.screenshot("project-access-editor-desktop.png")
                reserved = self.page.get_by_label("Reserved GitHub credential")
                expect(reserved).to_be_hidden()
                advanced = self.page.get_by_text("Advanced settings", exact=True)
                advanced.click()
                expect(reserved.locator("option:checked")).to_have_text(
                    "Studio reserved token"
                )
                advanced.click()

                mode.select_option("contribute")
                expect(review).to_be_enabled()
                expect(review).not_to_be_checked()
                allowed.check()
                review.check()
                self.page.get_by_role("button", name="Save changes").click()
                heading = self.page.get_by_role("heading", name="Review project access")
                expect(heading).to_be_focused()
                summary = self.page.get_by_role("region", name="Review project access")
                for detail in (
                    "Studio subscription",
                    "gpt-5.4-mini",
                    "Studio issue discovery",
                    "Studio source reader",
                    "Studio release publisher",
                    "https://github.com/example/player.git",
                    "Post reviews on GitHub",
                ):
                    expect(summary).to_contain_text(detail)
                expect(summary.get_by_role("link", name="Settings")).to_have_attribute(
                    "href", "/settings/"
                )
                expect(summary).not_to_contain_text("Studio reserved token")
                expect(summary).not_to_contain_text("fixture-writer-secret-8")
                self.assertLessEqual(
                    self.page.evaluate("document.documentElement.scrollWidth"), width
                )
                self.screenshot(f"project-access-review-{viewport}.png", full_page=True)
                self.page.get_by_role("button", name="Confirm project access").click()
                expect(self.page.get_by_label("Search projects")).to_have_value(
                    "example/player"
                )
                row = self.page.get_by_role("row").filter(has_text="Community player")
                expect(row).to_contain_text("Contribute")
                expect(row).to_contain_text("GitHub reviews if eligible")

                row.get_by_role("link", name="Community player", exact=True).click()
                expect(allowed).to_be_checked()
                expect(review).to_be_checked()
                mode.select_option("private")
                expect(review).to_be_disabled()
                expect(review).not_to_be_checked()
                allowed.uncheck()
                self.page.get_by_role("button", name="Save changes").click()
                expect(row).to_contain_text("Private PR reviews")
                expect(row).to_contain_text("No Code Runners allowed")

    def test_projects_overview_filters_and_opens_findings_and_history(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.visit("/projects/")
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
        self.assertLessEqual(
            self.page.evaluate("document.documentElement.scrollWidth"), 390
        )
        self.screenshot("projects-filtered-mobile.png")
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
        expect(rows).to_contain_text("Viberr UI preview")
        expect(rows.locator(".project-wait")).to_contain_text("Active work is waiting")

    def test_health_mobile_and_unknown_state(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.visit("/system/")
        expect(
            self.page.get_by_text(
                "Free space and worker health are unknown", exact=False
            )
        ).to_be_visible()
        self.assertLessEqual(
            self.page.evaluate("document.documentElement.scrollWidth"), 390
        )
        self.screenshot("health-mobile.png")

    def test_private_review_shows_read_only_history_on_mobile(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.visit("/projects/")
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
        form = self.page.locator('form[action*="/cancel/"]')
        expect(form.locator('input[name="csrfmiddlewaretoken"]')).not_to_have_value("")
        self.assertEqual(form.get_attribute("method"), "post")
        self.screenshot("run-detail-desktop.png")

    def test_desktop_sidebar_order_keyboard_and_current_destination(self):
        self.visit("/")
        nav = self.page.get_by_role("navigation", name="Main navigation")
        paths = {
            "Dashboard": "/",
            "Projects": "/projects/",
            "Queue": "/queue/",
            "Activity": "/activity/",
            "Findings": "/findings/",
            "History": "/runner/runs/",
            "Connections": "/credentials/",
            "Code Runners": "/coding-runners/",
            "Schedules": "/schedules/",
            "Token Budgets": "/token-budgets/",
            "Settings": "/settings/",
            "Health": "/system/",
            "Logs": "/logs/",
        }
        self.assertEqual(
            [name.strip() for name in nav.get_by_role("link").all_text_contents()],
            list(paths),
        )
        self.page.keyboard.press("Tab")
        skip = self.page.get_by_role("link", name="Skip to content")
        expect(skip).to_be_focused()
        self.page.keyboard.press("Enter")
        expect(self.page.get_by_role("main")).to_be_focused()
        self.visit("/queue/")
        self.visit("/")
        self.page.keyboard.press("Tab")
        self.page.keyboard.press("Tab")
        expect(self.page.get_by_role("link", name="Viberr home")).to_be_focused()
        self.page.keyboard.press("Tab")
        dashboard = nav.get_by_role("link", name="Dashboard", exact=True)
        expect(dashboard).to_be_focused()
        self.assertEqual(
            dashboard.evaluate("element => getComputedStyle(element).outlineStyle"),
            "solid",
        )
        for name, path in paths.items():
            with self.subTest(destination=name):
                link = nav.get_by_role("link", name=name, exact=True)
                expect(link).to_have_attribute("href", path)
                link.click()
                self.assertEqual(urlparse(self.page.url).path, path)
                expect(nav.locator('[aria-current="page"]')).to_have_text(name)
                expect(
                    self.page.get_by_role("main").get_by_role("heading", level=1)
                ).to_be_visible()
                self.assertLessEqual(
                    self.page.evaluate("document.documentElement.scrollWidth"), 1440
                )
                if name == "Code Runners":
                    self.screenshot("code-runners-desktop.png")
                if name == "Projects":
                    self.screenshot("projects-desktop.png")

    def test_mobile_menu_keyboard_focus_and_resizing(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.visit("/projects/")
        self.screenshot("projects-mobile.png")
        nav = self.page.get_by_role("navigation", name="Main navigation")
        menu = self.page.locator(".app-navigation > summary")
        expect(menu).to_be_visible()
        self.assertGreaterEqual(menu.bounding_box()["height"], 44)
        self.page.keyboard.press("Tab")
        self.page.keyboard.press("Tab")
        self.page.keyboard.press("Tab")
        expect(menu).to_be_focused()
        expect(nav).to_be_hidden()
        self.page.keyboard.press("Enter")
        expect(nav).to_be_visible()
        self.screenshot("navigation-mobile.png", full_page=False)
        self.page.keyboard.press("Tab")
        expect(nav.get_by_role("link", name="Dashboard")).to_be_focused()
        self.page.keyboard.press("Escape")
        expect(nav).to_be_hidden()
        expect(menu).to_be_focused()
        self.page.keyboard.press("Space")
        connections = nav.get_by_role("link", name="Connections")
        for _ in range(7):
            self.page.keyboard.press("Tab")
        expect(connections).to_be_focused()
        self.page.keyboard.press("Enter")
        self.page.wait_for_url(self.base_url + "/credentials/")
        expect(nav).to_be_hidden()
        self.page.set_viewport_size({"width": 1024, "height": 844})
        expect(connections).to_have_attribute("aria-current", "page")
        expect(connections).to_be_visible()
        expect(menu).to_be_hidden()
        connections.focus()
        self.page.set_viewport_size({"width": 390, "height": 844})
        expect(nav).to_be_hidden()
        expect(menu).to_be_focused()
        self.page.keyboard.press("Enter")
        self.assertLessEqual(
            self.page.evaluate("document.documentElement.scrollWidth"), 390
        )

    def test_shell_remains_dark_under_color_preferences_and_old_bookmarks(self):
        for width in (1024, 390):
            for preference in ("light", "dark"):
                with self.subTest(width=width, preference=preference):
                    self.page.set_viewport_size({"width": width, "height": 844})
                    self.page.emulate_media(color_scheme=preference)
                    self.visit("/")
                    self.page.evaluate("localStorage.setItem('theme', 'light')")
                    self.visit("/queue/?theme=light&q=queue")
                    self.assertEqual(
                        parse_qs(urlparse(self.page.url).query),
                        {"theme": ["light"], "q": ["queue"]},
                    )
                    self.assertTrue(
                        self.page.evaluate(
                            "value => matchMedia(`(prefers-color-scheme: ${value})`).matches",
                            preference,
                        )
                    )
                    style = self.page.locator("html").evaluate(
                        """element => {
                        const style = getComputedStyle(element);
                        return [style.colorScheme, style.backgroundColor, style.color];
                    }"""
                    )
                    self.assertNotIn("light", style[0])
                    self.assertIn("dark", style[0])
                    self.assertEqual(
                        style[1:], ["rgb(17, 19, 26)", "rgb(240, 239, 247)"]
                    )
                    expect(
                        self.page.get_by_role("button", name="Appearance")
                    ).to_have_count(0)
                    self.assertLessEqual(
                        self.page.evaluate("document.documentElement.scrollWidth"),
                        width,
                    )

    def test_shell_reflows_at_200_percent_equivalent_with_a_long_project_name(self):
        # A 1240px-wide desktop at 200% zoom has 620 CSS pixels of layout width.
        context = self.browser.new_context(
            viewport={"width": 620, "height": 500}, device_scale_factor=2
        )
        self.addCleanup(context.close)
        page = context.new_page()
        page.goto(self.base_url + "/projects/")
        title = page.locator(".project-name .cell-title").first
        title.evaluate("(element, name) => { element.textContent = name; }", "R" * 200)
        self.assertGreater(title.bounding_box()["height"], 20)
        self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), 620)
        menu = page.locator(".app-navigation > summary")
        menu.click()
        logs = page.get_by_role("navigation", name="Main navigation").get_by_role(
            "link", name="Logs", exact=True
        )
        self.assertGreaterEqual(logs.bounding_box()["height"], 44)
        logs.focus()
        page.keyboard.press("Escape")
        expect(menu).to_be_in_viewport()
        expect(menu).to_be_focused()

    def test_mobile_navigation_works_without_javascript(self):
        context = self.browser.new_context(
            java_script_enabled=False, viewport={"width": 390, "height": 844}
        )
        self.addCleanup(context.close)
        page = context.new_page()
        page.goto(self.base_url + "/")
        nav = page.get_by_role("navigation", name="Main navigation")
        expect(nav).to_be_visible()
        page.locator(".app-navigation > summary").click()
        expect(nav).to_be_hidden()
        page.locator(".app-navigation > summary").click()
        nav.get_by_role("link", name="Logs").click()
        expect(page.get_by_role("heading", name="Logs", exact=True)).to_be_visible()

    def test_brand_assets_preserve_the_open_v_at_tab_size(self):
        self.visit("/")
        favicon = self.page.locator('link[rel="icon"][type="image/svg+xml"]')
        icon = favicon.get_attribute("href")
        mark = self.page.locator(".brand-mark")
        expect(mark).to_have_attribute("aria-hidden", "true")
        self.assertEqual(
            mark.evaluate("element => getComputedStyle(element).backgroundImage"),
            f'url("{self.base_url}{icon}")',
        )
        pixels = self.page.evaluate(
            """async url => {
            const image = new Image();
            image.src = url;
            await image.decode();
            const canvas = document.createElement("canvas");
            canvas.width = canvas.height = 16;
            const draw = canvas.getContext("2d");
            draw.drawImage(image, 0, 0, 16, 16);
            return [[3, 4], [8, 4], [12, 4], [8, 12]].map(([x, y]) =>
                Array.from(draw.getImageData(x, y, 1, 1).data)
            );
        }""",
            icon,
        )
        left, opening, right, base = pixels
        self.assertGreater(left[3], 128)
        self.assertGreater(left[0], left[1])
        self.assertEqual(opening[3], 0)
        self.assertGreater(right[3], 128)
        self.assertGreater(right[2], right[0])
        self.assertGreater(base[3], 128)
        ico = self.page.locator('link[rel="icon"][type="image/x-icon"]').get_attribute(
            "href"
        )
        ico_bytes = self.context.request.get(self.base_url + ico).body()
        self.assertEqual(ico_bytes[:6], b"\0\0\1\0\3\0")
        self.assertEqual(
            [(ico_bytes[index], ico_bytes[index + 1]) for index in (6, 22, 38)],
            [(16, 16), (32, 32), (48, 48)],
        )
        touch = self.page.locator('link[rel="apple-touch-icon"]').get_attribute("href")
        png = self.context.request.get(self.base_url + touch).body()
        self.assertEqual(png[16:24], b"\0\0\0\xb4\0\0\0\xb4")


if __name__ == "__main__":
    unittest.main()
