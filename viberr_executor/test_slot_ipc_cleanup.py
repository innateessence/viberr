import unittest
from unittest.mock import Mock, patch

from .slot_ipc_cleanup import main
from .worker import NATIVE_APP_UID


class SlotIPCCleanupTests(unittest.TestCase):
    def test_cleanup_selects_task_owned_and_task_created_objects(self):
        objects = (
            ("shmid", "shmctl"),
            ("semid", "semctl"),
            ("msqid", "msgctl"),
        )
        libc = Mock()
        for _, call in objects:
            getattr(libc, call).return_value = 0
        entries = [
            f"{key} uid cuid\n12 2000 {NATIVE_APP_UID}\n13 {NATIVE_APP_UID} 2000\n14 2000 2001\n"
            for key, _ in objects
        ]
        with (
            patch("sys.argv", ["slot_ipc_cleanup", str(NATIVE_APP_UID)]),
            patch("os.setgroups"),
            patch("os.setgid"),
            patch("os.setuid") as setuid,
            patch("ctypes.CDLL", return_value=libc),
            patch("pathlib.Path.read_text", side_effect=entries),
        ):
            main()
        setuid.assert_called_once_with(NATIVE_APP_UID)
        for _, call in objects:
            self.assertEqual(
                [args.args[0] for args in getattr(libc, call).call_args_list], [12, 13]
            )
