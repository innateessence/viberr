from copy import deepcopy

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.utils import timezone

from viberr_app.managers import ActiveManager
from viberr_executor.validation_profile import (
    AUTOMATIC_PROFILE_ID,
    PROFILE_ID,
    STDLIB_PROFILE_ID,
)
from viberr_runner.reference_docs import (
    ReferenceError,
    validate_catalog,
    validate_documentation_scopes,
)

from .validators import normalize_fork_url, normalize_repository_url, validate_branch

MAX_OPEN_PRS = 32767
DOCUMENTATION_FIELDS = {"documentation_urls", "documentation_scopes"}


class ProjectMode(models.TextChoices):
    OBSERVE = "observe", "Observe"
    PRIVATE = "private", "Private"
    CONTRIBUTE = "contribute", "Contribute"


class ValidationChecks(models.TextChoices):
    AUTOMATIC = AUTOMATIC_PROFILE_ID, "Automatic"
    VIBERR = PROFILE_ID, "Viberr"
    STDLIB = STDLIB_PROFILE_ID, "Python 3.12 unittest"
    UNSUPPORTED = "unsupported", "No supported checks"

    @classmethod
    def from_policy(cls, profile_id):
        if profile_id == "vibearr-python312-v1":
            return cls.VIBERR
        return cls(profile_id) if profile_id in cls.values else cls.UNSUPPORTED


