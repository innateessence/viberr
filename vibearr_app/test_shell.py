from django.test import Client, TestCase, override_settings
from django.urls import reverse


@override_settings(VIBEARR_API_TOKEN="queue-test-token")
class ApplicationShellTests(TestCase):
    def test_shell_navigation_is_available_anonymously(self):
        destinations = {
            "home": "/",
            "project_list": "/projects/",
            "index": "/queue/",
            "runner_activity": "/activity/",
            "findings": "/findings/",
            "runner_plan_history": "/runner/runs/",
            "credential_list": "/credentials/",
            "coding_runner_list": "/coding-runners/",
            "runner_schedule_list": "/schedules/",
            "token_budget_list": "/token-budgets/",
            "api_settings": "/settings/",
            "runner_system": "/system/",
            "system_logs": "/logs/",
        }
        for page, url in destinations.items():
            with self.subTest(page=page):
                self.assertEqual(reverse(page), url)
                response = self.client.get(url)
                self.assertContains(response, 'aria-label="Main navigation"')
                self.assertContains(response, 'content="dark"')
                current_url = "/" if page == "project_list" else url
                self.assertContains(
                    response, f'href="{current_url}" aria-current="page"'
                )

    def test_anonymous_navigation_preserves_admin_and_machine_access_checks(self):
        client = Client(enforce_csrf_checks=True)
        admin = reverse("admin:index")
        response = client.get(admin)
        self.assertRedirects(response, f'{reverse("admin:login")}?next={admin}')
        self.assertEqual(client.post(reverse("api_enqueue")).status_code, 401)
        self.assertEqual(client.get(reverse("api_projects")).status_code, 401)
        self.assertEqual(client.get(reverse("runner_identity")).status_code, 401)
        self.assertEqual(client.post(reverse("credential_list")).status_code, 403)
        self.assertEqual(client.post(reverse("api_settings")).status_code, 403)
