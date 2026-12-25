import json
from datetime import datetime, timezone
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from viberr_runner.gates import schedule
from work_queue.services import enqueue_item

from .configuration import configuration_document
from .auth import token_digest
from .models import RunnerIdentity
from .services import claim_run
from .settings_models import RunnerSchedule, RunnerSettings
from .test_multiple_runners import form_data
from .test_settings import ConfiguredProjectTestCase


class SharedScheduleViewsTests(TestCase):
    def test_schedules_navigation_follows_coding_runners(self):
        response = self.client.get(reverse("runner_schedule_list"))
        self.assertContains(response, "Schedules")
        content = response.content.decode()
        self.assertLess(
            content.index('href="/coding-runners/"'),
            content.index('href="/schedules/"'),
        )
        self.assertContains(response, 'href="/schedules/" aria-current="page"')

    def test_create_multiple_named_schedules(self):
        for name in ("Morning", "Evening", "Weekend"):
            response = self.client.post(
                reverse("runner_schedule_add"),
                {
                    "name": name,
                    "schedule_mode": "continuous",
                    "timezone": "UTC",
                    "windows": "[]",
                },
            )
            saved = RunnerSchedule.objects.get(name=name)
            self.assertRedirects(
                response, reverse("runner_schedule_edit", args=[saved.pk])
            )
        self.assertEqual(RunnerSchedule.objects.count(), 4)

    def test_runner_selects_one_saved_schedule(self):
        selected = RunnerSchedule.objects.create(
            name="Evening", timezone="Europe/London"
        )
        data = form_data(RunnerSettings(name="Second"), schedule=selected.pk)
        response = self.client.post(reverse("coding_runner_add"), data)
        self.assertEqual(response.status_code, 302)
        saved = RunnerSettings.objects.get(name="Second")
        self.assertEqual(saved.schedule, selected)
        response = self.client.get(reverse("coding_runner_edit", args=[saved.pk]))
        fields = response.context["runner_form"].fields
        self.assertIn("schedule", fields)
        for name in ("schedule_mode", "timezone", "windows"):
            self.assertNotIn(name, fields)

    def test_runner_requires_a_schedule(self):
        data = form_data(RunnerSettings.objects.get(pk=1), schedule="")
        response = self.client.post(reverse("coding_runner_edit", args=[1]), data)
        self.assertFormError(
            response.context["runner_form"], "schedule", "This field is required."
        )
        self.assertEqual(RunnerSettings.objects.get(pk=1).schedule_id, 1)

    def test_unknown_schedule_assignment_is_rejected(self):
        data = form_data(RunnerSettings.objects.get(pk=1), schedule=987654)
        response = self.client.post(reverse("coding_runner_edit", args=[1]), data)
        self.assertIn("schedule", response.context["runner_form"].errors)
        self.assertEqual(RunnerSettings.objects.get(pk=1).schedule_id, 1)

    def test_invalid_timezone_does_not_create_schedule(self):
        response = self.client.post(
            reverse("runner_schedule_add"),
            {
                "name": "Invalid",
                "schedule_mode": "continuous",
                "timezone": "Not/A_Zone",
                "windows": "[]",
            },
        )
        self.assertIn("timezone", response.context["form"].errors)
        self.assertFalse(RunnerSchedule.objects.filter(name="Invalid").exists())

    def test_invalid_windows_do_not_replace_saved_schedule(self):
        saved = RunnerSchedule.objects.create(name="Saved")
        response = self.client.post(
            reverse("runner_schedule_edit", args=[saved.pk]),
            {
                "name": saved.name,
                "schedule_mode": "windows",
                "timezone": "UTC",
                "windows": '[{"days":[7],"start":"22:00","end":"06:00"}]',
            },
        )
        self.assertIn("windows", response.context["form"].errors)
        saved.refresh_from_db()
        self.assertEqual(saved.schedule_mode, "continuous")

    def test_editing_saved_ranges_preserves_days_times_and_timezone(self):
        windows = [
            {"days": list(range(7)), "start": "03:00", "end": "10:00"},
            {"days": [4], "start": "22:00", "end": "06:00"},
        ]
        saved = RunnerSchedule.objects.create(
            name="Early and late",
            schedule_mode="windows",
            timezone="America/Los_Angeles",
            windows=windows,
        )
        listing = self.client.get(reverse("runner_schedule_list"))
        self.assertContains(listing, "Scheduled time ranges")
        url = reverse("runner_schedule_edit", args=[saved.pk])
        response = self.client.get(url)
        self.assertContains(response, "Scheduled time ranges")
        self.assertContains(response, 'name="windows-0-start" value="03:00"')
        self.assertContains(response, 'name="windows-0-end" value="10:00"')
        self.assertContains(response, "Ends the next day")
        self.assertNotContains(response, "<textarea")
        response = self.client.post(
            url,
            {
                "name": saved.name,
                "schedule_mode": "windows",
                "timezone": saved.timezone,
                "windows-editor": "1",
                "windows-row": ["0", "2"],
                "windows-0-days": list(range(7)),
                "windows-0-start": "03:00",
                "windows-0-end": "10:00",
                "windows-2-days": "4",
                "windows-2-start": "22:00",
                "windows-2-end": "06:00",
            },
        )
        self.assertRedirects(response, url)
        saved.refresh_from_db()
        self.assertEqual(saved.windows, windows)
        self.assertEqual(saved.timezone, "America/Los_Angeles")

    def test_continuous_keeps_previously_saved_ranges(self):
        window = {"days": [4], "start": "22:00", "end": "06:00"}
        saved = RunnerSchedule.objects.create(
            name="Night", schedule_mode="windows", windows=[window]
        )
        url = reverse("runner_schedule_edit", args=[saved.pk])
        response = self.client.post(
            url,
            {
                "name": saved.name,
                "schedule_mode": "continuous",
                "timezone": "UTC",
                "windows-editor": "1",
                "windows-row": "5",
                "windows-5-start": "01:00",
            },
        )
        self.assertRedirects(response, url)
        saved.refresh_from_db()
        self.assertEqual(saved.schedule_mode, "continuous")
        self.assertEqual(saved.windows, [window])

    def test_previously_saved_non_ascii_times_can_be_recovered(self):
        window = {"days": [4], "start": "02:00", "end": "06:02"}
        saved = RunnerSchedule.objects.create(
            name="Old times", schedule_mode="windows", windows=[window]
        )
        RunnerSchedule.objects.filter(pk=saved.pk).update(
            windows=[{**window, "start": "0٢:00", "end": "06:0٢"}]
        )
        url = reverse("runner_schedule_edit", args=[saved.pk])
        response = self.client.get(url)
        self.assertContains(response, 'name="windows-0-start" value="02:00"')
        self.assertContains(response, 'name="windows-0-end" value="06:02"')
        response = self.client.post(
            url,
            {
                "name": saved.name,
                "schedule_mode": "continuous",
                "timezone": "UTC",
                "windows-editor": "1",
            },
        )
        self.assertRedirects(response, url)
        saved.refresh_from_db()
        self.assertEqual(saved.schedule_mode, "continuous")
        self.assertEqual(saved.windows, [window])

    def test_editor_rejects_non_ascii_time_input(self):
        response = self.client.post(
            reverse("runner_schedule_add"),
            {
                "name": "Non-ASCII times",
                "schedule_mode": "windows",
                "timezone": "UTC",
                "windows-editor": "1",
                "windows-row": "0",
                "windows-0-days": "4",
                "windows-0-start": "0٢:00",
                "windows-0-end": "06:0٢",
            },
        )
        self.assertContains(response, "Enter a valid start time.")
        self.assertContains(response, "Enter a valid end time.")
        self.assertNotContains(response, "0٢:00")
        self.assertNotContains(response, "06:0٢")
        self.assertFalse(RunnerSchedule.objects.filter(name="Non-ASCII times").exists())

    def test_malformed_legacy_rows_render_with_correction_messages(self):
        response = self.client.post(
            reverse("runner_schedule_add"),
            {
                "name": "Malformed ranges",
                "schedule_mode": "windows",
                "timezone": "UTC",
                "windows": json.dumps(
                    [False, {"days": [4], "start": "0٢:00", "end": "24:00"}]
                ),
            },
        )
        self.assertContains(response, 'name="windows-0-start" value=""')
        self.assertContains(response, 'name="windows-1-start" value=""')
        self.assertContains(response, 'name="windows-1-end" value=""')
        self.assertContains(response, "Enter a start time.")
        self.assertContains(response, "Enter a valid start time.")
        self.assertContains(response, "Enter a valid end time.")
        self.assertFalse(
            RunnerSchedule.objects.filter(name="Malformed ranges").exists()
        )

    def test_legacy_surrogate_time_withholds_the_form(self):
        response = self.client.post(
            reverse("runner_schedule_add"),
            {
                "name": "Malformed Unicode",
                "schedule_mode": "windows",
                "timezone": "UTC",
                "windows": json.dumps(
                    [{"days": [4], "start": "03:00", "end": "\ud800"}]
                ),
            },
        )
        self.assertContains(response, "Selected credential redaction is unavailable")
        self.assertNotContains(response, "Save schedule")

    def test_time_range_errors_preserve_other_edits(self):
        response = self.client.post(
            reverse("runner_schedule_add"),
            {
                "name": "Edited schedule",
                "schedule_mode": "windows",
                "timezone": "America/Los_Angeles",
                "windows-editor": "1",
                "windows-row": ["0", "1"],
                "windows-0-end": "25:00",
                "windows-1-days": ["4", "5"],
                "windows-1-start": "22:00",
                "windows-1-end": "22:00",
            },
        )
        self.assertIn("windows", response.context["form"].errors)
        self.assertContains(response, "Select at least one day from Monday to Sunday.")
        self.assertContains(response, "Enter a start time.")
        self.assertContains(response, "Enter a valid end time.")
        self.assertContains(
            response, "Choose an end time different from the start time."
        )
        self.assertContains(response, 'name="windows-1-start" value="22:00"')
        self.assertContains(
            response, 'value="4" aria-label="Friday" data-range-day checked'
        )
        self.assertContains(
            response, 'value="5" aria-label="Saturday" data-range-day checked'
        )
        self.assertFalse(RunnerSchedule.objects.filter(name="Edited schedule").exists())

    def test_scheduled_mode_requires_at_least_one_range(self):
        response = self.client.post(
            reverse("runner_schedule_add"),
            {
                "name": "Empty",
                "schedule_mode": "windows",
                "timezone": "UTC",
                "windows-editor": "1",
            },
        )
        self.assertIn("windows", response.context["form"].errors)
        self.assertContains(response, "Add at least one time range.")
        self.assertFalse(RunnerSchedule.objects.filter(name="Empty").exists())

    def test_rejects_more_than_32_time_ranges(self):
        data = {
            "name": "Too many ranges",
            "schedule_mode": "windows",
            "timezone": "UTC",
            "windows-editor": "1",
            "windows-row": list(range(33)),
        }
        for key in data["windows-row"]:
            data[f"windows-{key}-days"] = "6"
            data[f"windows-{key}-start"] = "03:00"
            data[f"windows-{key}-end"] = "10:00"
        response = self.client.post(reverse("runner_schedule_add"), data)
        self.assertIn("windows", response.context["form"].errors)
        self.assertContains(response, "Keep at most 32 time ranges.")
        self.assertFalse(RunnerSchedule.objects.filter(name="Too many ranges").exists())

    def test_duplicate_row_ids_cannot_be_saved(self):
        response = self.client.post(
            reverse("runner_schedule_add"),
            {
                "name": "Duplicate rows",
                "schedule_mode": "windows",
                "timezone": "UTC",
                "windows-editor": "1",
                "windows-row": ["10", "10"],
                "windows-10-days": "4",
                "windows-10-start": "22:00",
                "windows-10-end": "06:00",
            },
        )
        self.assertContains(response, "A time range was submitted more than once.")
        self.assertFalse(RunnerSchedule.objects.filter(name="Duplicate rows").exists())

    def test_duplicate_schedule_name_is_rejected(self):
        RunnerSchedule.objects.create(name="Night")
        response = self.client.post(
            reverse("runner_schedule_add"),
            {
                "name": "Night",
                "schedule_mode": "continuous",
                "timezone": "UTC",
                "windows": "[]",
            },
        )
        self.assertIn("name", response.context["form"].errors)
        self.assertEqual(RunnerSchedule.objects.filter(name="Night").count(), 1)

    def test_assigned_schedule_cannot_be_deleted(self):
        selected = RunnerSchedule.objects.create(name="Assigned")
        RunnerSettings.objects.create(name="Second", schedule=selected)
        response = self.client.post(
            reverse("runner_schedule_delete", args=[selected.pk])
        )
        self.assertEqual(response.status_code, 409)
        self.assertTrue(RunnerSchedule.objects.filter(pk=selected.pk).exists())

    def test_unassigned_schedule_can_be_deleted(self):
        saved = RunnerSchedule.objects.create(name="Unused")
        response = self.client.post(reverse("runner_schedule_delete", args=[saved.pk]))
        self.assertRedirects(response, reverse("runner_schedule_list"))
        self.assertFalse(RunnerSchedule.objects.filter(pk=saved.pk).exists())

    def test_default_schedule_cannot_be_deleted(self):
        response = self.client.post(reverse("runner_schedule_delete", args=[1]))
        self.assertEqual(response.status_code, 409)

    def test_shared_schedule_edit_updates_all_assigned_identities(self):
        windows = [{"days": [0], "start": "22:00", "end": "06:00"}]
        shared = RunnerSchedule.objects.create(
            name="Shared", schedule_mode="windows", windows=windows
        )
        identities = []
        for name in ("first", "second"):
            identity = RunnerIdentity.objects.create(
                name=name, token_digest=token_digest(name)
            )
            RunnerSettings.objects.create(name=name, identity=identity, schedule=shared)
            identities.append(identity)
        unrelated = RunnerIdentity.objects.create(name="other", token_digest="c" * 64)
        RunnerSettings.objects.create(name="Other", identity=unrelated)
        before = [configuration_document(identity) for identity in identities]
        other_before = configuration_document(unrelated)
        now = datetime(2026, 11, 16, 20, tzinfo=timezone.utc)
        for document in before:
            self.assertIsNone(schedule(document["global"], now)[0])
        changed = [{"days": [0], "start": "19:00", "end": "21:00"}]
        response = self.client.post(
            reverse("runner_schedule_edit", args=[shared.pk]),
            {
                "name": shared.name,
                "schedule_mode": "windows",
                "timezone": "UTC",
                "windows-editor": "1",
                "windows-row": "0",
                "windows-0-days": "0",
                "windows-0-start": "19:00",
                "windows-0-end": "21:00",
            },
        )
        self.assertEqual(response.status_code, 302)
        for identity, original in zip(identities, before):
            current = configuration_document(identity)
            self.assertNotEqual(current["revision"], original["revision"])
            self.assertEqual(current["global"]["windows"], changed)
            self.assertIsNotNone(schedule(current["global"], now)[0])
        self.assertEqual(configuration_document(unrelated), other_before)


