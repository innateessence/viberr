"""Read-only diagnostics for current profile gates and queued workflows."""

from collections import defaultdict
from datetime import timedelta

from viberr_runner.gates import schedule
from viberr_runner.token_budgets import has_active_drain, valid_policy
from work_queue.models import QueueItem

from .configuration import shared_configuration
from .configuration_order import turn_order
from .followup_services import followup_wait_reason
from .gate_models import RunnerGateEvidence
from .plan_presentation import (
    GATE_WAIT_REASONS,
    WEEKLY_ONLY_RESERVE_WAIT,
    activity_usage_entries,
    budget_window_targets,
    eligible_queue_items,
    gate_account_key,
    gate_account_revisions,
    gate_timestamp,
    incomplete_codex_ready,
    latest_budget_observations,
    present_workspace_payload,
    queue_project_access,
    usage_entry_current,
    usage_observation_expired,
    weekly_only_reserve_conflict,
)
from .settings_models import RunnerSettings
from .shared_selection import PAGE_SIZE, eligible_pairs, item_workflow
from .task_routes import BUDGET_CONFLICT_WAIT, WORKFLOW_STAGES, workflow_stages

WORKFLOW_LIMIT = 12
WORKFLOW_LABELS = {
    "native": "Fix",
    "review": "Incoming PR review",
    "analysis": "Project analysis",
}
ACCOUNT_STAGES = {
    "implementation": "Fix connection",
    "review": "Review connection",
    "analysis": "Analysis connection",
}


def saved_profiles():
    return RunnerSettings.objects.select_related("identity", "schedule").order_by(
        "priority", "pk"
    )


def current_configurations(settings):
    identities = {
        profile.identity_id: profile.identity
        for profile in settings
        if profile.identity and profile.identity.enabled
    }
    return {
        pk: shared_configuration(identity, for_reports=True, read_only=True)
        for pk, identity in identities.items()
    }


def current_checkpoint(evidence, document, now):
    if evidence is None:
        return None
    data = evidence.report
    if (
        not isinstance(data, dict)
        or data.get("schema_version") not in {1, 2}
        or data.get("configuration_revision") != document["revision"]
        or data.get("checkpoint") != "claim"
        or data.get("run_id")
        or data.get("allowed") is True
    ):
        return None
    checked = gate_timestamp(data.get("checked_at"))
    next_check = gate_timestamp(data.get("next_check_at"))
    if checked is None or next_check is None or checked != evidence.checked_at:
        return None
    interval = timedelta(seconds=document["global"]["polling_interval_seconds"])
    return data if checked <= now < min(next_check, checked + interval) else None


def account_readings(evidence, configuration, profile, now, latest):
    if evidence is None or not isinstance(evidence.report, dict):
        return {}
    report = evidence.report
    if report.get("schema_version") not in {1, 2} or not report.get("checked_at"):
        return {}
    revisions = gate_account_revisions(configuration)
    readings = {}
    for entry in activity_usage_entries(report):
        reading = entry["reading"]
        key = gate_account_key(reading)
        modern = valid_policy(reading.get("token_budget"))
        if key not in revisions or (
            modern and entry["configuration_revision"] != profile["revision"]
        ):
            continue
        checked = gate_timestamp(entry.get("checked_at"))
        if checked is None or not checked <= min(now, evidence.checked_at):
            continue
        previous = readings.get(key)
        if previous and previous["checked"] >= checked:
            continue
        windows = reading.get("windows", [])
        resets = [
            reset
            for window in windows
            if window.get("status") == "reserve"
            and (reset := gate_timestamp(window.get("reset_at"))) is not None
            and reset > now
        ]
        expired = not usage_entry_current(entry, revisions, evidence.checked_at, now)
        for window in windows:
            observed = gate_timestamp(window.get("observed_at"))
            reset = gate_timestamp(window.get("reset_at"))
            expired |= (
                observed is None
                or observed > now
                or usage_observation_expired(observed, now, reset)
            )
        status = reading.get("status")
        if report["schema_version"] == 2 and incomplete_codex_ready(reading):
            status = "missing"
        targets = (
            budget_window_targets(reading, now, latest)
            if modern and not expired
            else []
        )
        if modern and len(targets) < len(reading.get("window_limits", {})):
            expired = True
        readings[key] = {
            "status": "stale" if expired else status,
            "reset": max(resets, default=None) if not expired else None,
            "checked": checked,
            "drain": not expired and has_active_drain(reading),
            "modern": modern,
            "next_target_change": min(
                (target["next_change"] for target in targets if target["blocked"]),
                default=None,
            ),
            "weekly_only_reserve_conflict": not expired
            and weekly_only_reserve_conflict(reading),
        }
    return readings


