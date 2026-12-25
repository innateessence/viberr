from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from .compact_profiles import profiles
from .compact_qualification import require_memory_headroom
from .contracts import Limits, Rejected
from .slot_safety import resource_ceilings
from .worker_resources import MEMORY_SETTING, MIB, memory_bytes, worker_limits


class WorkerResourceTests(unittest.TestCase):
    def test_registered_profiles_use_the_operator_ceiling(self):
        for value, memory in ((None, 8192), ("32g", 32768)):
            environment = {MEMORY_SETTING: value} if value else {}
            with (
                self.subTest(value=value),
                patch.dict("os.environ", environment, clear=True),
            ):
                registered, validation = profiles("sha256:" + "a" * 64, "b" * 64)
                self.assertEqual(worker_limits(), Limits(2, memory, 128, 2048))
                self.assertTrue(
                    all(profile.limits == worker_limits() for profile in registered)
                )
                self.assertEqual(validation.setup_profile().limits, worker_limits())

    def test_rejects_invalid_unlimited_and_unusable_worker_sizes(self):
        for value in ("", "max", "0", "-1", "1g", "32.5g", "500g", "8388609"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                memory_bytes(value)

    def test_cgroup_observation_checks_memory_and_swap_for_each_trusted_slot(self):
        with (
            TemporaryDirectory() as directory,
            patch("viberr_executor.slot_safety.CGROUP", Path(directory)),
        ):
            root = Path(directory)
            (root / "cpu.max").write_text("200000 100000\n")
            (root / "pids.max").write_text("128\n")
            (root / "memory.swap.max").write_text("0\n")
            for memory, workspace in ((2048, 1024), (8192, 2048), (32768, 2048)):
                with self.subTest(memory=memory):
                    (root / "memory.max").write_text(str(memory * MIB) + "\n")
                    limits = Limits(2, memory, 128, workspace)
                    self.assertEqual(
                        resource_ceilings(limits)["memory_max"], str(memory * MIB)
                    )
            with self.assertRaisesRegex(RuntimeError, "ceilings differ"):
                resource_ceilings(Limits(2, 8192, 128, 2048))
            (root / "memory.swap.max").write_text("max\n")
            with self.assertRaisesRegex(RuntimeError, "ceilings differ"):
                resource_ceilings(Limits(2, 32768, 128, 2048))

    def test_pressure_requires_available_host_ram_beyond_worker_ceiling(self):
        for available, expect_failure in ((33, False), (32, True), (8, True)):
            with (
                self.subTest(available=available),
                patch.object(
                    Path,
                    "read_text",
                    return_value=f"MemAvailable: {available * MIB} kB\n",
                ),
            ):
                if expect_failure:
                    with self.assertRaisesRegex(Rejected, "available host RAM"):
                        require_memory_headroom(32 * 1024 * MIB)
                else:
                    require_memory_headroom(32 * 1024 * MIB)
