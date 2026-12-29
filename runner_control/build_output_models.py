import uuid

from django.db import models
from django.db.models.functions import Length

from viberr_executor.build_outputs import MAX_BUILD_OUTPUT_BYTES


class RunBuildOutput(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    run = models.ForeignKey(
        "runner_control.Run", on_delete=models.PROTECT, related_name="build_outputs"
    )
    validation = models.ForeignKey(
        "runner_control.RunEvidence", on_delete=models.PROTECT
    )
    operation_id = models.UUIDField()
    path = models.CharField(max_length=512)
    tested_commit = models.CharField(max_length=64)
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    expires_at = models.DateTimeField(db_index=True)
    content = models.BinaryField(max_length=MAX_BUILD_OUTPUT_BYTES)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["run", "path"], name="runner_build_output_path"
            ),
            models.CheckConstraint(
                condition=models.Q(
                    size__gt=0, size__lte=MAX_BUILD_OUTPUT_BYTES, size=Length("content")
                ),
                name="runner_build_output_size",
            ),
        ]
