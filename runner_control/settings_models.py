from django.core.exceptions import ValidationError
from django.core.management.color import no_style
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import connection, models, transaction

from viberr_runner.policy import default_execution_policy

from .validators import (
    BACKENDS,
    validate_commands,
    validate_backend_model,
    validate_overrides,
    validate_timezone,
    validate_windows,
    validate_execution_policy,
)


class RunnerSchedule(models.Model):
    name = models.CharField(max_length=100, unique=True)
    schedule_mode = models.CharField(
        max_length=12,
        choices=[("continuous", "Continuous"), ("windows", "Weekday windows")],
        default="continuous",
    )
    timezone = models.CharField(
        max_length=100, default="UTC", validators=[validate_timezone]
    )
    windows = models.JSONField(default=list, blank=True, validators=[validate_windows])

    class Meta:
        ordering = ["name", "pk"]

    def clean(self):
        super().clean()
        try:
            validate_windows(self.windows)
        except ValidationError as exc:
            raise ValidationError({"windows": exc.messages}) from None
        if self.schedule_mode == "windows" and not self.windows:
            raise ValidationError({"windows": "Add at least one processing window."})

    def save(self, *args, **kwargs):
        with transaction.atomic():
            list(
                RunnerSettings.objects.select_for_update()
                .filter(pk=1)
                .values_list("pk", flat=True)
            )
            if (
                not self._state.adding
                and not RunnerSchedule.objects.filter(pk=self.pk).exists()
            ):
                raise ValidationError("This schedule was deleted.")
            if self.pk is None:
                ensure_default_schedule()
            self.full_clean()
            return super().save(*args, **kwargs)

    def __str__(self):
        return self.name


def ensure_default_schedule():
    with transaction.atomic():
        saved, created = RunnerSchedule.objects.get_or_create(
            pk=1, defaults={"name": "Always on"}
        )
        if created:
            with connection.cursor() as cursor:
                for statement in connection.ops.sequence_reset_sql(
                    no_style(), [RunnerSchedule]
                ):
                    cursor.execute(statement)
        return saved


