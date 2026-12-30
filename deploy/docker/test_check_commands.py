from pathlib import Path
from runpy import run_path
import shlex
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch


class CommandFailureTests(unittest.TestCase):
    def section(self, filename, start, end):
        source = Path(__file__).with_name(filename).read_text()
        return source[source.index(start) : source.index(end, source.index(start))]

    def run_shell(self, script):
        return subprocess.run(
            ["bash", "-c", "set -euo pipefail\n" + script],
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_failed_target_listing_stops_before_inspection(self):
        function = self.section("checks.sh", "qualify_worker() {", "observe_phase() {")
        stub = "compose() { printf '%064d\\n' 1 2 3; return 17; }; docker() { echo INSPECTED; return 97; };\n"
        result = self.run_shell(stub + function + "\nqualify_worker\n")
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertNotIn("INSPECTED", result.stdout)
        self.assertIn("stage=select status=17", result.stderr)

    def test_failed_target_inspection_records_exact_status(self):
        function = self.section("checks.sh", "qualify_worker() {", "observe_phase() {")
        stub = """
VIBERR_TOOLS_IMAGE=unused
compose() { printf '%064d\\n' 1 2 3; }
docker() { if [[ $1 == inspect ]]; then return 23; fi; cat >/dev/null; echo '{}'; }
"""
        result = self.run_shell(stub + function + "\nqualify_worker\n")
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertIn("stage=inspect-targets status=23", result.stderr)
        self.assertNotIn("stage=qualify-cli", result.stderr)

    def qualification_cli(self, status):
        function = self.section("checks.sh", "qualify_worker() {", "observe_phase() {")
        stub = """
VIBERR_TOOLS_IMAGE=unused
compose() {
  if [[ $1 == ps ]]; then printf '%064d\\n' 1 2 3; return; fi
  [[ $* == *' runner python -I -m viberr_executor.compact_worker qualify' ]] || return 98
  if ((CLI_STATUS == 0)); then echo '{"passed":true}'; fi
  return "$CLI_STATUS"
}
docker() { if [[ $1 == inspect ]]; then echo '[]'; return; fi; cat >/dev/null; echo '{}'; }
"""
        return self.run_shell(
            "CLI_STATUS=" + str(status) + "\n" + stub + function + "\nqualify_worker\n"
        )

    def test_killed_qualification_cli_records_and_preserves_137(self):
        result = self.qualification_cli(137)
        self.assertEqual(result.returncode, 137, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("stage=qualify-cli status=137", result.stderr)

    def test_qualification_diagnostics_leave_success_json_on_stdout(self):
        result = self.qualification_cli(0)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '{"passed":true}\n')
        self.assertIn("stage=qualify-cli status=0", result.stderr)

    def failed_cleanup(self, original_status, extra_stub=""):
        function = self.section("checks.sh", "cleanup() {", "trap cleanup EXIT")
        stub = """
project=probe
compose() { return 1; }; restored() { return 1; }
export_volume() { return 1; }; docker() { return 1; }
failure_state() { echo '{"oom_killed":false}'; }
"""
        with TemporaryDirectory() as directory:
            root = Path(directory)
            script = (
                "output="
                + shlex.quote(str(root))
                + "\nscratch="
                + shlex.quote(str(root / "scratch"))
                + "\n"
                + stub
                + extra_stub
                + function
                + "\ntrap cleanup EXIT\nexit "
                + str(original_status)
            )
            result = self.run_shell(script)
            evidence = (root / "exit-status.json").read_text()
        return result, evidence

    def test_cleanup_failure_preserves_original_137(self):
        result, evidence = self.failed_cleanup(137)
        self.assertEqual(result.returncode, 137, result.stderr)
        self.assertIn("Docker checks failed during setup (exit 137)", result.stderr)
        self.assertEqual(
            evidence, '{"original_status":137,"cleanup_status":1,"final_status":137}\n'
        )

    def test_cleanup_failure_fails_an_otherwise_successful_run(self):
        result, evidence = self.failed_cleanup(0)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(
            evidence, '{"original_status":0,"cleanup_status":1,"final_status":1}\n'
        )

    def test_scratch_removal_failure_preserves_original_137(self):
        result, evidence = self.failed_cleanup(137, "rm() { return 31; };\n")
        self.assertEqual(result.returncode, 137, result.stderr)
        self.assertIn('"original_status":137', evidence)

    def test_status_write_failure_preserves_original_137(self):
        result, evidence = self.failed_cleanup(137, "printf() { return 32; };\n")
        self.assertEqual(result.returncode, 137, result.stderr)
        self.assertEqual(evidence, "")

    def test_status_write_failure_fails_an_otherwise_successful_run(self):
        stub = "printf() { return 32; }; export_volume() { :; }; compose() { :; }; restored() { :; };\n"
        result, evidence = self.failed_cleanup(0, stub)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(evidence, "")

    def test_rehearsal_cleanup_removes_only_the_recorded_browser_container(self):
        stub = """
mode=trial-rehearsal
mkdir "$scratch"
printf -v owned '%064d' 1
printf '%s' "$owned" > "$scratch/rehearsal-waiting.cid"
printf 'unrelated-container' > "$scratch/rehearsal-history.cid"
removed=''
docker() {
  if [[ $* == "container inspect $owned" ]]; then return 0; fi
  if [[ $1 == rm ]]; then removed+="$3"; return 0; fi
  return 1
}
compose() {
  if [[ $1 == down ]]; then [[ $removed == "$owned" ]]; fi
}
restored() { :; }
export_volume() { :; }
"""
        result, evidence = self.failed_cleanup(0, stub)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            evidence, '{"original_status":0,"cleanup_status":0,"final_status":0}\n'
        )

    def test_failed_phase_listing_does_not_write_count_proof(self):
        function = self.section("checks.sh", "observe_phase() {", "export_volume() {")
        stub = "project=probe; docker() { printf '%064d\\n' 1 2 3 4; return 24; };\n"
        with TemporaryDirectory() as directory:
            result = self.run_shell(
                "output="
                + directory
                + "\n"
                + stub
                + function
                + "\nobserve_phase startup\n"
            )
            self.assertFalse((Path(directory) / "phase-counts.jsonl").exists())
        self.assertEqual(result.returncode, 24, result.stderr)

    def trial_builds(
        self,
        *,
        qualification_status=0,
        archive_status=0,
        transfer_status=0,
        driver_status=0,
        intake_status=0,
        setup_status=0,
    ):
        function = self.section(
            "checks.sh", "qualify_trial_worker() {", "create_rehearsal_browser() {"
        )
        stub = """
VIBERR_TOOLS_IMAGE=exported-tools
VIBERR_ENVIRONMENT_INTAKE_SECOND_VERSION=3.19.3
docker() {
  [[ $* == *'--network none --read-only --cap-drop ALL'* ]]
  [[ $* == *'--entrypoint tar exported-tools -C /app/deploy/docker/trial_builds -cf - .' ]]
  tar -C "$scratch/source/deploy/docker/trial_builds" -cf - .
  return "$ARCHIVE_STATUS"
}
compose() {
  if [[ $* == *'tar --no-same-owner -xf - -C /tmp/trial-builds' ]]; then
    printf '%s\n' "$*" >> "$output/trace"
    tar -tf -
    return "$TRANSFER_STATUS"
  fi
  if [[ $* == *'python -I - /tmp/trial-builds'* ]]; then
    [[ $* == *'--user 10001:10001 -e VIBERR_DISPOSABLE_ACCEPTANCE=1 runner'* ]]
    case "$(cat)" in
      'trusted acceptance input')
        [[ $* == *'python -I - /tmp/trial-builds' ]]
        echo 'driver diagnostics' >&2
        if ((DRIVER_STATUS == 0)); then echo '{"passed":true}'; fi
        return "$DRIVER_STATUS"
        ;;
      'trusted environment intake input')
        [[ $* == *'python -I - /tmp/trial-builds 3.19.2 3.19.3' ]]
        echo 'environment intake diagnostics' >&2
        if ((INTAKE_STATUS == 0)); then echo '{"cases":6}'; fi
        return "$INTAKE_STATUS"
        ;;
      *) return 98 ;;
    esac
  fi
  if [[ $* == *'VIBERR_MEDIATION_URL=http://127.0.0.1:8792 runner python -I -' ]]; then
    [[ $* == *'--user 10001:10001 -e VIBERR_DISPOSABLE_ACCEPTANCE=1'* ]]
    [[ $(cat) == 'trusted project setup input' ]]
    echo 'project setup diagnostics' >&2
    if ((SETUP_STATUS == 0)); then echo '{"state":"passed"}'; fi
    return "$SETUP_STATUS"
  fi
  printf '%s\n' "$*" >> "$output/trace"
}
start_runtime() { :; }
qualify_worker() { return "$QUALIFICATION_STATUS"; }
observe_phase() { printf '%s\n' "$1" >> "$output/trace"; }
"""
        with TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root / "source/deploy/docker/trial_builds"
            fixture.mkdir(parents=True)
            (fixture / "acceptance.py").write_text("trusted acceptance input")
            (fixture / "environment_intake_runner.py").write_text(
                "trusted environment intake input"
            )
            (fixture / "project_setup_probe.py").write_text(
                "trusted project setup input"
            )
            result = self.run_shell(
                f"scratch={shlex.quote(directory)}\noutput=$scratch\n"
                f"QUALIFICATION_STATUS={qualification_status}\nARCHIVE_STATUS={archive_status}\n"
                f"TRANSFER_STATUS={transfer_status}\nDRIVER_STATUS={driver_status}\n"
                f"INTAKE_STATUS={intake_status}\nSETUP_STATUS={setup_status}\n"
                + stub
                + function
                + "\nrun_trial_builds\n"
            )
            evidence = {
                path.name: path.read_text() for path in root.iterdir() if path.is_file()
            }
        return result, evidence

    def test_trial_builds_require_worker_qualification_before_copying_fixtures(self):
        result, evidence = self.trial_builds(qualification_status=41)
        self.assertEqual(result.returncode, 41, result.stderr)
        self.assertNotIn("/tmp/trial-builds", evidence["trace"])
        self.assertNotIn("trial-builds.json", evidence)

    def test_trial_builds_stop_before_driver_when_fixture_transfer_fails(self):
        for command in ("archive_status", "transfer_status"):
            with self.subTest(command=command):
                result, evidence = self.trial_builds(**{command: 43})
                self.assertEqual(result.returncode, 43, result.stderr)
                self.assertNotIn("trial-builds.json", evidence)

    def test_trial_builds_preserve_driver_failure_and_keep_diagnostics_separate(self):
        result, evidence = self.trial_builds(driver_status=42)
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertEqual(evidence["trial-builds.json"], "")
        self.assertEqual(evidence["trial-builds.log"], "driver diagnostics\n")
        self.assertNotIn("environment-intake.json", evidence)
        self.assertNotIn("\ntrial-builds\n", evidence["trace"])

    def test_trial_builds_preserve_project_setup_failure_and_prior_reports(self):
        result, evidence = self.trial_builds(setup_status=46)
        self.assertEqual(result.returncode, 46, result.stderr)
        self.assertEqual(evidence["trial-builds.json"], '{"passed":true}\n')
        self.assertEqual(evidence["environment-intake.json"], '{"cases":6}\n')
        self.assertEqual(evidence["project-setup.json"], "")
        self.assertEqual(evidence["project-setup.log"], "project setup diagnostics\n")
        self.assertNotIn("\ntrial-builds\n", evidence["trace"])

    def test_trial_builds_preserve_intake_driver_failure_and_the_first_report(self):
        result, evidence = self.trial_builds(intake_status=45)
        self.assertEqual(result.returncode, 45, result.stderr)
        self.assertEqual(evidence["trial-builds.json"], '{"passed":true}\n')
        self.assertEqual(evidence["trial-builds.log"], "driver diagnostics\n")
        self.assertEqual(evidence["environment-intake.json"], "")
        self.assertEqual(
            evidence["environment-intake.log"], "environment intake diagnostics\n"
        )
        self.assertNotIn("\ntrial-builds\n", evidence["trace"])

    def test_trial_builds_report_clean_json_and_the_exported_fixture_stream(self):
        result, evidence = self.trial_builds()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(evidence["trial-builds.json"], '{"passed":true}\n')
        self.assertEqual(evidence["trial-builds.log"], "driver diagnostics\n")
        self.assertEqual(evidence["environment-intake.json"], '{"cases":6}\n')
        self.assertEqual(evidence["project-setup.json"], '{"state":"passed"}\n')
        self.assertEqual(evidence["project-setup.log"], "project setup diagnostics\n")
        self.assertEqual(
            evidence["environment-intake.log"], "environment intake diagnostics\n"
        )
        self.assertIn("./acceptance.py\n", evidence["trial-builds-input.log"])
        self.assertIn("./project_setup_probe.py\n", evidence["trial-builds-input.log"])
        self.assertIn(
            "./environment_intake_runner.py\n", evidence["trial-builds-input.log"]
        )
        self.assertIn("exec -T --user 10001:10001 runner sh -ec", evidence["trace"])
        self.assertIn("\ntrial-builds\n", evidence["trace"])

    def test_trial_rehearsal_requires_current_qualified_roles_before_copying(self):
        function = self.section(
            "checks.sh", "run_trial_rehearsal() {", "export_volume() {"
        )
        stub = """
qualify_trial_worker() { printf 'boundary\n' >> "$output/trace"; }
compose() {
  [[ $* == 'exec -T worker python -I -m viberr_executor.compact_worker qualify-roles' ]]
  printf 'roles\n' >> "$output/trace"
  return 44
}
observe_phase() { printf 'observe\n' >> "$output/trace"; }
copy_trial_fixture() { printf 'copy\n' >> "$output/trace"; }
"""
        with TemporaryDirectory() as directory:
            root = Path(directory)
            result = self.run_shell(
                f"recipe={shlex.quote(directory)}\noutput=$recipe\n"
                + stub
                + function
                + "\nrun_trial_rehearsal\n"
            )
            self.assertEqual(result.returncode, 44, result.stderr)
            self.assertEqual((root / "trace").read_text(), "boundary\nroles\n")

    def test_rehearsal_browser_navigates_to_the_resolved_app_address(self):
        script = Path(__file__).with_name("trial_builds") / "rehearsal_browser.py"
        playwright = {"playwright": Mock(), "playwright.sync_api": Mock()}
        with (
            patch.dict("sys.modules", playwright),
            patch("socket.gethostbyname", return_value="192.0.2.10") as resolve,
        ):
            browser = run_path(str(script))
        resolve.assert_called_once_with("app")

        url = "http://192.0.2.10:8796/queue/"
        page = Mock(url=url)
        page.goto.return_value.status = 200
        browser["open_page"](page, "/queue/", "Queue")
        page.goto.assert_called_once_with(url, wait_until="load", timeout=12000)
        page.get_by_role.assert_called_once_with(
            "heading", name="Queue", exact=True, level=1
        )

    def test_rehearsal_registers_the_waiting_browser_before_abrupt_driver_exit(self):
        functions = self.section(
            "checks.sh", "create_rehearsal_browser() {", "export_volume() {"
        ) + self.section("checks.sh", "cleanup() {", "trap cleanup EXIT")
        stub = """
mode=trial-rehearsal
project=probe
VIBERR_TOOLS_IMAGE=tools
VIBERR_BROWSER_IMAGE=browser
owner_shell=$BASHPID
printf -v owned '%064d' 1
qualify_trial_worker() { :; }
observe_phase() { :; }
copy_trial_fixture() { :; }
restored() { :; }
failure_state() { :; }
export_volume() { :; }
compose() {
  if [[ $1 == ps ]]; then
    echo app-id
  elif [[ $* == *'VIBERR_REHEARSAL_WAIT_CAPTURES=1 runner'* ]]; then
    [[ $(<"$scratch/rehearsal-waiting.cid") == "$owned" ]] || return 91
    printf 'driver\n' >> "$output/trace"
    if ((expected == 143)); then kill -TERM "$$"; fi
    return 42
  fi
}
docker() {
  case "$1:$2" in
    create:--rm)
      [[ $BASHPID == "$owner_shell" && $4 == --cidfile ]]
      [[ $5 == "$scratch/rehearsal-waiting.cid" && $* == *'--network probe_runner-api --read-only --cap-drop ALL'* ]]
      printf '%s' "$owned" > "$5"
      printf 'register\n' >> "$output/trace"
      ;;
    start:--attach) [[ $3 == --interactive && $4 == "$owned" ]]; cat >/dev/null ;;
    inspect:--format) echo 172.30.0.10 ;;
    container:inspect) [[ $3 == "$owned" ]] ;;
    rm:-f)
      [[ $3 == "$owned" ]]
      printf 'remove\n' >> "$output/trace"
      ;;
    *:inspect) return 1 ;;
  esac
}
trap cleanup EXIT
trap 'exit 143' TERM
run_trial_rehearsal
"""
        for expected in (42, 143):
            with self.subTest(expected=expected), TemporaryDirectory() as directory:
                root = Path(directory)
                fixture = root / "deploy/docker/trial_builds"
                fixture.mkdir(parents=True)
                (fixture / "rehearsal_runner.py").touch()
                (fixture / "rehearsal_browser.py").touch()
                (root / "scratch").mkdir()
                result = self.run_shell(
                    f"recipe={shlex.quote(directory)}\noutput=$recipe\nscratch=$recipe/scratch\nexpected={expected}\n"
                    + functions
                    + stub
                )
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(
                    (root / "trace").read_text(), "register\ndriver\nremove\n"
                )
                self.assertEqual(
                    (root / "exit-status.json").read_text(),
                    f'{{"original_status":{expected},"cleanup_status":0,"final_status":{expected}}}\n',
                )

    def test_failed_initial_listing_stops_before_audit(self):
        section = self.section("checks.sh", "id_listing=", "((${#ids[@]}")
        stub = "compose() { printf '%064d\\n' 1 2 3 4; return 25; };\n"
        result = self.run_shell(stub + section + "\necho AUDITED\n")
        self.assertEqual(result.returncode, 25, result.stderr)
        self.assertNotIn("AUDITED", result.stdout)

    def test_failed_binding_parser_stops_before_candidate_checks(self):
        section = self.section(
            "checks.sh", "  binding_listing=", "  candidate_result=0"
        )
        stub = "VIBERR_TOOLS_IMAGE=unused; docker() { printf '%064d\\n' 1 2 3; return 26; };\n"
        with TemporaryDirectory() as directory:
            (Path(directory) / "source.json").write_text("{}")
            result = self.run_shell(
                "output=" + directory + "\n" + stub + section + "\necho VALIDATED\n"
            )
        self.assertEqual(result.returncode, 26, result.stderr)
        self.assertNotIn("VALIDATED", result.stdout)

    def test_failed_image_listing_stops_before_startup(self):
        source = Path(__file__).parents[2] / "run.sh"
        text = source.read_text()
        section = text[text.index("image_listing=") : text.index("while IFS=")]
        stub = "docker() { printf '%s\\n' runner-image worker-image; return 27; };\n"
        result = self.run_shell(stub + section + "\necho STARTED\n")
        self.assertEqual(result.returncode, 27, result.stderr)
        self.assertNotIn("STARTED", result.stdout)

    def test_failed_image_inspection_cannot_register_partial_role_output(self):
        source = Path(__file__).parents[2] / "run.sh"
        text = source.read_text()
        section = text[
            text.index("while IFS=") : text.index(
                "export VIBERR_RUNNER_IMAGE_ID VIBERR_WORKER_IMAGE_ID"
            )
        ]
        stub = """
image_listing=$'runner-image\\nworker-image'
VIBERR_RUNNER_IMAGE_ID=''
VIBERR_WORKER_IMAGE_ID=''
docker() { printf '%s sha256:%064d\\n' "${3%-image}" 1; return 28; }
"""
        result = self.run_shell(stub + section + "\necho STARTED\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("STARTED", result.stdout)

    def test_failed_existing_container_query_stops_preflight(self):
        section = self.section("checks.sh", "for selected in", "scratch=")
        stub = (
            "project=probe; restore_project=probe-restore; docker() { return 29; };\n"
        )
        result = self.run_shell(stub + section + "\necho STARTED\n")
        self.assertEqual(result.returncode, 29, result.stderr)
        self.assertNotIn("STARTED", result.stdout)

    def test_failed_existing_volume_query_stops_preflight(self):
        section = self.section("checks.sh", "for selected in", "scratch=")
        stub = "project=probe; restore_project=probe-restore; docker() { if [[ $1 == ps ]]; then return; fi; return 30; };\n"
        result = self.run_shell(stub + section + "\necho STARTED\n")
        self.assertEqual(result.returncode, 30, result.stderr)
        self.assertNotIn("STARTED", result.stdout)

    def check_failed_base_inspection(self, source):
        text = source.read_text()
        section = text[
            text.index("worker_base_after=") : text.index("VIBERR_RUNNER_IMAGE_ID=")
        ]
        stub = "VIBERR_WORKER_BASE_IMAGE=base; VIBERR_WORKER_BASE_IMAGE_ID=selected; docker() { echo selected; return 31; };\n"
        result = self.run_shell(stub + section + "\necho STARTED\n")
        self.assertEqual(result.returncode, 31, result.stderr)
        self.assertNotIn("STARTED", result.stdout)

    def test_failed_worker_base_inspection_stops_qualification(self):
        self.check_failed_base_inspection(Path(__file__).with_name("checks.sh"))

    def test_failed_worker_base_inspection_stops_startup(self):
        self.check_failed_base_inspection(Path(__file__).parents[2] / "run.sh")

    def test_failed_deployment_workflow_listing_stops_audit(self):
        source = (
            Path(__file__).parents[2]
            / ".github/workflows/runner-deployment-boundary.yml"
        )
        text = source.read_text()
        section = text[
            text.index("          id_listing=") : text.index("          docker exec")
        ]
        stub = "PROJECT=probe; docker() { printf '%064d\\n' 1 2 3 4; return 32; };\n"
        result = self.run_shell(stub + section + "\necho AUDITED\n")
        self.assertEqual(result.returncode, 32, result.stderr)
        self.assertNotIn("AUDITED", result.stdout)

    def test_failed_deployment_worker_listing_stops_audit(self):
        source = (
            Path(__file__).parents[2]
            / ".github/workflows/runner-deployment-boundary.yml"
        )
        text = source.read_text()
        section = text[
            text.index("          id_listing=") : text.index("          docker exec")
        ]
        stub = "PROJECT=probe; docker() { if [[ $* == *service=worker* ]]; then printf '%064d\\n' 1; return 33; fi; printf '%064d\\n' 1 2 3 4; };\n"
        result = self.run_shell(stub + section + "\necho AUDITED\n")
        self.assertEqual(result.returncode, 33, result.stderr)
        self.assertNotIn("AUDITED", result.stdout)

    def test_portable_verify_uses_a_writable_copy_of_the_source(self):
        text = Path(__file__).with_name("checks.sh").read_text()
        line = next(
            line for line in text.splitlines() if '> "$output/tools-tests.log"' in line
        )
        command = line.split("-c '", 1)[1].split("' >", 1)[0]
        stub = """
black() { :; }; ruff() { :; }; mypy() { :; }; shellcheck() { :; }; actionlint() { :; }
python() { if [[ $* == '-m viberr_runner.verify' ]]; then mkdir permission-probe; fi; }
"""
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "immutable-source"
            copied = root / "portable-source"
            source.mkdir()
            (source / "source-marker").write_text("same source")
            command = command.replace("/tmp/portable-source", shlex.quote(str(copied)))
            command = command.replace("/app", shlex.quote(str(source)))
            script = "cd " + shlex.quote(str(source)) + "\n" + stub + command
            result = self.run_shell(script)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((copied / "source-marker").read_text(), "same source")
            self.assertTrue((copied / "permission-probe").is_dir())
            self.assertFalse((source / "permission-probe").exists())

    def test_backup_manifest_reader_has_only_read_override_on_one_private_mount(self):
        text = Path(__file__).with_name("checks.sh").read_text()
        line = next(
            line
            for line in text.splitlines()
            if '> "$output/backup-manifest.json"' in line
        )
        arguments = shlex.split(line)
        added = [
            arguments[index + 1]
            for index, value in enumerate(arguments)
            if value == "--cap-add"
        ]
        mounts = [
            arguments[index + 1]
            for index, value in enumerate(arguments)
            if value == "--volume"
        ]
        self.assertEqual(added, ["DAC_OVERRIDE"])
        self.assertEqual(mounts, ["$VIBERR_BACKUP_VOLUME:/backups:ro"])
        self.assertEqual(arguments[arguments.index("--cap-drop") + 1], "ALL")
        self.assertEqual(arguments[arguments.index("--network") + 1], "none")
        self.assertIn("--read-only", arguments)
        self.assertEqual(arguments[arguments.index("--user") + 1], "0:0")
        self.assertEqual(arguments[arguments.index("--memory") + 1], "128m")
        self.assertEqual(arguments[arguments.index("--pids-limit") + 1], "16")
        self.assertEqual(arguments[arguments.index("--cpus") + 1], "1")


class NativeCodexImageFailureTests(unittest.TestCase):
    def run_check(self, directory, commit, docker_status=31):
        script = Path(__file__).with_name("check-native-codex.sh")
        stub = (
            "docker() { echo DOCKER_CALLED; return "
            + str(docker_status)
            + "; }; export -f docker; "
        )
        command = (
            stub
            + "VIBERR_CHECK_OUTPUT="
            + shlex.quote(str(Path(directory) / "evidence"))
            + " bash "
            + shlex.quote(str(script))
            + " --candidate "
            + shlex.quote(directory)
            + " --commit "
            + shlex.quote(commit)
        )
        return subprocess.run(
            ["bash", "-c", command], capture_output=True, text=True, timeout=10
        )

    def test_invalid_candidate_sha_stops_before_docker(self):
        with TemporaryDirectory() as directory:
            result = self.run_check(directory, "main")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertNotIn("DOCKER_CALLED", result.stdout)

    def test_failed_bootstrap_build_preserves_exact_exit_status(self):
        with TemporaryDirectory() as directory:
            result = self.run_check(directory, "a" * 40)
        self.assertEqual(result.returncode, 31, result.stderr)

    def test_version_mismatch_fails_before_contract_tests(self):
        script = Path(__file__).with_name("check-native-codex.sh").read_text()
        block = script[script.index("expected=$(docker run") :]
        stub = """set -euo pipefail
output=$1
tools=tools
runner=runner
docker() {
    if [[ $* == *'--entrypoint python '* ]]; then echo 'codex-cli 0.169.0'; return; fi
    if [[ $* == *'--entrypoint codex '* ]]; then echo 'codex-cli 0.168.0'; return; fi
    echo CONTRACT_TESTS_CALLED
}
"""
        with TemporaryDirectory() as directory:
            result = subprocess.run(
                ["bash", "-c", stub + block, "check", directory],
                capture_output=True,
                text=True,
                timeout=10,
            )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("CONTRACT_TESTS_CALLED", result.stdout)
