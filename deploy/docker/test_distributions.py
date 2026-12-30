import hashlib
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
import venv

BUILD_TOOLS = importlib.util.find_spec("setuptools") and importlib.util.find_spec(
    "wheel"
)


@unittest.skipUnless(
    BUILD_TOOLS, "Artifact tests run in the CI distribution-check environment"
)
class DistributionArtifactTests(unittest.TestCase):
    def executor_wheel(self, root):
        source = Path(__file__).resolve().parents[2] / "viberr_executor"
        archives, wheels = root / "executor-archives", root / "executor-wheels"
        archives.mkdir()
        command = "from setuptools.build_meta import build_sdist; import sys; build_sdist(sys.argv[1])"
        self.run_command([sys.executable, "-c", command, str(archives)], source)
        archive = next(archives.glob("*.tar.gz"))
        self.run_command(
            [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                "--no-build-isolation",
                "--no-deps",
                "--no-index",
                str(archive),
                "--wheel-dir",
                str(wheels),
            ],
            root,
        )
        return next(wheels.glob("*.whl"))

    def run_command(self, arguments, directory, *, timeout=120):
        environment = dict(os.environ)
        environment.pop("PYTHONPATH", None)
        result = subprocess.run(
            arguments,
            cwd=directory,
            env=environment,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_canonical_runner_sdist_installs_without_checkout(self):
        source = Path(__file__).resolve().parents[2] / "viberr_runner"
        configuration = source / "pyproject.toml"
        self.assertTrue(configuration.is_file(), "The runner build root is required.")
        before = hashlib.sha256(configuration.read_bytes()).digest()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archives = root / "archives"
            archives.mkdir()
            command = "from setuptools.build_meta import build_sdist; import sys; build_sdist(sys.argv[1])"
            self.run_command([sys.executable, "-c", command, str(archives)], source)
            archive = next(archives.glob("*.tar.gz"))
            with tarfile.open(archive) as source_archive:
                names = source_archive.getnames()
                archived_configuration = next(
                    name for name in names if name.endswith("/pyproject.toml")
                )
                stream = source_archive.extractfile(archived_configuration)
                self.assertIsNotNone(stream)
                content = stream.read().decode() if stream else ""
                self.assertNotIn('"../viberr_runner"', content)
            wheels = root / "wheels"
            arguments = [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                "--no-build-isolation",
                "--no-deps",
                "--no-index",
            ]
            self.run_command(
                arguments + [str(archive), "--wheel-dir", str(wheels)], root
            )
            wheel = next(wheels.glob("*.whl"))
            environment = root / "environment"
            venv.EnvBuilder(with_pip=True).create(environment)
            executable = environment / "bin" / "python"
            self.run_command(
                [
                    str(executable),
                    "-m",
                    "pip",
                    "install",
                    "--no-index",
                    "--no-deps",
                    str(wheel),
                ],
                root,
            )
            check = "import importlib,importlib.metadata,importlib.util,sys; "
            check += 'importlib.import_module("viberr_runner.client"); '
            check += 'assert "django" not in sys.modules; '
            check += 'assert importlib.util.find_spec("viberr") is None; '
            check += 'assert "viberr-cli" not in {item.metadata["Name"] for item in importlib.metadata.distributions()}; '
            check += 'assert importlib.util.find_spec("nq") is None; '
            check += 'assert importlib.util.find_spec("coding_runner") is None'
            self.run_command([str(executable), "-I", "-c", check], root)
            self.assertFalse((environment / "bin" / "viberr").exists())
            self.run_command(
                [str(environment / "bin" / "viberr-runner"), "--help"], root
            )
            self.check_installed_native_client(executable, root)
        self.assertEqual(hashlib.sha256(configuration.read_bytes()).digest(), before)

    def check_installed_native_client(self, executable, root):
        source = Path(__file__).resolve().parents[2] / "viberr_runner" / "acceptance"
        expected = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in source.glob("test_*.py")
        }
        self.assertTrue(
            expected, "The runner's portable acceptance checks must be included."
        )
        inventory = "import hashlib,pathlib,viberr_runner; "
        inventory += f"expected = {expected!r}; "
        inventory += (
            "source = pathlib.Path(viberr_runner.__file__).parent / 'acceptance'; "
        )
        inventory += "actual = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in source.glob('test_*.py')}; "
        inventory += "assert actual == expected, 'Installed acceptance checks differ from the source distribution'"
        self.run_command([str(executable), "-I", "-c", inventory], root)
        missing = """
import importlib.metadata, importlib.util
from viberr_runner.native_runtime import runtime_diagnostics
from viberr_runner.policy import default_execution_policy
import viberr_runner.native_contract
assert importlib.util.find_spec('viberr_executor') is None
assert viberr_runner.native_contract.status_document(sequence=1, stage='waiting')['sequence'] == 1
requirements = importlib.metadata.requires('viberr-runner') or []
assert any('viberr-executor' in value and 'native-runtime' in value for value in requirements)
result = runtime_diagnostics(default_execution_policy())
assert result['runtime_ready'] is False and 'viberr-executor' in result['reason']
"""
        self.run_command([str(executable), "-I", "-c", missing], root)
        # Each invocation runs the entire installed portable suite, including Git acceptance.
        verify = [str(executable), "-I", "-m", "viberr_runner.verify"]
        self.run_command(verify, root, timeout=300)
        wheel = self.executor_wheel(root)
        self.run_command(
            [
                str(executable),
                "-m",
                "pip",
                "install",
                "--no-index",
                "--no-deps",
                str(wheel),
            ],
            root,
        )
        configured = """
import importlib, os, pathlib, sys
import viberr_executor.client
from viberr_runner.native_runtime import runtime_diagnostics
from viberr_runner.policy import default_execution_policy
assert pathlib.Path(viberr_executor.client.__file__).is_relative_to(sys.prefix)
os.environ.pop('VIBERR_EXECUTOR_URL', None)
os.environ.pop('VIBERR_EXECUTOR_TOKEN_FILE', None)
result = runtime_diagnostics(default_execution_policy())
assert result['runtime_ready'] is False and result['native_agent_ready'] is False
assert 'Set VIBERR_EXECUTOR_URL and VIBERR_EXECUTOR_TOKEN_FILE' in result['reason']
assert 'django' not in sys.modules
"""
        self.run_command([str(executable), "-I", "-c", configured], root)
        self.run_command([*verify, "--parallel"], root, timeout=300)

    def test_executor_sdist_installs_client_and_required_resources(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wheel = self.executor_wheel(root)
            environment = root / "environment"
            venv.EnvBuilder(with_pip=True).create(environment)
            executable = environment / "bin" / "python"
            self.run_command(
                [
                    str(executable),
                    "-m",
                    "pip",
                    "install",
                    "--no-index",
                    "--no-deps",
                    str(wheel),
                ],
                root,
            )
            check = """
import importlib.metadata, importlib.util, pathlib, sys
import viberr_executor, viberr_executor.client, viberr_executor.compact_worker
root = pathlib.Path(viberr_executor.__file__).parent
assert root.is_relative_to(sys.prefix)
assert importlib.util.find_spec('viberr') is None
assert importlib.util.find_spec('viberr_runner') is None
assert 'viberr-cli' not in {item.metadata['Name'] for item in importlib.metadata.distributions()}
for name in ('Worker.Dockerfile', 'compact_worker.py', 'slot_processes.py', 'slot_child.py', 'slot_probe.py', 'secret_material.py'):
    assert (root / name).is_file(), name
assert (root / 'npm_resolve.cjs').is_file()
for name in ('validation-requirements.txt', 'validation_black.toml', 'validation_ruff.toml', 'validation_mypy.ini'):
    assert (root / name).is_file(), name
for name in ('tool_release.lock', 'tool_maven.lock'):
    assert (root / name).is_file(), name
from viberr_executor.tool_resolution import catalog_digest, reviewed_packages
assert len(catalog_digest()) == 64 and reviewed_packages()
from viberr_executor.validation_profile import CHECK_IDS, ValidationProfile
profile = ValidationProfile('sha256:' + 'a' * 64, 'sha256:' + 'b' * 64, 'c' * 64)
assert profile.data()['required_checks'] == list(CHECK_IDS)
assert ValidationProfile.parse(profile.data()) == profile
assert 'django' not in sys.modules
"""
            self.run_command([str(executable), "-I", "-c", check], root)
            self.assertFalse((environment / "bin" / "viberr").exists())
            self.run_command(
                [str(environment / "bin" / "viberr-worker"), "--help"], root
            )