def _stage_wait(stage, account, readings):
    label = ACCOUNT_STAGES[stage]
    backend = account["backend"]
    if backend not in {"codex", "claude"}:
        return None
    if account.get("budget_conflict"):
        return {"kind": "configuration", "text": f"{label} · {BUDGET_CONFLICT_WAIT}"}
    if account["token_budget"] is None:
        return None
    reading = readings.get(gate_account_key(account), {})
    status = reading.get("status")
    if status == "ready":
        return None
    if reading.get("weekly_only_reserve_conflict"):
        return {
            "kind": "configuration",
            "text": f"{label} · {WEEKLY_ONLY_RESERVE_WAIT}",
        }
    if status == "reserve":
        if reading.get("modern"):
            return {
                "kind": "reserve",
                "text": f"{label} reached its subscription target.",
                "next_at": reading.get("next_target_change"),
                "time_label": "Next target check",
            }
        return {
            "kind": "reserve",
            "text": f"{label} reached its subscription reserve.",
            "next_at": reading.get("reset"),
            "time_label": "Reported reset",
        }
    if status == "stale":
        return {
            "kind": "stale",
            "text": f"{label} has a stale usage reading.",
            "usage_reported": True,
        }
    return {
        "kind": "missing_usage",
        "text": f"{label} needs a usable usage reading.",
        "usage_reported": bool(reading),
    }


def _workflow_wait(document, project, workflow, pairs, readings, eligible):
    if project is None:
        return {"kind": "access", "text": "Project access is missing for this profile."}
    primary = WORKFLOW_STAGES[workflow]
    errors = project["errors" if workflow == "native" else f"{workflow}_errors"]
    if any(
        error["code"] in {"disabled_route", "disabled_inheritance"} for error in errors
    ):
        return {"kind": "configuration", "text": "Task route is disabled."}
    stages = workflow_stages(project["effective"], workflow)
    if any(error["code"] == "budget_conflict" for error in errors) or (
        "review" in stages
        and any(
            error["code"] == "budget_conflict" for error in project["review_errors"]
        )
    ):
        return {"kind": "configuration", "text": BUDGET_CONFLICT_WAIT}
    for stage in stages:
        if not project["route_approved"][stage]:
            return {
                "kind": "access",
                "text": f"{ACCOUNT_STAGES[stage]} needs project access.",
            }
    if errors:
        return {
            "kind": "configuration",
            "text": "Task configuration or required checks need attention.",
        }
    if not project[f"{workflow}_dispatch_available"]:
        return {
            "kind": "configuration",
            "text": "Project workflow or publication approval is unavailable.",
        }
    pair = pairs.get(project["project_id"], {}).get(document["runner_configuration_id"])
    if pair is None:
        return {
            "kind": "access",
            "text": "A required connection needs verification or preflight.",
        }
    binding = {**project, "credential_references": document["credentials"]}
    if not any(
        not item.followup or not followup_wait_reason(item, binding)
        for item in eligible
    ):
        return {
            "kind": "item",
            "text": "No claimable item confirmed for this profile in the sample.",
        }
    for stage, account in zip(stages, pair[1], strict=True):
        wait = _stage_wait(stage, account, readings)
        if wait:
            return {**wait, "item_matches_profile": True}
    drains = [
        readings[gate_account_key(account)]
        for account in pair[1]
        if readings.get(gate_account_key(account), {}).get("drain")
    ]
    if drains:
        text = (
            "Saved usage is in a subscription drain for this workflow."
            if any(reading["modern"] for reading in drains)
            else "Saved usage is in weekly drain for this workflow."
        )
        return {
            "kind": "drain",
            "item_matches_profile": True,
            "text": text,
        }
    return {
        "kind": "unknown",
        "item_matches_profile": True,
        "text": f"No saved {ACCOUNT_STAGES[primary].lower()} wait. A claim requires fresh runner checks.",
    }


