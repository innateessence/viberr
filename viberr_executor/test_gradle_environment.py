from contextlib import contextmanager
from hashlib import sha256, sha512
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from .build_downloads import PackageError, PublisherNotFound
from .gradle_environment import (
    GRADLE_WRAPPER,
    GradleDistribution,
    JvmWaiting,
    check_jdk_version,
    gradle_environment,
    read_gradle_wrapper,
    require_android_sdk,
)
from .tool_resolution_jvm import MavenArtifact, missing_maven_artifacts
from .tool_resolution_jvm_download import gradle_package, maven_package

MAVEN_POM = MavenArtifact("central", "org/junit/junit-bom/5.13.4/junit-bom-5.13.4.pom")


class Response(BytesIO):
    def getheader(self, name):
        return str(self.getbuffer().nbytes) if name == "Content-Length" else None


class Publisher:
    def __init__(self):
        self.responses = {}
        self.requests = []

    @contextmanager
    def read(self, host, path, method):
        key = host, path, method
        self.requests.append(key)
        data = self.responses.get(key)
        if data is None:
            raise PublisherNotFound("Publisher resource missing.")
        if isinstance(data, Exception):
            raise data
        with Response(data) as response:
            yield response

    def artifact(self, host, path, data, *, algorithm="sha256"):
        self.responses[host, path, "HEAD"] = data
        self.responses[host, path, "GET"] = data
        hash_algorithm = sha256 if algorithm == "sha256" else sha512
        self.responses[host, path + "." + algorithm, "GET"] = (
            hash_algorithm(data).hexdigest().encode()
        )


class GradleEnvironmentTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name)
        self.wrapper = self.source / GRADLE_WRAPPER
        self.wrapper.parent.mkdir(parents=True)

    def test_wrapper_exact_release_and_hash(self):
        checksum = "a" * 64
        self.wrapper.write_text(
            "# conventional Gradle wrapper\n"
            "distributionUrl=https\\://services.gradle.org/distributions/gradle-8.14.3-bin.zip\n"
            f"distributionSha256Sum={checksum}\n"
        )
        distribution = read_gradle_wrapper(self.source, "8.14.3")
        self.assertEqual(distribution.wrapper_sha256, checksum)
        self.assertEqual(
            distribution.url,
            "https://mirrors.huaweicloud.com/gradle/gradle-8.14.3-bin.zip",
        )
        with self.assertRaisesRegex(JvmWaiting, "conflicts with the source wrapper"):
            read_gradle_wrapper(self.source, "8.13")

    def test_duplicate_wrapper_and_unapproved_download_are_rejected(self):
        self.wrapper.write_text(
            "distributionUrl=https://services.gradle.org/distributions/gradle-8.14.3-bin.zip\n"
            "distributionUrl: https://services.gradle.org/distributions/gradle-8.13-bin.zip\n"
        )
        with self.assertRaisesRegex(JvmWaiting, "conflicting release selectors"):
            read_gradle_wrapper(self.source)
        self.wrapper.write_text(
            "distributionUrl=https://outside.example/gradle-8.14.3-bin.zip\n"
        )
        with self.assertRaisesRegex(JvmWaiting, "unavailable distribution origin"):
            read_gradle_wrapper(self.source)

    def test_jdk_and_android_sdk_holds_are_specific(self):
        jdk = self.source / "jdk"
        jdk.mkdir()
        (jdk / "release").write_text('JAVA_VERSION="11.0.28"\n')
        (jdk / "bin").mkdir()
        (jdk / "bin/java").touch(mode=0o700)
        (self.source / ".java-version").write_text("11\n")
        self.assertEqual(check_jdk_version(self.source, jdk), "11.0.28")
        (self.source / ".java-version").write_text("21\n")
        with self.assertRaisesRegex(
            JvmWaiting, "conflicts with the source .java-version"
        ):
            check_jdk_version(self.source, jdk)
        with self.assertRaisesRegex(
            JvmWaiting, "Android SDK license approval is required"
        ):
            require_android_sdk(["platforms;android-36"])
        with self.assertRaisesRegex(JvmWaiting, "no approved verified package source"):
            require_android_sdk(["platforms;android-36"], license_approved=True)

    def test_gradle_rejects_network_environment(self):
        with self.assertRaisesRegex(JvmWaiting, "offline build phase"):
            gradle_environment(
                {"HTTPS_PROXY": "http://example.com"},
                self.source,
                self.source,
                self.source,
            )

    def test_gradle_plugin_markers_use_the_reported_local_maven_repository(self):
        log = (
            "- Plugin Repositories (could not resolve plugin artifact 'org.jetbrains.kotlin.jvm:org.jetbrains.kotlin.jvm.gradle.plugin:2.1.20')\n"
            "  Searched in the following repositories:\n"
            f"    MavenRepo(file:{self.source}/maven/central)\n"
            "    Gradle Central Plugin Repository\n"
        ).encode()
        expected = MavenArtifact(
            "central",
            "org/jetbrains/kotlin/jvm/org.jetbrains.kotlin.jvm.gradle.plugin/2.1.20/org.jetbrains.kotlin.jvm.gradle.plugin-2.1.20.pom",
        )
        self.assertEqual(missing_maven_artifacts(log, self.source), (expected,))

    def test_maven_requests_only_accept_exact_local_mirrors(self):
        log = (
            f"       - file:{self.source}/maven/central/{MAVEN_POM.path}\n"
            f"       - file:{self.source}/maven/unknown/{MAVEN_POM.path}\n"
            f"       - file://elsewhere{self.source}/maven/central/{MAVEN_POM.path}\n"
            f"       - https://repo.maven.apache.org/maven2/{MAVEN_POM.path}\n"
        ).encode()
        self.assertEqual(missing_maven_artifacts(log, self.source), (MAVEN_POM,))
        self.assertTrue(
            MAVEN_POM.target("projects/jvm").startswith(
                "roots/projects/jvm/maven/central/"
            )
        )
        for path in (
            "a/b/../b-1.jar",
            "a/b/1-SNAPSHOT/b-1-SNAPSHOT.jar",
            "a/b/1/x-1.jar",
            "a/b/1/b-1.jar.asc",
        ):
            with self.subTest(path=path), self.assertRaises(JvmWaiting):
                MavenArtifact("central", path)


class JvmPublisherTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.publisher = Publisher()
        self.host, self.path = MAVEN_POM.publisher
        self.content = b"<project/>"

    def test_sha512_fallback_records_exact_package(self):
        self.publisher.artifact(self.host, self.path, self.content, algorithm="sha512")
        pin = maven_package(MAVEN_POM, self.directory, self.publisher.read, limit=100)
        self.assertEqual(pin.sha256, sha256(self.content).hexdigest())
        self.assertEqual(pin.sha512, sha512(self.content).hexdigest())
        self.assertEqual((self.directory / pin.sha256).read_bytes(), self.content)

    def test_unavailable_artifact_and_missing_strong_integrity_are_distinct(self):
        with self.assertRaises(PublisherNotFound):
            maven_package(MAVEN_POM, self.directory, self.publisher.read, limit=100)
        self.publisher.responses[self.host, self.path, "HEAD"] = self.content
        with self.assertRaisesRegex(JvmWaiting, "no approved integrity metadata"):
            maven_package(MAVEN_POM, self.directory, self.publisher.read, limit=100)
        self.assertNotIn((self.host, self.path, "GET"), self.publisher.requests)

    def test_malformed_checksum_and_tampered_bytes_do_not_publish_or_fallback(self):
        self.publisher.artifact(self.host, self.path, self.content)
        checksum_key = self.host, self.path + ".sha256", "GET"
        self.publisher.responses[checksum_key] = b"x" * 64
        with self.assertRaisesRegex(PackageError, "invalid digest"):
            maven_package(MAVEN_POM, self.directory, self.publisher.read, limit=100)
        self.assertNotIn(
            (self.host, self.path + ".sha512", "GET"), self.publisher.requests
        )
        self.publisher.artifact(self.host, self.path, self.content)
        self.publisher.responses[self.host, self.path, "GET"] = b"z" * len(self.content)
        with self.assertRaisesRegex(PackageError, "failed its SHA-256 integrity check"):
            maven_package(MAVEN_POM, self.directory, self.publisher.read, limit=100)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_wrapper_digest_mismatch_is_a_hold(self):
        wrapper = GradleDistribution("8.14.3", "bin", "a" * 64)
        host = "mirrors.huaweicloud.com"
        path = "/gradle/" + wrapper.filename
        self.publisher.artifact(host, path, b"archive")
        with self.assertRaisesRegex(JvmWaiting, "wrapper SHA-256 conflicts"):
            gradle_package(wrapper, self.directory, self.publisher.read, limit=100)
        self.assertNotIn((host, path, "GET"), self.publisher.requests)

    def test_round_reuses_exact_pom_and_rejects_unrequested_pins(self):
        from dataclasses import asdict

        from .tool_resolution_jvm_download import (
            acquire_maven_round,
            validate_maven_pins,
        )

        self.publisher.artifact(self.host, self.path, self.content)
        rows = [{"root": "demo", "origin": MAVEN_POM.origin, "path": MAVEN_POM.path}]
        packages = acquire_maven_round(
            rows, self.directory, self.publisher.read, remaining=100
        )
        self.assertEqual(len(packages), 1)
        pin = asdict(packages[0])
        del pin["sha512"]
        self.assertEqual(packages, validate_maven_pins(rows, [pin], remaining=100))
        with self.assertRaisesRegex(JvmWaiting, "original offline requests"):
            validate_maven_pins(
                rows, [{**pin, "target": MAVEN_POM.target()}], remaining=100
            )
        with self.assertRaisesRegex(JvmWaiting, "remaining acquisition budget"):
            validate_maven_pins(rows, [pin], remaining=1)

    def test_tool_resolution_binds_the_maven_round_to_offline_preparation(self):
        from .tool_resolution import (
            check_tool_resolution_context,
            tool_resolution_context,
        )

        request = {"root": ".", "origin": MAVEN_POM.origin, "path": MAVEN_POM.path}
        round = {
            "operation_id": "00000000-0000-0000-0000-000000000001",
            "receipt_digest": "1" * 64,
            "remaining": 400,
            "requests": [request],
        }
        binding = "2" * 64
        proposal = {"proposal_digest": "3" * 64, "policy_digest": "4" * 64}
        document = tool_resolution_context(
            [{"name": "gradle", "version": "8.14.3"}],
            binding,
            proposal=proposal,
            maven_round=round,
        )
        self.assertEqual(
            check_tool_resolution_context(document, binding)["maven_round"], round
        )
        request["path"] = "a/b/../b-1.jar"
        with self.assertRaisesRegex(
            JvmWaiting, "concrete release artifact coordinates"
        ):
            tool_resolution_context(
                [{"name": "gradle", "version": "8.14.3"}],
                binding,
                proposal=proposal,
                maven_round=round,
            )

    def test_unknown_gradle_release_requires_an_independent_wrapper_pin(self):
        with self.assertRaisesRegex(JvmWaiting, "independent SHA-256"):
            gradle_package(
                GradleDistribution("8.14.3"),
                self.directory,
                self.publisher.read,
                limit=100,
            )
        self.assertEqual(self.publisher.requests, [])

    def test_diagnostics_cannot_authorize_an_undeclared_artifact_or_origin(self):
        from .tool_resolution_jvm_inputs import authorized_maven_misses

        declared = MavenArtifact("central", "fixture/demo/1.0/demo-1.0.pom")
        classifier = MavenArtifact("central", "fixture/demo/1.0/demo-1.0-extra.jar")
        other_origin = MavenArtifact("google", declared.path)
        unrelated = MavenArtifact("central", "fixture/unrelated/1.0/unrelated-1.0.pom")
        files = {
            "build.gradle": (
                0o644,
                b"""
            repositories { mavenCentral() }
            dependencies {
                implementation('fixture:demo:1.0')
                // implementation('fixture:unrelated:1.0')
            }
        """,
            )
        }
        files["gradle/dependency-locks/README.txt"] = (
            0o644,
            b"dependencies {\nimplementation('fixture:unrelated:1.0')\n}\n",
        )
        files["gradle/dependency-locks/build.gradle"] = files[
            "gradle/dependency-locks/README.txt"
        ]
        artifacts = [declared, classifier, other_origin, unrelated]
        self.assertEqual(
            authorized_maven_misses(artifacts, files, ".", self.directory, ()),
            [declared],
        )
        self.assertEqual(
            authorized_maven_misses(artifacts, files, "other", self.directory, ()), []
        )

    def test_a_verified_pom_authorizes_its_aar_and_scoped_transitive_metadata(self):
        from viberr_executor.build_plan import Package
        from .tool_resolution_jvm_inputs import authorized_maven_misses

        descriptor = MavenArtifact("google", "example/project/1.0/project-1.0.pom")
        transitive = MavenArtifact("google", "example/library/1.1/library-1.1.pom")
        archive = MavenArtifact("google", "example/project/1.0/project-1.0.aar")
        source = {"sample/settings.gradle": (0o644, b"repositories { google() }\n")}
        content = b"""
          <project>
            <groupId>example</groupId><artifactId>project</artifactId><version>1.0</version>
            <packaging>aar</packaging><properties><library.version>1.1</library.version></properties>
            <dependencies><dependency>
              <groupId>example</groupId><artifactId>library</artifactId><version>${library.version}</version>
            </dependency></dependencies>
          </project>
        """
        target = descriptor.target("sample")
        path = self.directory / target
        path.parent.mkdir(parents=True)
        path.write_bytes(content)
        pin = Package(
            descriptor.name,
            descriptor.version,
            descriptor.url,
            sha256(content).hexdigest(),
            len(content),
            "file",
            target,
            0,
        )
        self.assertEqual(
            authorized_maven_misses(
                [archive, transitive], source, "sample", self.directory, (pin,)
            ),
            [archive, transitive],
        )
        self.assertEqual(
            authorized_maven_misses(
                [archive, transitive], source, "sample", self.directory, ()
            ),
            [],
        )