class TokenBudget(models.Model):
    name = models.CharField(max_length=100, unique=True)
    weekly_remaining_percent = models.PositiveSmallIntegerField(
        default=40, validators=[MaxValueValidator(100)]
    )
    five_hour_remaining_percent = models.PositiveSmallIntegerField(
        default=0, validators=[MaxValueValidator(100)]
    )
    drain_at_hours = models.PositiveSmallIntegerField(
        default=24, validators=[MaxValueValidator(167)]
    )
    drain_remaining_percent = models.PositiveSmallIntegerField(
        default=5, validators=[MaxValueValidator(100)]
    )

    class Meta:
        ordering = ["name", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(drain_at_hours=0)
                | models.Q(
                    drain_remaining_percent__lte=models.F("weekly_remaining_percent")
                ),
                name="token_budget_drain_target_within_weekly_reserve",
            )
        ]

    def clean(self):
        if (
            self.drain_at_hours
            and isinstance(self.drain_remaining_percent, int)
            and isinstance(self.weekly_remaining_percent, int)
            and self.drain_remaining_percent > self.weekly_remaining_percent
        ):
            raise ValidationError(
                {
                    "drain_remaining_percent": "Enter a target at or below the weekly reserve."
                }
            )

    def save(self, *args, **kwargs):
        with transaction.atomic():
            list(RunnerSettings.objects.select_for_update().filter(pk=1))
            self.full_clean()
            return super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class RunnerSettings(models.Model):
    class RouteMode(models.TextChoices):
        DISABLED = "disabled", "Disabled"
        INHERIT = "inherit", "Use fixes connection"
        EXPLICIT = "explicit", "Choose a connection"

    id = models.BigAutoField(primary_key=True)
    name = models.CharField(max_length=100, default="Default runner")
    identity = models.ForeignKey(
        "runner_control.RunnerIdentity",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="configuration",
    )
    priority = models.PositiveIntegerField(default=2147483647, editable=False)
    enabled = models.BooleanField(default=False)
    paused = models.BooleanField(default=False)
    schedule = models.ForeignKey(
        RunnerSchedule, on_delete=models.PROTECT, default=1, related_name="runners"
    )
    execution_policy = models.JSONField(
        default=default_execution_policy, validators=[validate_execution_policy]
    )
    polling_interval_seconds = models.PositiveIntegerField(
        default=60, validators=[MinValueValidator(1), MaxValueValidator(86400)]
    )
    tasks_per_turn = models.PositiveIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1)]
    )
    task_timeout_seconds = models.PositiveIntegerField(
        default=7200, validators=[MinValueValidator(1)]
    )
    implementation_timeout_seconds = models.PositiveIntegerField(
        default=3600, validators=[MinValueValidator(1)]
    )
    validation_timeout_seconds = models.PositiveIntegerField(
        default=1800, validators=[MinValueValidator(1)]
    )
    implementation_enabled = models.BooleanField(default=True)
    implementation_backend = models.CharField(
        max_length=30,
        choices=[(backend, backend.title()) for backend in BACKENDS],
        blank=True,
    )
    implementation_model = models.CharField(max_length=200, blank=True)
    review_mode = models.CharField(
        max_length=8, choices=RouteMode.choices, default=RouteMode.INHERIT
    )
    review_model = models.CharField(max_length=200, blank=True)
    analysis_mode = models.CharField(
        max_length=8, choices=RouteMode.choices, default=RouteMode.INHERIT
    )
    analysis_model = models.CharField(max_length=200, blank=True)
    implementation_instructions = models.TextField(blank=True, max_length=20000)
    implementation_credential = models.ForeignKey(
        "credentials.Credential",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="implementation_runner_settings",
    )
    review_credential = models.ForeignKey(
        "credentials.Credential",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_runner_settings",
    )
    analysis_credential = models.ForeignKey(
        "credentials.Credential",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="analysis_runner_settings",
    )
    issue_credential = models.ForeignKey(
        "credentials.Credential",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="issue_runner_settings",
        limit_choices_to={"provider": "github", "kind": "token"},
    )
    repository_credential = models.ForeignKey(
        "credentials.Credential",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="repository_runner_settings",
        limit_choices_to={"provider": "github", "kind": "token"},
    )
    setup_commands = models.JSONField(
        default=list, blank=True, validators=[validate_commands]
    )
    validation_commands = models.JSONField(
        default=list, blank=True, validators=[validate_commands]
    )
    workspace_retention_days = models.PositiveIntegerField(
        default=14, validators=[MinValueValidator(1)]
    )
    plan_retention_days = models.PositiveIntegerField(
        default=90, validators=[MinValueValidator(1)]
    )
    log_retention_days = models.PositiveIntegerField(
        default=30, validators=[MinValueValidator(1)]
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(tasks_per_turn__isnull=True)
                | models.Q(tasks_per_turn__gt=0),
                name="runner_tasks_per_turn_positive",
            ),
        ]

    def clean(self):
        super().clean()
        from credentials.models import Credential
        from projects.access import ACCOUNT_KINDS

        for field in (
            "implementation_credential",
            "review_credential",
            "analysis_credential",
            "issue_credential",
            "repository_credential",
        ):
            reference = getattr(self, f"{field}_id")
            if reference and not Credential.objects.filter(pk=reference).exists():
                raise ValidationError({field: "Select an available credential."})
        for field, validator in (
            ("execution_policy", validate_execution_policy),
            ("setup_commands", validate_commands),
            ("validation_commands", validate_commands),
        ):
            value = getattr(self, field)
            # Django skips field validators for empty JSON values.
            if value not in self._meta.get_field(field).empty_values:
                continue
            try:
                validator(value)
            except ValidationError as exc:
                raise ValidationError({field: exc.messages}) from None
        route_errors = {}
        backends = {"implementation": self.implementation_backend}
        for stage in ("review", "analysis"):
            mode = getattr(self, f"{stage}_mode")
            if mode == self.RouteMode.DISABLED:
                continue
            if mode == self.RouteMode.INHERIT:
                if not self.implementation_enabled:
                    route_errors[f"{stage}_mode"] = (
                        "Enable fixes or choose a connection."
                    )
                backends[stage] = self.implementation_backend
                continue
            credential = getattr(self, f"{stage}_credential")
            if (
                not credential
                or ACCOUNT_KINDS.get(credential.provider) != credential.kind
            ):
                route_errors[f"{stage}_credential"] = (
                    "Select a supported model connection."
                )
            else:
                backends[stage] = credential.provider
            if not getattr(self, f"{stage}_model"):
                route_errors[f"{stage}_model"] = "Select a model for this connection."
        for stage, backend in backends.items():
            field = f"{stage}_model"
            try:
                validate_backend_model(backend, getattr(self, field))
            except ValidationError as exc:
                route_errors[field] = exc.messages
        if route_errors:
            raise ValidationError(route_errors)
        for field in (
            "implementation_timeout_seconds",
            "validation_timeout_seconds",
        ):
            if getattr(self, field) > self.task_timeout_seconds:
                raise ValidationError(
                    {field: "Stage timeout cannot exceed the task timeout."}
                )
        for field in ("issue_credential", "repository_credential"):
            credential = getattr(self, field)
            if credential and (
                credential.provider != "github" or credential.kind != "token"
            ):
                raise ValidationError({field: "Select a GitHub token credential."})

    def save(self, *args, **kwargs):
        with transaction.atomic():
            list(RunnerSettings.objects.select_for_update().filter(pk=1))
            previous_days = (
                RunnerSettings.objects.filter(pk=self.pk)
                .values_list("plan_retention_days", flat=True)
                .first()
            )
            if not self._state.adding and previous_days is None:
                raise ValidationError("This code runner was deleted.")
            if self.schedule_id == 1:
                ensure_default_schedule()
            self.full_clean()
            seed = self.pk == 1 and self._state.adding
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                update_fields = kwargs["update_fields"] = frozenset(update_fields)
            saved = super().save(*args, **kwargs)
            if (
                previous_days is not None
                and previous_days != self.plan_retention_days
                and (update_fields is None or "plan_retention_days" in update_fields)
            ):
                from .retention import cap_build_output_expiry, expire_retained_fixes

                retention_days = min(previous_days, self.plan_retention_days)
                expire_retained_fixes(self.pk, retention_days)
                cap_build_output_expiry(self.pk, retention_days)
            if seed:
                with connection.cursor() as cursor:
                    for statement in connection.ops.sequence_reset_sql(
                        no_style(), [RunnerSettings]
                    ):
                        cursor.execute(statement)
            return saved

    def __str__(self):
        return self.name or "Default runner"


class ProjectRunnerSettings(models.Model):
    project = models.OneToOneField(
        "projects.Project", on_delete=models.CASCADE, related_name="runner_settings"
    )
    overrides = models.JSONField(
        default=dict, blank=True, validators=[validate_overrides]
    )

    def clean(self):
        super().clean()
        if self.overrides not in self._meta.get_field("overrides").empty_values:
            return
        try:
            validate_overrides(self.overrides)
        except ValidationError as exc:
            raise ValidationError({"overrides": exc.messages}) from None

    def save(self, *args, **kwargs):
        self.full_clean()
        with transaction.atomic():
            list(RunnerSettings.objects.select_for_update().filter(pk=1))
            from projects.models import Project

            if not Project.objects.filter(pk=self.project_id).exists():
                raise ValidationError("This project was deleted.")
            return super().save(*args, **kwargs)