def _workflow_waits(document, readings, queued, eligible):
    projects = {entry["project_id"]: entry for entry in document["projects"]}
    pairs = eligible_pairs([document])
    waits = []
    for (project_id, workflow), project in queued.items():
        wait = (
            {"kind": "observe", "text": "Project is in Observe mode."}
            if project.mode == "observe"
            else _workflow_wait(
                document,
                projects.get(project_id),
                workflow,
                pairs[workflow],
                readings,
                eligible.get((project_id, workflow), ()),
            )
        )
        waits.append(
            {
                **wait,
                "project_id": project_id,
                "project": project.name,
                "workflow": WORKFLOW_LABELS[workflow],
            }
        )
    return waits


def _profile_row(
    profile,
    priority,
    document,
    configuration,
    evidence,
    readings,
    queued,
    eligible,
    now,
):
    row = {
        "pk": profile.pk,
        "name": profile.name,
        "priority": priority,
        "tasks_per_turn": profile.tasks_per_turn,
    }
    if not profile.enabled:
        return {**row, "kind": "disabled", "text": "Disabled"}
    if profile.paused:
        return {**row, "kind": "paused", "text": "Paused"}
    if not profile.identity or not profile.identity.enabled:
        return {
            **row,
            "kind": "access",
            "text": "Runner enrollment is missing or disabled.",
        }
    if document is None:
        return {
            **row,
            "kind": "configuration",
            "text": "Schedule or runner configuration needs attention.",
        }
    row["waits"] = (
        _workflow_waits(document, readings, queued, eligible) if queued else []
    )

    profiles = configuration["profiles"]
    limits = {
        entry["runner_configuration_id"]: entry["global"]["tasks_per_turn"]
        for entry in profiles
    }
    enabled = {
        entry["runner_configuration_id"]
        for entry in profiles
        if entry["global"]["enabled"] and not entry["global"]["paused"]
    }
    order = [
        pk for pk in turn_order(limits, profile.identity.ordinary_turn) if pk in enabled
    ]
    if profile.pk in order:
        row["turn_position"] = order.index(profile.pk) + 1
    interval, boundary = schedule(document["global"], now)
    if interval is None:
        return {
            **row,
            "kind": "schedule",
            "text": "Outside the processing schedule.",
            "global_wait": True,
            "next_at": boundary,
            "time_label": "Schedule opens",
        }
    if not queued:
        return {**row, "kind": "idle", "text": "No queued work"}

    checkpoint = current_checkpoint(evidence, document, now)
    if checkpoint:
        global_waits = {
            "release_disabled",
            "capacity",
            "reconciliation_required",
            "resume_owned_run_first",
        }
        unscoped = global_waits.copy()
        if checkpoint["schema_version"] == 1:
            global_waits.update({"outside_window", "paused"})
            global_waits.update(
                reason
                for reason in checkpoint.get("reasons", ())
                if reason.startswith("usage_")
            )
        reasons = global_waits.intersection(checkpoint.get("reasons", ()))
        for codes, text in GATE_WAIT_REASONS:
            if reasons.intersection(codes):
                return {
                    **row,
                    "kind": "schedule" if "outside_window" in reasons else "checkpoint",
                    "text": text,
                    "global_wait": bool(unscoped.intersection(codes))
                    or "outside_window" in reasons,
                    "next_at": gate_timestamp(
                        checkpoint.get(
                            "next_boundary"
                            if "outside_window" in reasons
                            else "next_check_at"
                        )
                    ),
                    "time_label": (
                        "Schedule opens"
                        if "outside_window" in reasons
                        else "Report recheck by"
                    ),
                }

    return {**row, "kind": "tasks", "text": "Queued workflow waits"}


