import io
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from deploy.docker import install_agents, install_geminicli


class InstallGeminiCLITests(unittest.TestCase):
    def test_archive_with_wrong_checksum_is_rejected_before_extraction(self):
        payload = io.BytesIO(b"unverified release bytes")
        with (
            patch.object(install_geminicli.platform, "machine", return_value="x86_64"),
            patch.object(
                install_agents.urllib.request, "urlopen", return_value=payload
            ),
            patch.object(install_agents.tarfile, "open") as open_archive,
        ):
            with self.assertRaisesRegex(RuntimeError, "archive checksum changed"):
                install_geminicli.install_geminicli()
            open_archive.assert_not_called()

    def test_only_qualification_image_builds_geminicli(self):
        dockerfile = Path(__file__).resolve().parents[2] / "Dockerfile"
        stages = re.split(r"(?m)^FROM ", dockerfile.read_text(encoding="utf-8"))[1:]
        installers = [
            stage.splitlines()[0].split(" AS ")[1]
            for stage in stages
            if "deploy.docker.install_geminicli install" in stage
        ]
        self.assertEqual(installers, ["geminicli-qualification"])
        self.assertFalse(
            any(
                stage.split()[0] == "geminicli-qualification"
                or "--from=geminicli-qualification" in stage
                for stage in stages
            )
        )
