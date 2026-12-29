from django.apps import AppConfig
from django.core.checks import Tags, Warning, register


class WorkQueueConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "work_queue"
    verbose_name = "Work queue"


@register(Tags.security)
def check_trial_scope(app_configs, **kwargs):
    from .trial_scope import current_trial_scope

    if current_trial_scope() == ():
        return [
            Warning(
                "Invalid VIBERR_TRIAL_SCOPE blocks work selection and launch.",
                hint="Use repository_id:issue_id,issue_id with distinct numeric issue IDs.",
                id="work_queue.W001",
            )
        ]
    return []