def current_profiles(dispatch):
    return [
        row for row in dispatch["profiles"] if row["kind"] not in {"disabled", "paused"}
    ]


def _queued_sample(configurations):
    items = list(
        QueueItem.objects.filter(status=QueueItem.Status.QUEUED)
        .select_related("project")
        .order_by("pk")[: PAGE_SIZE + 1]
    )
    queued = {}
    eligible = defaultdict(list)
    if not items:
        return queued, eligible, False
    documents = (
        document for group in configurations.values() for document in group["profiles"]
    )
    followups = {}
    projects = queue_project_access(
        documents=documents, followup_configurations=followups
    )
    sample = items[:PAGE_SIZE]
    claimable = set(
        eligible_queue_items(
            projects,
            followup_configurations=followups,
            item_ids=[item.pk for item in sample],
        ).values_list("pk", flat=True)
    )
    for item in sample:
        key = item.project_id, item_workflow(item)
        queued[key] = item.project
        if item.pk in claimable:
            eligible[key].append(item)
    truncated = len(items) > PAGE_SIZE or len(queued) > WORKFLOW_LIMIT
    return dict(list(queued.items())[:WORKFLOW_LIMIT]), eligible, truncated


def dispatch_overview(
    now, *, settings=None, configurations=None, evidence=None, run=None
):
    if settings is None:
        settings = list(saved_profiles())
    if configurations is None:
        configurations = current_configurations(settings)
    if evidence is None:
        evidence = RunnerGateEvidence.objects.filter(runner_id__in=configurations)
    by_identity = {entry.runner_id: entry for entry in evidence}
    queued, eligible, truncated = (
        _queued_sample(configurations) if settings else ({}, {}, False)
    )
    groups = {
        pk: {
            profile["runner_configuration_id"]: profile
            for profile in shared["profiles"]
        }
        for pk, shared in configurations.items()
    }
    samples = []
    for pk, configuration in configurations.items():
        report = by_identity.get(pk)
        if report and report.report.get("checked_at"):
            revisions = gate_account_revisions(configuration)
            samples.extend(
                entry["reading"]
                for entry in activity_usage_entries(report.report)
                if usage_entry_current(entry, revisions, report.checked_at, now)
            )
    latest = latest_budget_observations(samples, now)
    readings = {
        profile["runner_configuration_id"]: account_readings(
            by_identity.get(pk), configuration, profile, now, latest
        )
        for pk, configuration in configurations.items()
        for profile in configuration["profiles"]
    }
    rows = [
        _profile_row(
            profile,
            priority,
            groups.get(profile.identity_id, {}).get(profile.pk),
            configurations.get(profile.identity_id),
            by_identity.get(profile.identity_id),
            readings.get(profile.pk, {}),
            queued,
            eligible,
            now,
        )
        for priority, profile in enumerate(settings, 1)
    ]
    confirmed = any(
        wait.get("item_matches_profile")
        for row in rows
        for wait in row.get("waits", ())
    )
    names = [
        [row["name"], [entry["project"] for entry in row.get("waits", ())]]
        for row in rows
    ]
    if names:
        safe, _ = present_workspace_payload(names, run=run)
        for index, row in enumerate(rows):
            row["name"] = (
                safe[index][0] if safe is not None else f"Profile #{row['pk']}"
            )
            for offset, entry in enumerate(row.get("waits", ())):
                entry["project"] = (
                    safe[index][1][offset]
                    if safe is not None
                    else f"Project #{entry['project_id']}"
                )
    return {
        "profiles": rows,
        "workflows_truncated": truncated,
        "workflow_limit": WORKFLOW_LIMIT,
        "item_eligibility": True if confirmed else None if truncated else False,
    }
