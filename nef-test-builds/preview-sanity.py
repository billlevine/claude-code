#!/usr/bin/env python3
"""Check current preview publishes, with an opt-in multipart fixture."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shutil
import subprocess
import sys
import time
from urllib.parse import urlparse
from urllib.request import Request, urlopen


ACCOUNT = "299504427981"
FLAG = "FLOXHUB_PUBLISHER_SERVER_SIDE_COPY"
BUCKET = "floxhub-catalog-publisher-egress-store-preview"
INGRESS_BUCKET = "floxhub-catalog-publisher-ingress-store-preview"
MULTIPART_PACKAGE = "preview-multipart"
MULTIPART_THRESHOLD = 64 * 1024**2
PAYLOAD_SIZE = 128 * 1024**2
PAYLOAD_SHA256 = "95d22260fd622b29571598ebb72cb51562c447470e2e3d0bdfc8bc78242de4e9"
GROUP = "/aws/ecs/catalog-publisher/catalog_publisher"
STORE_PATH = re.compile(r"/nix/store/[0-9a-df-np-sv-z]{32}-[A-Za-z0-9+._?=-]+")
NAR_URL = re.compile(r"nar/([0-9a-df-np-sv-z]{52})\.nar\.zst")


class CheckFailed(Exception):
    pass


def narinfo_name(path):
    if not STORE_PATH.fullmatch(path):
        raise CheckFailed(f"Invalid store path: {path}")
    return path.removeprefix("/nix/store/").split("-", 1)[0] + ".narinfo"


def parse_narinfo(text):
    if not text.endswith("\n") or "\r" in text:
        raise CheckFailed("Narinfo must contain LF-terminated fields")
    fields = {"Sig": []}
    for line in text[:-1].split("\n"):
        name, separator, value = line.partition(":")
        if not name or not separator or not value.startswith(" "):
            raise CheckFailed("Malformed narinfo field")
        value = value[1:]
        if name == "Sig":
            fields["Sig"].append(value)
        elif name in fields:
            raise CheckFailed(f"Duplicate narinfo field: {name}")
        else:
            fields[name] = value
    return fields


def preview_routes(config):
    expected = {
        "catalog_url": "api.preview.flox.dev",
        "floxhub_url": "hub.preview.flox.dev",
    }
    routes = {}
    for name, host in expected.items():
        match = re.search(rf'^\s*{name}\s*=\s*"([^"\n]+)"\s*$', config, re.M)
        value = match[1] if match else ""
        parsed = urlparse(value)
        if (parsed.scheme, parsed.netloc, parsed.path) != ("https", host, "/"):
            raise CheckFailed(f"Effective {name} is not preview: {value!r}")
        routes[name] = value
    return routes


def check_deployment(account, revision, definition, tasks):
    if account != ACCOUNT:
        raise CheckFailed(f"AWS account must be preview ({ACCOUNT}), got {account}")
    containers = definition["containerDefinitions"]
    publisher = next(c for c in containers if c["name"] == "catalog_publisher")
    flag = {e["name"]: e["value"] for e in publisher.get("environment", [])}.get(FLAG)
    if flag != "true":
        raise CheckFailed(f"Running task definition needs {FLAG}=true")
    if not tasks:
        raise CheckFailed("Preview publisher has no running tasks")
    for task in tasks:
        if task["taskDefinitionArn"] != revision or task["lastStatus"] != "RUNNING":
            raise CheckFailed(
                "Publisher rollout is in progress; retry after it finishes"
            )
        for override in task.get("overrides", {}).get("containerOverrides", []):
            if override["name"] == "catalog_publisher":
                values = {
                    e["name"]: e["value"] for e in override.get("environment", [])
                }
                if FLAG in values and values[FLAG] != "true":
                    raise CheckFailed("Task override disables server-side copy")
    return {t["taskArn"].rsplit("/", 1)[1] for t in tasks}


def publish_evidence(events, path, catalog, package, task_ids):
    copy = re.compile(rf"Copying (\d+) of (\d+) paths of {re.escape(path)} server-side")
    callback = f"/catalogs/{catalog}/packages/{package}/builds"
    copies = {}
    for event in sorted(events, key=lambda e: e["timestamp"]):
        stream, message = event["logStreamName"], event["message"]
        if stream.rsplit("/", 1)[-1] not in task_ids:
            continue
        if path in message and "streaming instead" in message:
            raise CheckFailed(f"Publisher fell back to streaming for {path}")
        match = copy.search(message)
        if match:
            copies[stream] = {
                "missing_paths": int(match[1]),
                "closure_paths": int(match[2]),
            }
        if stream in copies and callback in message and "HTTP Request: PUT " in message:
            if '"HTTP/1.1 200 OK"' not in message:
                raise CheckFailed(
                    f"Catalog update failed for {catalog}/{package}: {message}"
                )
            return copies[stream]
    return None


def check_preserved(before, after):
    changed = [key for key, metadata in before.items() if after.get(key) != metadata]
    if changed:
        raise CheckFailed("Existing egress objects changed: " + ", ".join(changed))


def multipart_parts(size, metadata):
    if size <= MULTIPART_THRESHOLD:
        raise CheckFailed(
            "Compressed root NAR does not exceed the 64 MiB multipart threshold"
        )
    count = metadata.get("PartsCount")
    if not isinstance(count, int) or count < 2:
        raise CheckFailed("S3 did not confirm multiple parts for the copied root NAR")
    return count


def nix_sha256(path):
    result = subprocess.run(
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
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return result.stdout.strip()


def check_nar(compressed, restored, size, expected_hash, timeout):
    def limit_output():
        _, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        maximum = size + 1 if hard == resource.RLIM_INFINITY else min(size + 1, hard)
        resource.setrlimit(resource.RLIMIT_FSIZE, (maximum, maximum))

    try:
        with restored.open("wb") as output:
            result = subprocess.run(
                ["zstd", "-dc", str(compressed)],
                stdout=output,
                stderr=subprocess.PIPE,
                timeout=timeout,
                preexec_fn=limit_output,
            )
        if result.returncode or restored.stat().st_size != size:
            raise CheckFailed(f"NAR decompression/size mismatch: {compressed.name}")
        if expected_hash != "sha256:" + nix_sha256(restored):
            raise CheckFailed(f"Uncompressed NarHash mismatch: {compressed.name}")
    finally:
        restored.unlink(missing_ok=True)


class Runner:
    def __init__(self, args):
        self.args = args
        self.project = args.project_dir.expanduser().resolve()
        self.output = (
            args.run_dir.expanduser().resolve()
            if args.run_dir
            else (
                self.project
                / "seed-runs"
                / (
                    time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                    + f"-preview-sanity-{os.getpid()}"
                )
            )
        )
        self.cli_env = os.environ.copy()
        self.cli_env.update(
            {
                "FLOX_CONFIG_DIR": str(args.flox_config_dir.expanduser()),
                "FLOX_CATALOG_URL": "https://api.preview.flox.dev/",
                "FLOX_FLOXHUB_URL": "https://hub.preview.flox.dev/",
                "FLOX_API_URL": "https://api.preview.flox.dev/web-bff",
                "FLOX_EM_URL": "https://api.preview.flox.dev/floxem",
                "FLOX_UI_URL": "https://hub.preview.flox.dev/",
                "_FLOX_FLOXHUB_GIT_URL": "https://api.preview.flox.dev/floxem-gitolite",
            }
        )
        self.task_ids = set()
        self.report = {
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "checks": [],
            "limits": [
                "No deployment changes, fault injection or streaming comparison.",
            ],
        }
        if not args.multipart:
            self.report["limits"].extend(
                [
                    "Signatures are checked for presence, not cryptographically verified.",
                    "No multipart copy or isolated-store install is performed.",
                ]
            )

    def run(self, command, *, cli=False, log=None):
        result = subprocess.run(
            command,
            cwd=self.project,
            env=self.cli_env if cli else None,
            capture_output=True,
            text=True,
            timeout=self.args.timeout,
        )
        if log:
            (self.output / log).write_text(result.stdout + result.stderr)
        if result.returncode:
            detail = result.stderr.strip()[-1800:]
            raise CheckFailed(
                f"Command failed ({result.returncode}): {command[0]}: {detail}"
            )
        return result.stdout

    def authenticated(self, arguments, *, log=None):
        helper = self.args.floxhub_dir.expanduser().resolve() / "share" / "aws_auth.sh"
        command = [
            "bash",
            "-c",
            'set -euo pipefail; source "$1"; '
            'detect_aws_account_id preview; shift; run_aws "$@"',
            "preview-sanity",
            str(helper),
            *map(str, arguments),
        ]
        return self.run(command, log=log)

    def aws(self, *arguments):
        output = self.authenticated(
            [
                "aws",
                *arguments,
                "--region",
                "us-east-1",
                "--output",
                "json",
                "--no-cli-pager",
            ]
        )
        return json.loads(output) if output.strip() else None

    def preview_store(self, root):
        token = self.run(["flox", "auth", "token"], cli=True).strip()
        request = Request(
            "https://api.preview.flox.dev/catalog/api/v1/catalog/store",
            data=json.dumps({"outpaths": [root]}).encode(),
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urlopen(request, timeout=self.args.timeout) as response:
            items = json.load(response)["items"][root]
        expected = f"s3://{BUCKET}/cache/{self.args.catalog}"
        matches = [
            item
            for item in items
            if item.get("url") == expected
            and item.get("catalog") == self.args.catalog
            and item.get("package") == MULTIPART_PACKAGE
        ]
        if len(matches) != 1:
            raise CheckFailed("Catalog store-info has no unique preview fixture record")
        item = matches[0]
        keys = item["public_keys"]
        if (
            item["url"] != expected
            or not keys
            or not all(key.startswith("floxhub_preview-1:") for key in keys)
        ):
            raise CheckFailed(
                "Catalog store-info did not return the preview store and signing keys"
            )
        result = {"url": item["url"], "public_keys": keys}
        self.save("multipart-store.json", result)
        return result

    def restore_isolated(self, root):
        source = self.preview_store(root)
        directory = self.output / "multipart-isolated-store"
        directory.mkdir()
        target = "local?root=" + str(directory)
        options = [
            "--option",
            "trusted-public-keys",
            " ".join(source["public_keys"]),
            "--option",
            "require-sigs",
            "true",
        ]
        self.authenticated(
            [
                "nix",
                "--extra-experimental-features",
                "nix-command",
                "copy",
                "--from",
                source["url"],
                "--to",
                target,
                *options,
                root,
            ],
            log="multipart-install.log",
        )
        self.run(
            [
                "nix",
                "--extra-experimental-features",
                "nix-command",
                "store",
                "verify",
                "--store",
                target,
                *options,
                "--recursive",
                root,
            ],
            log="multipart-store-verify.log",
        )
        payload = directory / root.removeprefix("/") / "payload.bin"
        digest = hashlib.sha256()
        with payload.open("rb") as stream:
            for block in iter(lambda: stream.read(1024**2), b""):
                digest.update(block)
        if (
            payload.stat().st_size != PAYLOAD_SIZE
            or digest.hexdigest() != PAYLOAD_SHA256
        ):
            raise CheckFailed("Installed multipart payload size/SHA256 mismatch")
        return {
            "store": target,
            "payload_bytes": PAYLOAD_SIZE,
            "payload_sha256": digest.hexdigest(),
            "signatures_and_contents": "verified",
        }

    def multipart(self, root, label, first, keys_before):
        fields = parse_narinfo(
            (self.output / label / narinfo_name(root)).read_bytes().decode()
        )
        key = self.key(fields["URL"])
        if (
            first["status"] != "server_side"
            or first["missing_paths"] == 0
            or key in keys_before
        ):
            reason = (
                "CLI duplicate guard"
                if first["status"] != "server_side"
                else "root NAR already existed"
            )
            print(f"SKIP multipart copy: {reason}")
            return {"status": "skipped", "reason": reason}
        size = int(fields["FileSize"])
        parts = self.aws(
            "s3api",
            "head-object",
            "--bucket",
            BUCKET,
            "--key",
            key,
            "--part-number",
            "1",
        )
        count = multipart_parts(size, parts)
        ingress = self.output / "multipart-ingress.nar.zst"
        metadata = self.aws(
            "s3api", "head-object", "--bucket", INGRESS_BUCKET, "--key", key
        )
        if metadata["ContentLength"] != size:
            raise CheckFailed("Ingress and egress compressed NAR sizes differ")
        try:
            self.aws(
                "s3api", "get-object", "--bucket", INGRESS_BUCKET, "--key", key, ingress
            )
            ingress_hash = "sha256:" + nix_sha256(ingress)
            if ingress.stat().st_size != size or ingress_hash != fields["FileHash"]:
                raise CheckFailed(
                    "Ingress and verified egress compressed SHA256 differ"
                )
        finally:
            ingress.unlink(missing_ok=True)
        restored = self.restore_isolated(root)
        result = {
            "status": "pass",
            "parts_count": count,
            "compressed_bytes": size,
            "ingress_and_egress_sha256": ingress_hash,
            "clean_install": restored,
        }
        self.save("multipart.json", result)
        print(
            f"PASS multipart copy: {count} parts; ingress equals egress; clean signed install verified"
        )
        return result

    def save(self, filename, data):
        (self.output / filename).write_text(json.dumps(data, indent=2) + "\n")

    def preflight(self):
        for program in ("aws", "bash", "flox", "git", "nix", "zstd"):
            if not shutil.which(program):
                raise CheckFailed(f"Required command not found: {program}")
        if not self.project.is_dir():
            raise CheckFailed("--project-dir must be an existing NEF project directory")
        if not (self.args.floxhub_dir.expanduser() / "share" / "aws_auth.sh").is_file():
            raise CheckFailed("--floxhub-dir must point to a FloxHub checkout")
        routes = preview_routes(self.run(["flox", "config", "--list"], cli=True))
        self.report["source"] = {
            "project": str(self.project),
            "commit": self.run(["git", "rev-parse", "HEAD"]).strip(),
            "flox_version": self.run(["flox", "--version"], cli=True).strip(),
        }
        identity = self.aws("sts", "get-caller-identity")
        if identity["Account"] != ACCOUNT:
            raise CheckFailed(f"AWS identity is not preview: {identity['Account']}")
        service = self.aws(
            "ecs",
            "describe-services",
            "--cluster",
            "floxhub-ecs-preview",
            "--services",
            "catalog-publisher",
        )["services"][0]
        if any(d.get("rolloutState") != "COMPLETED" for d in service["deployments"]):
            raise CheckFailed("Publisher rollout has not completed")
        revision = service["taskDefinition"]
        definition = self.aws(
            "ecs", "describe-task-definition", "--task-definition", revision
        )["taskDefinition"]
        arns = self.aws(
            "ecs",
            "list-tasks",
            "--cluster",
            "floxhub-ecs-preview",
            "--service-name",
            "catalog-publisher",
        )["taskArns"]
        tasks = (
            self.aws(
                "ecs",
                "describe-tasks",
                "--cluster",
                "floxhub-ecs-preview",
                "--tasks",
                *arns,
            )["tasks"]
            if arns
            else []
        )
        self.task_ids = check_deployment(
            identity["Account"], revision, definition, tasks
        )
        self.report["preflight"] = {
            "account": identity["Account"],
            "routes": routes,
            "task_definition": revision,
            "task_ids": sorted(self.task_ids),
            "flag": True,
        }
        self.save("preflight.json", self.report["preflight"])
        print(f"PASS preview preflight: {revision.rsplit('/', 1)[-1]}, flag=true")

    def key(self, name):
        return f"cache/{self.args.catalog}/{name}"

    def metadata(self, key):
        try:
            value = self.aws("s3api", "head-object", "--bucket", BUCKET, "--key", key)
        except CheckFailed as error:
            if any(
                code in str(error) for code in ("(404)", "(NotFound)", "(NoSuchKey)")
            ):
                return None
            raise
        return {
            name: value.get(name)
            for name in (
                "ContentLength",
                "ETag",
                "LastModified",
                "VersionId",
                "ContentType",
            )
        }

    def object_keys(self):
        return set(
            self.aws(
                "s3api",
                "list-objects-v2",
                "--bucket",
                BUCKET,
                "--prefix",
                self.key(""),
                "--query",
                "Contents[].Key",
            )
            or []
        )

    def get(self, key, destination):
        self.aws("s3api", "get-object", "--bucket", BUCKET, "--key", key, destination)

    def verify_closure(self, root, label):
        queue, visited, objects, nar_keys = [root], set(), {}, {}
        downloaded, inflated = 0, 0
        directory = self.output / label
        directory.mkdir()
        while queue:
            path = queue.pop()
            if path in visited:
                continue
            visited.add(path)
            name = narinfo_name(path)
            narinfo_file = directory / name
            narinfo_key = self.key(name)
            metadata = self.metadata(narinfo_key)
            if metadata is None:
                raise CheckFailed(f"Missing closure narinfo: {path}")
            self.get(narinfo_key, narinfo_file)
            fields = parse_narinfo(narinfo_file.read_bytes().decode())
            if fields.get("StorePath") != path:
                raise CheckFailed(f"Narinfo does not name requested path: {path}")
            if not any(sig.startswith("floxhub_preview-1:") for sig in fields["Sig"]):
                raise CheckFailed(f"Preview signature missing: {path}")
            for ref in fields.get("References", "").split():
                reference = "/nix/store/" + ref
                narinfo_name(reference)
                queue.append(reference)
            url = fields.get("URL", "")
            match = NAR_URL.fullmatch(url)
            if (
                not match
                or fields.get("FileHash") != "sha256:" + match[1]
                or fields.get("Compression") != "zstd"
            ):
                raise CheckFailed(f"Unexpected compressed NAR metadata: {path}")
            nar_key = self.key(url)
            nar_metadata = self.metadata(nar_key)
            if nar_metadata is None:
                raise CheckFailed(f"Missing NAR: {nar_key}")
            objects[narinfo_key], objects[nar_key] = metadata, nar_metadata
            size, nar_size = int(fields["FileSize"]), int(fields["NarSize"])
            facts = (size, nar_size, fields.get("NarHash"))
            if size <= 0 or nar_size <= 0 or size != nar_metadata["ContentLength"]:
                raise CheckFailed(f"FileSize/NarSize mismatch: {path}")
            if nar_key in nar_keys:
                if nar_keys[nar_key] != facts:
                    raise CheckFailed(f"Inconsistent metadata for shared NAR: {path}")
                continue
            nar_keys[nar_key] = facts
            downloaded += size
            inflated += nar_size
            if (
                downloaded > self.args.max_download_mib * 1024**2
                or inflated > 512 * 1024**2
            ):
                raise CheckFailed(
                    "Closure exceeds the small-test download/uncompressed limit"
                )
            compressed = directory / (match[1] + ".nar.zst")
            self.get(nar_key, compressed)
            if compressed.stat().st_size != size or nix_sha256(compressed) != match[1]:
                raise CheckFailed(f"Compressed NAR hash/size mismatch: {path}")
            check_nar(
                compressed,
                directory / (match[1] + ".nar"),
                nar_size,
                fields.get("NarHash"),
                self.args.timeout,
            )
            compressed.unlink()
        result = {
            "root": root,
            "paths": len(visited),
            "nar_objects": len(nar_keys),
            "compressed_bytes_verified": downloaded,
            "nar_keys": sorted(nar_keys),
            "objects": objects,
        }
        self.save(label + ".json", result)
        print(
            f"PASS {label}: {len(visited)} paths, {downloaded} compressed bytes verified"
        )
        return result

    def wait_for_publish(self, path, package, started, label):
        deadline = time.monotonic() + self.args.timeout
        while time.monotonic() < deadline:
            events = self.aws(
                "logs",
                "filter-log-events",
                "--log-group-name",
                GROUP,
                "--start-time",
                started,
            )["events"]
            self.save(label + ".cloudwatch.json", events)
            evidence = publish_evidence(
                events, path, self.args.catalog, package, self.task_ids
            )
            if evidence is not None:
                return evidence
            time.sleep(min(3, max(0, deadline - time.monotonic())))
        raise CheckFailed(
            f"No matching server-side completion within timeout: {package}"
        )

    def publish(self, package, path, label):
        started = int(time.time() * 1000)
        self.run(
            ["flox", "publish", "-o", self.args.catalog, package],
            cli=True,
            log=label + ".publish.log",
        )
        output = (self.output / (label + ".publish.log")).read_text()
        if "Package already published." in output:
            print(f"SKIP {label}: CLI duplicate guard; publisher was not invoked")
            return {"status": "cli_duplicate_guard"}
        evidence = self.wait_for_publish(path, package, started, label)
        evidence["status"] = "server_side"
        print(
            f"PASS {label}: server-side mode; {evidence['missing_paths']} missing paths"
        )
        return evidence

    def package(self, package):
        self.run(["flox", "build", package], cli=True, log=package + ".build.log")
        path = str((self.project / ("result-" + package)).resolve(strict=True))
        narinfo_name(path)
        keys_before = self.object_keys()
        local = json.loads(
            self.run(
                [
                    "nix",
                    "--extra-experimental-features",
                    "nix-command",
                    "path-info",
                    "--json",
                    "--json-format",
                    "1",
                    "--recursive",
                    path,
                ]
            )
        )
        paths = list(local) if isinstance(local, dict) else [p["path"] for p in local]
        existing = {}
        for item in paths:
            key = self.key(narinfo_name(item))
            if key in keys_before:
                metadata = self.metadata(key)
                existing[key] = metadata
        first = self.publish(package, path, package + "-first")
        closure = self.verify_closure(path, package + "-first")
        check_preserved(
            existing, {key: closure["objects"].get(key) for key in existing}
        )
        new_nars = sorted(set(closure["nar_keys"]) - keys_before)
        repeat = self.publish(package, path, package + "-repeat")
        if repeat["status"] == "server_side" and repeat["missing_paths"] != 0:
            raise CheckFailed(f"Republish still reports missing paths: {package}")
        after = {key: self.metadata(key) for key in closure["objects"]}
        check_preserved(closure["objects"], after)
        check = {
            "package": package,
            "path": path,
            "first": first,
            "repeat": repeat,
            "new_nar_objects": new_nars,
            "verified_paths": closure["paths"],
        }
        if getattr(self.args, "multipart", False):
            check["multipart"] = self.multipart(
                path, package + "-first", first, keys_before
            )
        self.report["checks"].append(check)
        print(
            f"PASS {package}: integrity verified; {len(new_nars)} new NAR objects; "
            "republish preserved egress"
        )

    def execute(self):
        try:
            self.output.mkdir(parents=True, exist_ok=False)
        except OSError as error:
            print(
                f"FAIL: Cannot create a new evidence directory: {error}",
                file=sys.stderr,
            )
            return 1
        print(f"Evidence: {self.output}")
        try:
            self.preflight()
            if self.args.check_only:
                self.report["mode"] = "preflight only"
            elif self.args.verify_only:
                for index, path in enumerate(self.args.store_path):
                    self.report["checks"].append(
                        self.verify_closure(path, f"verify-{index}")
                    )
                self.report["mode"] = "read-only closure verification"
            else:
                for package in self.args.packages:
                    self.package(package)
                copied = sum(
                    len(c["new_nar_objects"])
                    for c in self.report["checks"]
                    if c["first"]["status"] == "server_side"
                )
                statuses = [
                    c[step]["status"]
                    for c in self.report["checks"]
                    for step in ("first", "repeat")
                ]
                self.report["server_side_publishes"] = statuses.count("server_side")
                self.report["cli_duplicate_guard_publishes"] = statuses.count(
                    "cli_duplicate_guard"
                )
                self.report["publisher_coverage"] = (
                    "server-side completion observed"
                    if "server_side" in statuses
                    else "skipped: CLI duplicate guard"
                )
                self.report["new_copy_coverage"] = (
                    "new NAR objects" if copied else "warm only"
                )
                if getattr(self.args, "multipart", False) and any(
                    c["multipart"]["status"] != "pass" for c in self.report["checks"]
                ):
                    raise CheckFailed(
                        "Multipart copy coverage skipped; a fresh root NAR is required"
                    )
                if self.args.require_new_copy and not copied:
                    raise CheckFailed(
                        "Warm-only run: select a new committed build to exercise copying"
                    )
            self.report["result"] = "pass"
            return 0
        except (
            CheckFailed,
            subprocess.SubprocessError,
            OSError,
            KeyError,
            ValueError,
        ) as error:
            self.report.update(result="fail", error=str(error))
            print(f"FAIL: {error}", file=sys.stderr)
            return 1
        finally:
            self.report["finished_at"] = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
            )
            self.save("summary.json", self.report)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    parser.add_argument(
        "packages",
        nargs="*",
        default=[],
        help="existing NEF package names to build and publish sequentially",
    )
    parser.add_argument(
        "--project-dir",
        type=Path,
        default=Path(__file__).resolve().parent,
        help="clean project whose source revisions are available at its remote",
    )
    parser.add_argument(
        "--floxhub-dir",
        type=Path,
        default=os.environ.get("FLOXHUB_REPO"),
        help="FloxHub checkout containing share/aws_auth.sh",
    )
    parser.add_argument(
        "--flox-config-dir",
        type=Path,
        default=Path.home() / ".config" / "flox-preview",
        help="CLI config directory; service endpoints are set to preview for children",
    )
    parser.add_argument(
        "--catalog", default="billlevine", help="preview catalog receiving publishes"
    )
    parser.add_argument(
        "--run-dir", type=Path, help="new evidence directory; defaults to seed-runs/"
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=180,
        help="seconds per command and for background-completion polling",
    )
    parser.add_argument(
        "--max-download-mib",
        type=int,
        default=None,
        help="compressed closure limit: 128 MiB, or 256 with --multipart; uncompressed: 512 MiB",
    )
    parser.add_argument(
        "--multipart",
        action="store_true",
        help="publish only the opt-in 128 MiB fixture; require multipart and clean install",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the plan without commands or writes",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check-only", action="store_true", help="run read-only deployment preflight"
    )
    mode.add_argument(
        "--verify-only",
        action="store_true",
        help="preflight and verify existing egress paths",
    )
    parser.add_argument(
        "--store-path",
        action="append",
        default=[],
        help="root store path for --verify-only; repeat for multiple roots",
    )
    parser.add_argument(
        "--require-new-copy",
        action="store_true",
        help="fail if all verified NAR objects already existed before publishing",
    )
    args = parser.parse_args(argv)
    if args.multipart:
        if args.packages and args.packages != [MULTIPART_PACKAGE]:
            parser.error("--multipart selects only preview-multipart")
        if args.verify_only or args.check_only:
            parser.error("--multipart requires a publish run")
        args.packages = [MULTIPART_PACKAGE]
    else:
        args.packages = args.packages or ["chain-leaf"]
        if MULTIPART_PACKAGE in args.packages:
            parser.error("Use --multipart to select the large fixture")
    if args.max_download_mib is None:
        args.max_download_mib = 256 if args.multipart else 128
    if not re.fullmatch(r"[A-Za-z0-9_-]+", args.catalog):
        parser.error("Invalid catalog")
    if args.timeout < 1 or args.max_download_mib < 1:
        parser.error("Timeout and download limit must be positive")
    if args.verify_only and not args.store_path:
        parser.error("--verify-only requires --store-path")
    if args.store_path and not args.verify_only:
        parser.error("--store-path requires --verify-only")
    if args.require_new_copy and (args.verify_only or args.check_only):
        parser.error("--require-new-copy applies only to publish runs")
    if any(not re.fullmatch(r"[A-Za-z0-9_-]+", p) for p in args.packages):
        parser.error("Invalid package name")
    if args.dry_run:
        print("Target: preview AWS account " + ACCOUNT)
        print("Project: " + str(args.project_dir))
        if args.multipart:
            print(
                f"Opt-in multipart: {args.max_download_mib} MiB compressed closure limit; "
                "ingress comparison and empty isolated signed restore"
            )
        print(
            "Read-only preflight: effective CLI routes, AWS identity, running ECS flag"
        )
        if args.verify_only:
            print(
                "Read-only egress closure verification: " + ", ".join(args.store_path)
            )
        elif not args.check_only:
            print(
                "Build, publish, verify closure, republish, check preservation: "
                + ", ".join(args.packages)
            )
        print("No commands run and no files written")
        return 0
    if args.floxhub_dir is None:
        parser.error("Pass --floxhub-dir or set FLOXHUB_REPO")
    return Runner(args).execute()


if __name__ == "__main__":
    sys.exit(main())
