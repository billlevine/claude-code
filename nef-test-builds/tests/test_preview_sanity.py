import contextlib
import hashlib
import importlib.util
import io
import json
import pathlib
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock


SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "preview-sanity.py"
SPEC = importlib.util.spec_from_file_location("preview_sanity", SCRIPT)
sanity = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = sanity
SPEC.loader.exec_module(sanity)

A = "/nix/store/" + "a" * 32 + "-leaf"
B = "/nix/store/" + "b" * 32 + "-app"


def event(message, timestamp=1000, stream="ecs/catalog_publisher/task"):
    return {"message": message, "timestamp": timestamp, "logStreamName": stream}


class PreviewSanityTests(unittest.TestCase):
    def test_multipart_mode_selects_only_opt_in_fixture_and_larger_cap(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(sanity.main(["--multipart", "--dry-run"]), 0)
        self.assertIn("preview-multipart", output.getvalue())
        self.assertIn("256 MiB", output.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                sanity.main(["--multipart", "--dry-run", "chain-leaf"])

    def test_multipart_requires_actual_part_count_and_above_threshold_size(self):
        self.assertEqual(sanity.multipart_parts(64 * 1024**2 + 1, {"PartsCount": 2}), 2)
        for size, metadata in (
            (64 * 1024**2, {"PartsCount": 2}),
            (128 * 1024**2, {"ETag": '"hash-2"'}),
            (128 * 1024**2, {"PartsCount": 1}),
        ):
            with self.subTest(size=size, metadata=metadata):
                with self.assertRaises(sanity.CheckFailed):
                    sanity.multipart_parts(size, metadata)

    def test_effective_cli_routes_must_both_be_preview(self):
        valid = (
            'catalog_url = "https://api.preview.flox.dev/"\n'
            'floxhub_url = "https://hub.preview.flox.dev/"\n'
        )
        self.assertEqual(
            sanity.preview_routes(valid)["catalog_url"], "https://api.preview.flox.dev/"
        )
        for wrong in (
            valid.replace("api.preview", "api"),
            valid.replace("hub.preview", "hub.local"),
            valid.replace("https://api", "http://api"),
        ):
            with self.subTest(config=wrong), self.assertRaises(sanity.CheckFailed):
                sanity.preview_routes(wrong)

    def test_parser_rejects_ambiguous_fields_and_preserves_signatures(self):
        self.assertEqual(
            sanity.parse_narinfo("Sig: a:x\nSig: b:y\n")["Sig"], ["a:x", "b:y"]
        )
        for text in ("URL: a\nURL: b\n", "URL: a\nURL:\tb\n", "URL: a\r\n", "URL: a"):
            with self.subTest(text=text), self.assertRaises(sanity.CheckFailed):
                sanity.parse_narinfo(text)

    def test_aws_account_and_running_revision_are_checked(self):
        task = {
            "taskArn": "x/task",
            "taskDefinitionArn": "definition:45",
            "lastStatus": "RUNNING",
            "overrides": {},
        }
        definition = {
            "containerDefinitions": [
                {
                    "name": "catalog_publisher",
                    "environment": [{"name": sanity.FLAG, "value": "true"}],
                }
            ]
        }
        self.assertEqual(
            sanity.check_deployment(
                "299504427981", "definition:45", definition, [task]
            ),
            {"task"},
        )
        for account, revision in (
            ("151508346382", "definition:45"),
            ("299504427981", "definition:44"),
        ):
            with self.subTest(account=account, revision=revision):
                with self.assertRaises(sanity.CheckFailed):
                    sanity.check_deployment(account, revision, definition, [task])
        definition["containerDefinitions"][0]["environment"][0]["value"] = "false"
        with self.assertRaises(sanity.CheckFailed):
            sanity.check_deployment("299504427981", "definition:45", definition, [task])

    def test_copy_evidence_requires_matching_callback_and_current_task(self):
        copy = event(f"Copying 1 of 14 paths of {A} server-side...")
        callback = event(
            "HTTP Request: PUT https://api.preview.flox.dev/catalog/"
            "api/v1/catalog/catalogs/billlevine/packages/leaf/builds "
            '"HTTP/1.1 200 OK"',
            1100,
        )
        args = (A, "billlevine", "leaf", {"task"})
        self.assertEqual(
            sanity.publish_evidence([copy, callback], *args),
            {"missing_paths": 1, "closure_paths": 14},
        )
        self.assertIsNone(sanity.publish_evidence([copy], *args))
        self.assertIsNone(
            sanity.publish_evidence(
                [copy, callback], A, "billlevine", "other", {"task"}
            )
        )
        self.assertIsNone(
            sanity.publish_evidence(
                [copy, callback], A, "billlevine", "leaf", {"new-task"}
            )
        )

    def test_streaming_fallback_is_not_a_success(self):
        with self.assertRaises(sanity.CheckFailed):
            sanity.publish_evidence(
                [
                    event(
                        f"Server-side copy unavailable for "
                        f"billlevine/leaf output {A}; streaming instead"
                    )
                ],
                A,
                "billlevine",
                "leaf",
                {"task"},
            )

    def test_preservation_detects_same_bytes_rewritten_as_another_version(self):
        before = {"a": {"VersionId": "v1", "ETag": "etag", "ContentLength": 4}}
        sanity.check_preserved(before, dict(before))
        with self.assertRaises(sanity.CheckFailed):
            sanity.check_preserved(before, {"a": {**before["a"], "VersionId": "v2"}})

    def test_nix_digest_checks_file_contents(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "data"
            path.write_bytes(b"content")
            actual = sanity.nix_sha256(path)
            expected = subprocess.check_output(
                [
                    "nix",
                    "--extra-experimental-features",
                    "nix-command",
                    "hash",
                    "file",
                    "--type",
                    "sha256",
                    "--base32",
                    str(path),
                ],
                text=True,
            ).strip()
            self.assertEqual(actual, expected)
            path.write_bytes(b"changed")
            self.assertNotEqual(sanity.nix_sha256(path), expected)

    def test_store_path_references_cannot_escape_catalog_prefix(self):
        self.assertEqual(sanity.narinfo_name(A), "a" * 32 + ".narinfo")
        for path in ("../catalog/a", "/tmp/a", "/nix/store/" + "a" * 32):
            with self.subTest(path=path), self.assertRaises(sanity.CheckFailed):
                sanity.narinfo_name(path)

    def test_dry_run_does_not_create_evidence_or_execute_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(sanity.subprocess, "run") as command:
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(
                        sanity.main(["--project-dir", tmp, "--dry-run"]), 0
                    )
                command.assert_not_called()
            self.assertEqual(list(pathlib.Path(tmp).iterdir()), [])

    def test_existing_evidence_directory_fails_without_overwriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = pathlib.Path(tmp)
            runner = object.__new__(sanity.Runner)
            runner.output = directory
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(runner.execute(), 1)
            self.assertEqual(list(directory.iterdir()), [])

    def test_decompression_has_a_timeout_and_removes_partial_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            restored = pathlib.Path(tmp) / "restored"
            with mock.patch.object(
                sanity.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired("zstd", 1),
            ) as run:
                with self.assertRaises(subprocess.TimeoutExpired):
                    sanity.check_nar(
                        pathlib.Path(tmp) / "input", restored, 10, "hash", 1
                    )
                self.assertEqual(run.call_args.kwargs["timeout"], 1)
            self.assertFalse(restored.exists())

    def test_cli_duplicate_guard_skips_waiting_for_nonexistent_publisher_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = object.__new__(sanity.Runner)
            runner.output = pathlib.Path(tmp)
            runner.args = SimpleNamespace(catalog="billlevine", timeout=1)
            runner.run = mock.Mock(
                side_effect=lambda *a, **kw: (runner.output / kw["log"]).write_text(
                    "✔ Package already published. Originally published: yesterday\n"
                )
            )
            runner.wait_for_publish = mock.Mock()
            with contextlib.redirect_stdout(io.StringIO()):
                result = runner.publish("leaf", A, "leaf-first")
            self.assertEqual(result["status"], "cli_duplicate_guard")
            runner.wait_for_publish.assert_not_called()

    def test_cli_duplicate_still_verifies_integrity_and_preservation(self):
        runner = object.__new__(sanity.Runner)
        runner.project = pathlib.Path("/unused")
        runner.args = SimpleNamespace(catalog="billlevine")
        runner.report = {"checks": []}
        runner.run = mock.Mock(side_effect=["", '{"' + A + '": {}}'])
        runner.object_keys = mock.Mock(return_value={"cache/billlevine/a.nar.zst"})
        runner.metadata = mock.Mock(return_value={"VersionId": "v1"})
        runner.publish = mock.Mock(return_value={"status": "cli_duplicate_guard"})
        runner.verify_closure = mock.Mock(
            return_value={
                "paths": 1,
                "nar_keys": ["cache/billlevine/a.nar.zst"],
                "objects": {"cache/billlevine/a.nar.zst": {"VersionId": "v1"}},
            }
        )
        with mock.patch.object(pathlib.Path, "resolve", return_value=pathlib.Path(A)):
            with contextlib.redirect_stdout(io.StringIO()):
                runner.package("leaf")
        runner.verify_closure.assert_called_once_with(A, "leaf-first")
        self.assertEqual(runner.publish.call_count, 2)
        self.assertEqual(runner.report["checks"][0]["new_nar_objects"], [])

    def test_require_new_copy_fails_cli_duplicate_only_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = object.__new__(sanity.Runner)
            runner.output = pathlib.Path(tmp) / "evidence"
            runner.args = SimpleNamespace(
                check_only=False,
                verify_only=False,
                packages=["leaf"],
                require_new_copy=True,
            )
            runner.report = {"checks": []}
            runner.preflight = mock.Mock()
            runner.package = mock.Mock(
                side_effect=lambda package: runner.report["checks"].append(
                    {
                        "first": {"status": "cli_duplicate_guard"},
                        "repeat": {"status": "cli_duplicate_guard"},
                        "new_nar_objects": [],
                    }
                )
            )
            with contextlib.redirect_stdout(io.StringIO()):
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(runner.execute(), 1)
            self.assertEqual(runner.report["server_side_publishes"], 0)
            self.assertEqual(runner.report["cli_duplicate_guard_publishes"], 2)
            self.assertEqual(
                runner.report["publisher_coverage"], "skipped: CLI duplicate guard"
            )
            self.assertIn("Warm-only", runner.report["error"])


class MultipartTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = pathlib.Path(self.temporary.name)
        self.runner = object.__new__(sanity.Runner)
        self.runner.output = self.directory
        self.runner.args = SimpleNamespace(catalog="billlevine", timeout=2)

    def test_actual_list_shaped_store_info_uses_preview_record_without_persisting_auth(
        self,
    ):
        record = {
            "url": f"s3://{sanity.BUCKET}/cache/billlevine",
            "catalog": "billlevine",
            "package": "preview-multipart",
            "public_keys": ["floxhub_preview-1:public-key"],
            "auth": {"secret": "credentials-not-for-evidence"},
        }
        response = {"items": {A: [{**record, "catalog": "someone-else"}, record]}}
        self.runner.run = mock.Mock(return_value="token-not-for-evidence\n")
        with mock.patch.object(
            sanity, "urlopen", return_value=io.BytesIO(json.dumps(response).encode())
        ):
            result = self.runner.preview_store(A)
        saved = (self.directory / "multipart-store.json").read_text()
        self.assertEqual(
            result, {"url": record["url"], "public_keys": record["public_keys"]}
        )
        self.assertNotIn("token-not-for-evidence", saved)
        self.assertNotIn("credentials-not-for-evidence", saved)
        self.assertNotIn("auth", json.loads(saved))

    def test_missing_or_ambiguous_fixture_store_record_is_rejected(self):
        record = {
            "url": f"s3://{sanity.BUCKET}/cache/billlevine",
            "catalog": "billlevine",
            "package": "preview-multipart",
            "public_keys": ["floxhub_preview-1:key"],
        }
        self.runner.run = mock.Mock(return_value="token")
        for records in (
            [],
            [record, record],
            [{**record, "package": "other"}],
            [{**record, "url": "s3://production/cache/billlevine"}],
        ):
            with self.subTest(records=records):
                response = io.BytesIO(json.dumps({"items": {A: records}}).encode())
                with mock.patch.object(sanity, "urlopen", return_value=response):
                    with self.assertRaisesRegex(sanity.CheckFailed, "unique preview"):
                        self.runner.preview_store(A)
        self.assertFalse((self.directory / "multipart-store.json").exists())

    def test_duplicate_guard_or_existing_root_cannot_claim_multipart_coverage(self):
        label = "fixture-first"
        (self.directory / label).mkdir()
        url = "nar/" + "a" * 52 + ".nar.zst"
        (self.directory / label / sanity.narinfo_name(A)).write_text(
            f"URL: {url}\nFileSize: {128 * 1024**2}\n"
        )
        self.runner.aws = mock.Mock()
        self.runner.restore_isolated = mock.Mock()
        for first, existing in (
            ({"status": "cli_duplicate_guard"}, set()),
            (
                {"status": "server_side", "missing_paths": 1},
                {"cache/billlevine/" + url},
            ),
        ):
            with self.subTest(first=first), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    self.runner.multipart(A, label, first, existing)["status"],
                    "skipped",
                )
        self.runner.aws.assert_not_called()
        self.runner.restore_isolated.assert_not_called()

    def test_ingress_hash_must_match_verified_egress_before_clean_install(self):
        label = "fixture-first"
        (self.directory / label).mkdir()
        url = "nar/" + "a" * 52 + ".nar.zst"
        (self.directory / label / sanity.narinfo_name(A)).write_text(
            f"URL: {url}\nFileSize: 8\nFileHash: sha256:{'a' * 52}\n"
        )

        def aws(*args):
            if args[1] == "get-object":
                pathlib.Path(args[-1]).write_bytes(b"corrupt!")
                return {}
            return {"PartsCount": 2, "ContentLength": 8}

        self.runner.aws = mock.Mock(side_effect=aws)
        self.runner.restore_isolated = mock.Mock()
        with mock.patch.object(sanity, "MULTIPART_THRESHOLD", 4):
            with self.assertRaisesRegex(sanity.CheckFailed, "compressed SHA256 differ"):
                self.runner.multipart(
                    A, label, {"status": "server_side", "missing_paths": 1}, set()
                )
        self.runner.restore_isolated.assert_not_called()
        self.assertFalse((self.directory / "multipart-ingress.nar.zst").exists())

    def test_clean_restore_uses_new_isolated_store_and_requires_signatures_and_payload(
        self,
    ):
        contents = b"expected payload"
        digest = hashlib.sha256(contents).hexdigest()
        source = {
            "url": f"s3://{sanity.BUCKET}/cache/billlevine",
            "public_keys": ["floxhub_preview-1:key"],
        }
        self.runner.preview_store = mock.Mock(return_value=source)

        def copy(arguments, *, log):
            directory = self.directory / "multipart-isolated-store"
            self.assertEqual(list(directory.iterdir()), [])
            target = directory / A.removeprefix("/") / "payload.bin"
            target.parent.mkdir(parents=True)
            target.write_bytes(contents)

        self.runner.authenticated = mock.Mock(side_effect=copy)
        self.runner.run = mock.Mock()
        with mock.patch.object(sanity, "PAYLOAD_SIZE", len(contents)):
            with mock.patch.object(sanity, "PAYLOAD_SHA256", digest):
                result = self.runner.restore_isolated(A)
        copy_command = self.runner.authenticated.call_args.args[0]
        verify_command = self.runner.run.call_args.args[0]
        target_store = "local?root=" + str(self.directory / "multipart-isolated-store")
        self.assertEqual(copy_command[copy_command.index("--to") + 1], target_store)
        self.assertEqual(
            verify_command[verify_command.index("--store") + 1], target_store
        )
        self.assertIn("--recursive", verify_command)
        for command in (copy_command, verify_command):
            self.assertIn("trusted-public-keys", command)
            self.assertIn("require-sigs", command)
            self.assertNotIn("--no-check-sigs", command)
        self.assertEqual(result["payload_sha256"], digest)

    def test_large_fixture_is_excluded_from_the_existing_seed_scan(self):
        project = SCRIPT.parent
        packages = subprocess.check_output(
            [
                "bash",
                "-c",
                'source "$1"; scan_packages; printf "%s\\n" "${PACKAGES[@]}"',
                "test-scan",
                str(project / "common.sh"),
            ],
            text=True,
        ).splitlines()
        self.assertIn("chain-leaf", packages)
        self.assertNotIn("preview-multipart", packages)
        self.assertTrue((project / ".flox/pkgs/preview-multipart.nix").is_file())


class ClosureTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = pathlib.Path(self.temporary.name)
        self.raw = b"small deterministic fixture data"
        self.compressed = subprocess.check_output(["zstd", "-q", "-c"], input=self.raw)
        (self.directory / "raw").write_bytes(self.raw)
        (self.directory / "compressed").write_bytes(self.compressed)
        self.nar_hash = sanity.nix_sha256(self.directory / "raw")
        self.file_hash = sanity.nix_sha256(self.directory / "compressed")
        self.url = f"nar/{self.file_hash}.nar.zst"
        self.prefix = "cache/billlevine/"
        self.objects = {self.prefix + self.url: self.compressed}
        self.runner = object.__new__(sanity.Runner)
        self.runner.args = SimpleNamespace(
            catalog="billlevine", max_download_mib=1, timeout=2
        )
        self.runner.output = self.directory
        self.runner.get = lambda key, target: target.write_bytes(self.objects[key])
        self.runner.metadata = lambda key: (
            {"ContentLength": len(self.objects[key]), "VersionId": "version"}
            if key in self.objects
            else None
        )

    def add_narinfo(self, path, references="", **changes):
        fields = {
            "StorePath": path,
            "URL": self.url,
            "Compression": "zstd",
            "FileHash": "sha256:" + self.file_hash,
            "FileSize": str(len(self.compressed)),
            "NarHash": "sha256:" + self.nar_hash,
            "NarSize": str(len(self.raw)),
            "References": references,
            "Sig": "floxhub_preview-1:signature",
        }
        fields.update(changes)
        content = "".join(f"{key}: {value}\n" for key, value in fields.items())
        self.objects[self.prefix + sanity.narinfo_name(path)] = content.encode()

    def verify(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return self.runner.verify_closure(B, "closure")

    def test_entire_reference_closure_and_shared_nar_are_verified(self):
        self.add_narinfo(A)
        self.add_narinfo(B, references=A.removeprefix("/nix/store/"))
        result = self.verify()
        self.assertEqual(result["paths"], 2)
        self.assertEqual(result["nar_objects"], 1)
        self.assertEqual(result["compressed_bytes_verified"], len(self.compressed))

    def test_missing_referenced_narinfo_fails(self):
        self.add_narinfo(B, references=A.removeprefix("/nix/store/"))
        with self.assertRaisesRegex(sanity.CheckFailed, "Missing closure narinfo"):
            self.verify()

    def test_corrupt_compressed_object_fails_hash_check(self):
        self.add_narinfo(B)
        original = self.objects[self.prefix + self.url]
        self.objects[self.prefix + self.url] = b"x" + original[1:]
        with self.assertRaisesRegex(sanity.CheckFailed, "Compressed NAR hash"):
            self.verify()

    def test_shared_nar_metadata_must_agree_for_every_narinfo(self):
        self.add_narinfo(A, NarHash="sha256:" + "0" * 52)
        self.add_narinfo(B, references=A.removeprefix("/nix/store/"))
        with self.assertRaisesRegex(sanity.CheckFailed, "Inconsistent metadata"):
            self.verify()

    def test_raw_crlf_narinfo_is_rejected_before_normalization(self):
        self.add_narinfo(B)
        key = self.prefix + sanity.narinfo_name(B)
        self.objects[key] = self.objects[key].replace(b"\n", b"\r\n")
        with self.assertRaisesRegex(sanity.CheckFailed, "LF-terminated"):
            self.verify()

    def test_incorrect_uncompressed_hash_and_size_fail(self):
        self.add_narinfo(B, NarHash="sha256:" + "0" * 52)
        with self.assertRaisesRegex(sanity.CheckFailed, "NarHash mismatch"):
            self.verify()

    def test_decompression_output_is_limited_by_declared_size(self):
        self.add_narinfo(B, NarSize="1")
        with self.assertRaisesRegex(sanity.CheckFailed, "decompression/size mismatch"):
            self.verify()


if __name__ == "__main__":
    unittest.main()
