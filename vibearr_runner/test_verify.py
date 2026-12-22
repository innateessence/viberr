import contextlib
from collections import Counter
import io
import importlib.util
import unittest
from unittest.mock import call, patch

from vibearr_runner.verify import (
    main,
    module_partitions,
    portable_suite,
    run_worker,
    verify_parallel,
)


class PortableVerificationTests(unittest.TestCase):
    def test_parallel_partitions_preserve_serial_inventory_and_module_fixtures(self):
        def test_ids(suite):
            for test in suite:
                if isinstance(test, unittest.TestSuite):
                    yield from test_ids(test)
                else:
                    yield test.id()

        serial = Counter(test_ids(portable_suite()))
        first, second = module_partitions(portable_suite())
        self.assertEqual(Counter(test_ids(first)) + Counter(test_ids(second)), serial)
        first_modules = {type(test).__module__ for test in first}
        second_modules = {type(test).__module__ for test in second}
        self.assertTrue(first_modules.isdisjoint(second_modules))

    def test_worker_rejects_a_different_test_inventory(self):
        executed = []
        test = unittest.FunctionTestCase(lambda: executed.append(True))
        output = io.StringIO()
        partitions = (unittest.TestSuite(), unittest.TestSuite([test]))
        self.assertEqual(
            run_worker(partitions, (("missing",), (test.id(),)), output), 1
        )
        self.assertIn("different test inventory", output.getvalue())
        self.assertEqual(executed, [])

    def test_partition_with_a_failing_test_returns_failure(self):
        test = unittest.FunctionTestCase(lambda: self.fail("Fixture failure"))
        output = io.StringIO()
        partitions = (unittest.TestSuite(), unittest.TestSuite([test]))
        self.assertEqual(run_worker(partitions, ((), (test.id(),)), output), 1)
        self.assertIn("Fixture failure", output.getvalue())

    def test_parallel_mode_rejects_boundary_qualification(self):
        with (
            patch("sys.argv", ["verify", "--boundary", "--parallel"]),
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as result,
        ):
            main()
        self.assertEqual(result.exception.code, 2)

    def test_parallel_interrupt_reaps_worker_before_removing_its_workspace(self):
        with (
            patch(
                "vibearr_runner.verify.portable_suite",
                return_value=unittest.TestSuite(),
            ),
            patch("vibearr_runner.verify.multiprocessing.get_context") as context,
            patch("vibearr_runner.verify.run_portable", side_effect=KeyboardInterrupt),
        ):
            process_factory = context.return_value.Process
            process = process_factory.return_value
            process.exitcode = None

            def close():
                self.assertTrue(process_factory.call_args.kwargs["args"][0].is_dir())

            process.close.side_effect = close
            with self.assertRaises(KeyboardInterrupt):
                verify_parallel()
        self.assertEqual(
            process.method_calls,
            [call.start(), call.terminate(), call.join(), call.close()],
        )


@unittest.skipUnless(
    importlib.util.find_spec("vibearr_executor"),
    "Install the native-runtime extra for deployment checks.",
)
class DeploymentVerificationTests(unittest.TestCase):
    def setUp(self):
        self.report = {
            "runtime": "compact-worker-v1",
            "protocol_version": 2,
            "qualification_version": 1,
            "qualified": True,
            "binding_digest": "a" * 64,
            "schema_version": 1,
        }
        self.client = patch("vibearr_executor.client.Client.from_environment").start()
        self.addCleanup(patch.stopall)
        self.client.return_value.capabilities.return_value = self.report

    def invoke(self, *arguments):
        with patch("sys.argv", ["verify", *arguments]):
            with (
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                return main()

    def test_current_qualified_dedicated_worker_is_accepted(self):
        self.assertEqual(self.invoke("--boundary"), 0)

    def test_stale_worker_rejects_deployment_readiness(self):
        self.report["qualified"] = False
        with self.assertRaisesRegex(
            RuntimeError, "current dedicated Docker worker boot"
        ):
            self.invoke("--boundary")

    def test_legacy_runtime_cannot_qualify_docker_deployment(self):
        self.report["runtime"] = "oci-executor"
        with self.assertRaises(RuntimeError):
            self.invoke("--boundary")

    def test_retired_host_flags_are_rejected_before_contacting_a_runtime(self):
        with self.assertRaises(SystemExit) as result:
            self.invoke("--boundary", "--executor-image", "sha256:" + "a" * 64)
        self.assertEqual(result.exception.code, 2)
        self.client.assert_not_called()

    def test_retired_host_flags_cannot_fall_back_to_portable_tests(self):
        with self.assertRaises(SystemExit) as result:
            self.invoke("--executor-image", "sha256:" + "a" * 64)
        self.assertEqual(result.exception.code, 2)
        self.client.assert_not_called()