class Project(models.Model):
    objects = ActiveManager()
    all_objects = models.Manager()
    deleted_at = models.DateTimeField(
        null=True, blank=True, editable=False, db_index=True
    )
    name = models.CharField(max_length=200)
    repository_url = models.URLField(max_length=500)
    fork_url = models.URLField(max_length=500, blank=True, default="")
    base_branch = models.CharField(
        max_length=200, blank=True, validators=[validate_branch]
    )
    monitored = models.BooleanField(default=False)
    mode = models.CharField(
        max_length=10, choices=ProjectMode.choices, default=ProjectMode.OBSERVE
    )
    fix_issues = models.BooleanField(default=False)
    require_independent_review = models.BooleanField(default=True)
    publish_prs = models.BooleanField(default=False)
    review_prs = models.BooleanField(default=False)
    publish_reviews = models.BooleanField(default=False)
    analyze_project = models.BooleanField(default=False)
    file_issues = models.BooleanField(default=False)
    runner_approvals = models.JSONField(default=dict, blank=True, editable=False)
    documentation_urls = models.JSONField(default=list, blank=True)
    documentation_scopes = models.JSONField(default=list, blank=True)
    build_outputs = models.JSONField(default=list, blank=True)
    documentation_access_version = models.PositiveBigIntegerField(
        default=0, editable=False
    )
    access_version = models.PositiveBigIntegerField(default=0, editable=False)
    pr_access_version = models.PositiveBigIntegerField(default=0, editable=False)
    # An empty value preserves the original runner-specific execution policy.
    validation_profile = models.CharField(
        max_length=100, choices=ValidationChecks.choices, blank=True, default=""
    )
    max_open_prs = models.PositiveSmallIntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(MAX_OPEN_PRS)]
    )
    github_repository_id = models.PositiveBigIntegerField(
        null=True, blank=True, editable=False
    )
    github_owner_id = models.PositiveBigIntegerField(
        null=True, blank=True, editable=False
    )
    github_default_branch = models.CharField(max_length=200, blank=True, editable=False)
    github_authority_version = models.PositiveBigIntegerField(default=0, editable=False)
    github_fork_repository_id = models.PositiveBigIntegerField(
        null=True, blank=True, editable=False
    )
    github_fork_owner_id = models.PositiveBigIntegerField(
        null=True, blank=True, editable=False
    )
    github_fork_authority_version = models.PositiveBigIntegerField(
        default=0, editable=False
    )
    permitted_author_ids = models.JSONField(default=list, blank=True)
    enabled_at = models.DateTimeField(null=True, blank=True, editable=False)
    backfill_issues = models.BooleanField(default=False)
    sync_attempt_at = models.DateTimeField(null=True, blank=True, editable=False)
    sync_success_at = models.DateTimeField(null=True, blank=True, editable=False)
    sync_not_before = models.DateTimeField(null=True, blank=True, editable=False)
    sync_lock_token = models.UUIDField(null=True, blank=True, editable=False)
    sync_lock_until = models.DateTimeField(null=True, blank=True, editable=False)
    sync_etags = models.JSONField(default=dict, blank=True, editable=False)
    sync_error = models.CharField(max_length=300, blank=True, editable=False)
    sync_review_failed = models.BooleanField(default=False, editable=False)
    sync_analysis_failed = models.BooleanField(default=False, editable=False)
    sync_analysis_not_before = models.DateTimeField(
        null=True, blank=True, editable=False
    )
    credential = models.ForeignKey(
        "credentials.Credential", on_delete=models.PROTECT, null=True, blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "pk"]
        base_manager_name = "all_objects"
        default_manager_name = "objects"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(max_open_prs__gte=1, max_open_prs__lte=MAX_OPEN_PRS),
                name="projects_project_max_open_prs_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(publish_prs=False) | models.Q(fix_issues=True),
                name="projects_publication_requires_fixes",
            ),
            models.CheckConstraint(
                condition=models.Q(publish_reviews=False) | models.Q(review_prs=True),
                name="projects_publication_requires_reviews",
            ),
            models.CheckConstraint(
                condition=models.Q(file_issues=False) | models.Q(analyze_project=True),
                name="projects_filing_requires_analysis",
            ),
        ]

    _workflow_fields = ("monitored", "fix_issues", "review_prs", "analyze_project")
    _publication_fields = ("publish_prs", "publish_reviews", "file_issues")
    _access_fields = (
        "mode",
        "runner_approvals",
        "documentation_urls",
        "documentation_scopes",
        "require_independent_review",
        *_publication_fields,
    )
    _settings_fields = (
        *_workflow_fields,
        *_access_fields,
        "validation_profile",
        "build_outputs",
        "max_open_prs",
    )

    @property
    def issue_monitoring_enabled(self):
        return self.monitored and self.fix_issues

    @property
    def review_monitoring_enabled(self):
        return self.monitored and self.review_prs

    @property
    def analysis_monitoring_enabled(self):
        return self.monitored and self.analyze_project

    @property
    def sync_enabled(self):
        return (
            self.issue_monitoring_enabled
            or self.review_monitoring_enabled
            or self.analysis_monitoring_enabled
        )

    def _remember_settings_fields(self, fields):
        loaded = getattr(self, "_loaded_settings", {})
        for field in self._settings_fields:
            if fields is None or field in fields:
                value = getattr(self, field)
                loaded[field] = (
                    deepcopy(value) if isinstance(value, (dict, list)) else value
                )
        self._loaded_settings = loaded

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        if "repository_url" in field_names:
            instance._loaded_repository_url = instance.repository_url
        if "fork_url" in field_names:
            instance._loaded_fork_url = instance.fork_url
        instance._remember_settings_fields(field_names)
        return instance

    def refresh_from_db(self, using=None, fields=None):
        super().refresh_from_db(using=using, fields=fields)
        if fields is None or "repository_url" in fields:
            self._loaded_repository_url = self.repository_url
        if fields is None or "fork_url" in fields:
            self._loaded_fork_url = self.fork_url
        self._remember_settings_fields(fields)

    def clean(self):
        super().clean()
        from credentials.models import Credential
        from viberr_executor.build_outputs import BuildOutputError, parse_build_outputs
        from .access import validate_approvals

        validate_approvals(self.runner_approvals)
        try:
            validate_catalog(self.documentation_urls)
        except ReferenceError as exc:
            raise ValidationError({"documentation_urls": str(exc)}) from None
        try:
            validate_documentation_scopes(self.documentation_scopes)
        except ReferenceError as exc:
            raise ValidationError({"documentation_scopes": str(exc)}) from None
        try:
            parse_build_outputs(self.build_outputs)
        except BuildOutputError:
            raise ValidationError(
                {"build_outputs": "Enter up to three distinct supported package paths."}
            ) from None

        if (
            self.credential_id
            and not Credential.objects.filter(pk=self.credential_id).exists()
        ):
            raise ValidationError({"credential": "Select an available credential."})
        if not self.name or not self.name.strip():
            raise ValidationError({"name": "Enter a project name."})
        self.name = self.name.strip()
        self.repository_url = normalize_repository_url(self.repository_url)
        self.fork_url = normalize_fork_url(self.fork_url)
        if self.fork_url.casefold() == self.repository_url.casefold():
            raise ValidationError(
                {"fork_url": "Choose a fork of the upstream repository."}
            )
        previous = Project.objects.filter(pk=self.pk).first()
        if (
            previous
            and previous.github_repository_id
            and previous.repository_url != self.repository_url
            and self.repository_url != getattr(self, "_loaded_repository_url", None)
        ):
            raise ValidationError(
                {
                    "repository_url": "A synchronized repository is identified by GitHub ID. Create another project to select a different repository."
                }
            )
        if not isinstance(self.permitted_author_ids, list) or any(
            type(value) is not int or not 0 < value < 2**63
            for value in self.permitted_author_ids
        ):
            raise ValidationError(
                {
                    "permitted_author_ids": "Enter a JSON list of positive GitHub user IDs."
                }
            )

    def _save_fork_settings(self, previous, fields):
        if previous is None:
            self.github_fork_repository_id = self.github_fork_owner_id = None
            self.github_fork_authority_version = 0
            return fields
        loaded = getattr(self, "_loaded_fork_url", None)
        if (
            (fields is not None and "fork_url" not in fields)
            or (fields is None and loaded is None)
            or self.fork_url == loaded
        ):
            self.fork_url = previous.fork_url
            return fields
        url = normalize_fork_url(self.fork_url)
        if url.casefold() == previous.fork_url.casefold() or (
            loaded is not None and url.casefold() == loaded.casefold()
        ):
            self.fork_url = previous.fork_url
            return fields
        self.fork_url = url
        self.github_fork_repository_id = self.github_fork_owner_id = None
        self.github_fork_authority_version = previous.github_fork_authority_version + 1
        if fields is not None:
            return fields | {
                "github_fork_repository_id",
                "github_fork_owner_id",
                "github_fork_authority_version",
            }
        return None

    def save(self, *args, touch_updated_at=False, **kwargs):
        from runner_control.settings_models import RunnerSettings
        from .access import approval_recipients

        fields = kwargs.get("update_fields")
        if fields is not None:
            fields = frozenset(fields)
        with transaction.atomic():
            RunnerSettings.objects.get_or_create(pk=1)
            RunnerSettings.objects.select_for_update().get(pk=1)
            previous = (
                Project.all_objects.select_for_update().filter(pk=self.pk).first()
            )
            if previous and previous.deleted_at:
                raise ValidationError("This project was deleted.")
            if previous:
                unchanged_url = self.repository_url == getattr(
                    self, "_loaded_repository_url", None
                )
                if unchanged_url or (
                    fields is not None and "repository_url" not in fields
                ):
                    self.repository_url = previous.repository_url
                if fields is None:
                    for field, loaded in getattr(self, "_loaded_settings", {}).items():
                        if getattr(self, field) == loaded:
                            setattr(self, field, getattr(previous, field))
                else:
                    for field in (*self._workflow_fields, *self._access_fields):
                        if field not in fields:
                            setattr(self, field, getattr(previous, field))
                for field in self._meta.concrete_fields:
                    managed = field.name.startswith(
                        ("github_", "sync_")
                    ) or field.name in {"enabled_at", "created_at"}
                    if managed:
                        setattr(self, field.name, getattr(previous, field.name))
                if (
                    previous.github_repository_id
                    and previous.repository_url
                    != normalize_repository_url(self.repository_url)
                ):
                    raise ValidationError(
                        {
                            "repository_url": "A synchronized repository is identified by GitHub ID. Create another project to select a different repository."
                        }
                    )
            fields = self._save_fork_settings(previous, fields)
            contribute = self.mode == ProjectMode.CONTRIBUTE
            self.publish_prs = contribute and self.fix_issues and self.publish_prs
            self.publish_reviews = (
                contribute and self.review_prs and self.publish_reviews
            )
            self.file_issues = contribute and self.analyze_project and self.file_issues
            self.access_version = previous.access_version if previous else 0
            self.pr_access_version = previous.pr_access_version if previous else 0
            self.documentation_access_version = (
                previous.documentation_access_version if previous else 0
            )
            preserved_checks = (
                previous is not None
                and bool(self.validation_profile)
                and self.validation_profile == previous.validation_profile
                and self.validation_profile not in ValidationChecks.values
            )
            self.full_clean(
                exclude={"validation_profile"} if preserved_checks else None
            )
            if previous:
                changed_access = {
                    field
                    for field in (*self._access_fields, *self._workflow_fields)
                    if getattr(self, field) != getattr(previous, field)
                }
                if (
                    (self.mode == ProjectMode.OBSERVE)
                    != (previous.mode == ProjectMode.OBSERVE)
                    or self.repository_url != previous.repository_url
                    or approval_recipients(self.runner_approvals)
                    != approval_recipients(previous.runner_approvals)
                ):
                    self.access_version += 1
                    changed_access.add("access_version")
                if (
                    "publish_prs" in changed_access
                    or "runner_approvals" in changed_access
                    or self.fork_url != previous.fork_url
                ):
                    self.pr_access_version += 1
                    changed_access.add("pr_access_version")
                if DOCUMENTATION_FIELDS & changed_access:
                    self.documentation_access_version += 1
                    changed_access.add("documentation_access_version")
                if fields is not None and changed_access:
                    fields |= changed_access | {"updated_at"}
            if self.issue_monitoring_enabled and not self.enabled_at:
                self.enabled_at = timezone.now()
                if fields is not None:
                    fields |= {"enabled_at"}
            analysis_changed = (
                previous is not None
                and (self.analyze_project or previous.analyze_project)
                and any(
                    (fields is None or field in fields)
                    and getattr(self, field) != getattr(previous, field)
                    for field in (
                        "analyze_project",
                        "monitored",
                        "base_branch",
                        "validation_profile",
                    )
                )
            )
            if analysis_changed:
                self.sync_analysis_failed = True
                if fields is not None:
                    fields |= {"sync_analysis_failed"}
            if previous and (
                analysis_changed
                or any(
                    getattr(self, field) != getattr(previous, field)
                    for field in self._workflow_fields
                )
            ):
                self.sync_lock_token = self.sync_lock_until = None
                if fields is not None:
                    # A pause followed by a resume also invalidates pre-lease observations.
                    fields |= {
                        "sync_lock_token",
                        "sync_lock_until",
                        "updated_at",
                    }
            if (
                previous is not None
                and not touch_updated_at
                and self.documentation_access_version
                != previous.documentation_access_version
                and not any(
                    getattr(self, field.attname) != getattr(previous, field.attname)
                    for field in self._meta.concrete_fields
                    if field.name
                    not in {
                        *DOCUMENTATION_FIELDS,
                        "documentation_access_version",
                        "updated_at",
                    }
                    and (
                        fields is None
                        or field.name in fields
                        or field.attname in fields
                    )
                )
            ):
                # Feedback and filing pin the timestamp for changes to their own authority.
                fields = DOCUMENTATION_FIELDS | {"documentation_access_version"}
                self.updated_at = previous.updated_at
            if fields is not None:
                kwargs["update_fields"] = fields
            result = super().save(*args, **kwargs)
            if analysis_changed:
                from work_queue.services import cancel_analysis_run

                cancel_analysis_run(self, "Project analysis configuration changed.")
            self._loaded_repository_url = self.repository_url
            self._loaded_fork_url = self.fork_url
            self._remember_settings_fields(fields)
            return result

    def __str__(self):
        return f"{self.name} (#{self.pk})"
