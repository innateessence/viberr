import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_slug
from django.core.exceptions import ValidationError
from django.db import transaction

from runner_control.auth import token_digest
from runner_control.deletion import lock_configuration, require_profile_settled
from runner_control.models import Run, RunnerController, RunnerIdentity
from runner_control.settings_models import RunnerSettings


class Command(BaseCommand):
    help = "Provision, rotate, or disable an infrastructure runner identity."

    def add_arguments(self, parser):
        parser.add_argument("name")
        parser.add_argument("--token-env", default="VIBEARR_RUNNER_API_TOKEN")
        action = parser.add_mutually_exclusive_group()
        action.add_argument("--disable", action="store_true")
        action.add_argument("--assign-profile", type=int, metavar="ID")

    def handle(self, *args, **options):
        name = options["name"]
        try:
            validate_slug(name)
        except ValidationError:
            raise CommandError("Use a slug for the runner name.") from None
        if not name or len(name) > 100:
            raise CommandError("Use a runner name of 1 to 100 characters.")
        with transaction.atomic():
            RunnerController.objects.select_for_update().get_or_create(pk=1)
            if options["assign_profile"] is not None:
                if options["disable"]:
                    raise CommandError(
                        "Choose either profile assignment or identity disablement."
                    )
                self.assign_profile(name, options["assign_profile"])
                return
            if options["disable"]:
                RunnerIdentity.objects.filter(name=name).update(enabled=False)
                self.stdout.write("Runner identity disabled.")
                return
            token_name = options["token_env"]
            token = os.environ.get(token_name, "")
            if len(token) < 32 or any(character.isspace() for character in token):
                raise CommandError(
                    "Set the token environment variable to at least 32 characters without whitespace."
                )
            if token == settings.VIBEARR_API_TOKEN:
                raise CommandError("Use a separate token from VIBEARR_API_TOKEN.")
            digest = token_digest(token)
            if (
                RunnerIdentity.objects.filter(token_digest=digest)
                .exclude(name=name)
                .exists()
            ):
                raise CommandError("This token is already assigned to another runner.")
            RunnerIdentity.objects.update_or_create(
                name=name, defaults={"token_digest": digest, "enabled": True}
            )
        self.stdout.write("Runner identity provisioned; token value was not stored.")

    def assign_profile(self, name, profile_id):
        if not 0 < profile_id < 2**63:
            raise CommandError("Choose a positive profile ID.")
        identities = list(
            RunnerIdentity.objects.select_for_update().filter(enabled=True)[:2]
        )
        if (
            len(identities) != 1
            or identities[0].name != name
            or not identities[0].controller_digest
        ):
            raise CommandError(
                "Choose the sole enabled identity enrolled by its Docker supervisor."
            )
        lock_configuration()
        if Run.objects.filter(state=Run.State.ACTIVE).exists():
            raise CommandError(
                "Stop and reconcile active work before changing profile assignment."
            )
        profile = (
            RunnerSettings.objects.select_for_update()
            .filter(pk=profile_id, enabled=False)
            .first()
        )
        if profile is None:
            raise CommandError("Choose an existing disabled code runner profile.")
        try:
            require_profile_settled(profile.pk)
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from None
        identity = identities[0]
        if profile.identity_id != identity.pk:
            profile.identity = identity
            profile.save(update_fields=["identity"])
            identity.ordinary_turn = {}
            identity.drain_turn = {}
            identity.save(update_fields=["ordinary_turn", "drain_turn"])
        self.stdout.write(
            "Disabled profile assigned. Confirm affected project access before enabling it."
        )
