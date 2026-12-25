"""Immutable CLI and validation recipes installed in the dedicated worker."""

from .contracts import Profile
from .validation_profile import STDLIB_PROFILE_ID, ValidationProfile
from .worker_resources import worker_limits


VERSIONS = {"codex": "0.169.0", "claude": "2.1.118", "opencode": "1.19.5"}
MODEL_HOSTS = (
    "chatgpt.com",
    "auth.openai.com",
    "api.anthropic.com",
    "claude.ai",
    "platform.claude.com",
)
ARGV = ("/usr/local/bin/python", "-I", "-m", "viberr_executor.native_task")


def profiles(image, requirements_digest):
    validation = ValidationProfile(image, image, requirements_digest)
    agent = Profile(
        "native-default",
        1,
        image,
        "agent",
        ARGV,
        worker_limits(),
        MODEL_HOSTS,
        "VIBERR_NATIVE_CONNECTION",
        image,
    )
    return [
        agent,
        validation.setup_profile(),
        *validation.executor_profiles(),
        *validation.for_recipe(STDLIB_PROFILE_ID).executor_profiles(),
    ], validation
