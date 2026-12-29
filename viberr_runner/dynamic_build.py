"""Prepare supplied build plans through the worker's authenticated slot API."""

from viberr_executor.contracts import (
    Manifest,
    Profile,
    Rejected,
    canonical,
    digest,
    sha256,
)
from viberr_executor.dynamic_build import (
    SETUP_PROFILE_ID,
    VALIDATION_PROFILE_ID,
    check_context,
    context_document,
    profiles,
)


class DynamicBuild:
    def __init__(self, client):
        self.client = client

    def prepare_setup(self, run_id, source, plan, *, operation_id, deadline):
        return self._prepare(
            SETUP_PROFILE_ID, run_id, source, plan, operation_id, deadline
        )

    def prepare_validation(
        self, run_id, source, plan, *, setup_operation_id, operation_id, deadline
    ):
        return self._prepare(
            VALIDATION_PROFILE_ID,
            run_id,
            source,
            plan,
            operation_id,
            deadline,
            setup_operation_id,
        )

    def _prepare(
        self,
        profile_id,
        run_id,
        source,
        plan,
        operation_id,
        deadline,
        setup_operation_id=None,
    ):
        capability = self.client.capabilities()
        if (
            capability.get("runtime") != "compact-worker-v1"
            or capability.get("qualified") is not True
        ):
            raise Rejected(
                "Qualify the compact worker boot before preparing a build plan."
            )
        binding = sha256(capability.get("binding_digest"))
        registered = next(
            (
                entry
                for entry in capability["profiles"]
                if entry["profile_id"] == profile_id
            ),
            None,
        )
        if registered is None:
            raise Rejected(
                "The compact worker image does not provide the dynamic build profile."
            )
        profile_digest = registered["profile_digest"]
        profile = Profile.parse(
            {key: value for key, value in registered.items() if key != "profile_digest"}
        )
        if (
            profile not in profiles(capability["image_digest"], profile.limits)
            or profile.digest != profile_digest
        ):
            raise Rejected(
                "The registered dynamic build profile differs from the supplied worker image."
            )
        document = context_document(plan, binding, setup_operation_id)
        check_context(document, profile, binding)
        context = canonical(document)
        manifest = {
            "schema_version": 1,
            "run_id": run_id,
            "operation_id": operation_id,
            "profile_id": profile_id,
            "profile_digest": profile_digest,
            "source_digest": digest(source),
            "context_digest": digest(context),
            "phase": profile.phase,
            "limits": profile.data()["limits"],
            "deadline": deadline,
            "network_hosts": list(profile.network_hosts),
        }
        Manifest.parse(manifest, profile)
        self.client.upload("source", source)
        self.client.upload("context", context)
        return self.client.prepare(manifest)