class SharedScheduleClaimTests(ConfiguredProjectTestCase):
    def test_schedule_edit_rejects_stale_claim_preflight(self):
        from .test_support import (
            approve_test_project,
            claim_hints,
            provision_controller,
        )

        self.runner = RunnerIdentity.objects.create(name="claim", token_digest="d" * 64)
        provision_controller(self)
        item = enqueue_item(project=self.project, title="Wait for current schedule")
        profile = RunnerSettings.objects.get(pk=1)
        profile.identity = self.runner
        profile.enabled = True
        profile.save(update_fields=["identity", "enabled"])
        approve_test_project(self.project, profile, publish_prs=True)
        original = claim_hints(self.runner)
        selected = RunnerSchedule.objects.get(pk=1)
        selected.timezone = "Europe/London"
        selected.save()
        with self.assertRaises(ValidationError):
            claim_run(
                runner=self.runner,
                run_id=uuid4(),
                **original,
            )
        item.refresh_from_db()
        self.assertEqual(item.status, "queued")


class SharedScheduleResetTests(TransactionTestCase):
    def test_default_schedule_can_be_recreated_after_a_database_reset(self):
        call_command("flush", interactive=False, verbosity=0)
        additional = RunnerSchedule.objects.create(name="After reset")
        self.assertGreater(additional.pk, 1)
        self.assertEqual(RunnerSchedule.objects.get(pk=1).name, "Always on")
