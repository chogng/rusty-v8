"""Exercise producer outputs, version gates and complete-release verification."""

import base64
import contextlib
import gzip
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from build.lib.v8 import load_v8_lock
from build.v8.release import (
    BUILD_TARGETS,
    ROOT,
    checksum_name,
    prepare_windows_tools,
    provenance_name,
    release_metadata,
    stage_outputs,
    stage_pair,
    upstream_toolchain,
    verify_release,
    verify_staged,
)
from build.v8.reuse import (
    WORKFLOW,
    _producer,
    _recipe,
    ancestor_changes,
    compatible,
    sources,
)


class StagedReuseTests(unittest.TestCase):
    def test_target_scoped_build_inputs(self):
        gnu = "x86_64-unknown-linux-gnu"
        arm = "aarch64-unknown-linux-gnu"
        shared = "        cargo_command=build\n"
        block = (
            '        if [[ "$TARGET" == x86_64-unknown-linux-gnu ]]; then\n'
            "          # Use the target sysroot.\n"
            "          python -B build/linux/sysroot_scripts/install-sysroot.py --arch=amd64\n"
            '          export GN_ARGS="$GN_ARGS use_sysroot=true"\n'
            "        fi\n"
        )
        self.assertEqual(_recipe(block + shared, arm), shared)
        self.assertNotEqual(_recipe(block + shared, gnu), shared)
        self.assertNotEqual(_recipe(block + shared, arm), _recipe(block, arm))
        self.assertNotEqual(_recipe(block.replace("==", "!="), arm), "")
        self.assertNotEqual(_recipe(block.replace("then", "then exit 1"), arm), "")

    def test_ignores_only_rechecked_gn_validation(self):
        script = "def validate_gn_args(): pass\ndef stage_pair(): return 1\n"
        self.assertEqual(_producer(script), _producer(script.replace("pass", "raise")))
        self.assertNotEqual(_producer(script), _producer(script.replace("1", "2")))

    def test_only_consumer_edits_can_cross_commits(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory):

            def git(*args):
                return subprocess.check_output(["git", *args], text=True).strip()

            def commit():
                git("add", ".")
                git(
                    "-c",
                    "user.name=test",
                    "-c",
                    "user.email=test@example.org",
                    "commit",
                    "-qm",
                    "test",
                )
                ancestor_changes.cache_clear()
                return git("rev-parse", "HEAD")

            self.addCleanup(ancestor_changes.cache_clear)
            git("init", "-q")
            Path("README.md").write_text("before")
            workflow = Path(WORKFLOW)
            workflow.parent.mkdir(parents=True)
            workflow.write_text("before")
            lock = Path("third_party/v8/runtime-lock.json")
            lock.parent.mkdir(parents=True)
            lock.write_text("previous")
            base = commit()
            lock.write_text("published")
            Path("README.md").write_text("after")
            consumer = commit()
            self.assertTrue(compatible(base, cross_branch=True))
            workflow.write_text("after")
            commit()
            self.assertTrue(compatible(base))
            self.assertFalse(compatible(base, cross_branch=True))
            Path("upstream-source-lock.json").write_text("new pin")
            producer = commit()
            self.assertFalse(compatible(base))
            self.assertTrue(compatible(producer))
            git("checkout", "-q", consumer)
            ancestor_changes.cache_clear()
            self.assertFalse(compatible(producer))

    @patch("build.v8.reuse.api")
    @patch("build.v8.reuse.compatible", return_value=True)
    def test_newest_unexpired_pair_per_target(self, check, api):
        run = {
            "status": "completed",
            "event": "workflow_dispatch",
            "path": WORKFLOW,
            "head_repository": {"full_name": "owner/repo"},
            "head_branch": "main",
            "head_sha": "older",
        }
        api.side_effect = [
            {
                "workflow_runs": [
                    dict(run, id=5, head_branch="other"),
                    dict(run, id=4, status="in_progress"),
                    dict(run, id=3),
                    dict(run, id=2),
                    dict(run, id=1),
                ]
            },
            {
                "artifacts": [
                    {"name": "mac", "expired": False},
                    {"name": "gnu", "expired": True},
                ]
            },
            {
                "artifacts": [
                    {"name": "mac", "expired": False},
                    {"name": "gnu", "expired": False},
                ]
            },
        ]
        self.assertEqual(
            sources("owner/repo", "main", "new", "6", {"gnu": "gnu", "mac": "mac"}),
            {"mac": "3", "gnu": "2"},
        )
        self.assertEqual(api.call_count, 3)

    @patch("build.v8.reuse.api")
    @patch("build.v8.reuse.compatible")
    def test_cross_branch_only_fills_missing_targets_from_successful_ancestors(
        self, check, api
    ):
        run = {
            "status": "completed",
            "conclusion": "success",
            "event": "workflow_dispatch",
            "path": WORKFLOW,
            "head_repository": {"full_name": "owner/repo"},
            "head_branch": "merged",
            "head_sha": "ancestor",
        }
        mac = {"name": "mac", "expired": False}
        gnu = {"name": "gnu", "expired": False}
        api.side_effect = [
            {"workflow_runs": [dict(run, id=6, head_branch="main", head_sha="new")]},
            {"artifacts": [mac]},
            {
                "workflow_runs": [
                    dict(run, id=5, head_repository={"full_name": "fork/repo"}),
                    dict(run, id=4, conclusion="failure"),
                    dict(run, id=3, head_sha="unmerged"),
                    dict(run, id=2),
                ]
            },
            {"artifacts": [mac, gnu]},
        ]
        check.side_effect = [False, True]
        self.assertEqual(
            sources("owner/repo", "main", "new", "7", {"gnu": "gnu", "mac": "mac"}),
            {"mac": "6", "gnu": "2"},
        )
        self.assertIn("status=success", api.call_args_list[2].args[0])
        self.assertIn("/runs/2/artifacts", api.call_args.args[0])
        check.assert_called_with("ancestor", "gnu", cross_branch=True)

    @patch("build.v8.reuse.api")
    def test_tag_never_uses_an_ancestor(self, api):
        api.return_value = {
            "workflow_runs": [
                {
                    "id": 1,
                    "status": "completed",
                    "event": "workflow_dispatch",
                    "path": WORKFLOW,
                    "head_repository": {"full_name": "owner/repo"},
                    "head_sha": "older",
                }
            ]
        }
        self.assertEqual(sources("owner/repo", "", "new", "2", {"mac": "mac"}), {})


class V8ReleaseTests(unittest.TestCase):
    def test_producer_has_no_product_checkout_or_business_workspace(self):
        manifest = __import__("tomllib").loads((ROOT / "Cargo.toml").read_text())
        self.assertEqual(manifest["workspace"]["members"], ["probe"])
        self.assertFalse((ROOT / "build-inputs.json").exists())
        for path in (ROOT / ".github/workflows").glob("*.yml"):
            self.assertNotRegex(path.read_text(), r"repository: chogng/ash\s")
        import ast

        for path in (ROOT / "build").rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if (
                    isinstance(node, ast.ImportFrom)
                    and node.module
                    and node.module.startswith("build.")
                ):
                    module = ROOT.joinpath(*node.module.split("."))
                    self.assertTrue(
                        module.with_suffix(".py").is_file()
                        or (module / "__init__.py").is_file(),
                        (path, node.module),
                    )

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ash v8 release ")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.version = release_metadata()["version"]
        for name in (
            "Cargo.toml",
            "Cargo.lock",
            "third_party/v8/runtime-lock.json",
            "upstream-source-lock.json",
        ):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((ROOT / name).read_bytes())
        self.upstream = self.root / "upstream"
        self.upstream.mkdir()
        (self.upstream / "Cargo.toml").write_text(
            f'[package]\nname = "v8"\nversion = "{self.version}"\n'
        )
        (self.upstream / "rust-toolchain.toml").write_text(
            '[toolchain]\nchannel = "1.91.0"\n'
        )
        source_path = self.root / "upstream-source-lock.json"
        source = json.loads(source_path.read_text())
        update = self.upstream / "tools/clang/scripts/update.py"
        update.parent.mkdir(parents=True)
        update.write_text(f"PACKAGE_VERSION = {source['clangRevision']!r}\n")
        patch_name = "test_backport.patch"
        patch = self.root / "third_party/v8/patches" / patch_name
        patch.parent.mkdir(parents=True)
        patch.write_text(
            "--- a/orig/v8/base.txt\n+++ b/mod/v8/base.txt\n@@ -1 +1 @@\n-before\n+after\n",
            newline="\n",
        )
        source["patches"] = {patch_name: hashlib.sha256(patch.read_bytes()).hexdigest()}
        (self.upstream / "v8").mkdir()
        (self.upstream / "v8/base.txt").write_text("after\n")
        (self.upstream / ".gitmodules").write_text(
            '[submodule "tools/win"]\npath = tools/win\n'
            "url = https://example.invalid/tools/win\nupdate = none\n"
        )
        for arguments in (
            ["init", "--quiet"],
            ["add", "."],
            [
                "update-index",
                "--add",
                "--cacheinfo",
                f"160000,{source['windowsTools']['revision']},tools/win",
            ],
            [
                "-c",
                "user.name=V8 test",
                "-c",
                "user.email=v8@example.invalid",
                "commit",
                "--quiet",
                "-m",
                "Fixture source",
            ],
        ):
            subprocess.run(["git", "-C", str(self.upstream), *arguments], check=True)
        source["revision"] = subprocess.check_output(
            ["git", "-C", str(self.upstream), "rev-parse", "HEAD"], text=True
        ).strip()
        for name in source["windowsTools"]["files"]:
            path = self.upstream / "tools/win" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f"fixture {name}".encode())
            source["windowsTools"]["files"][name]["sha256"] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
        source_path.write_text(json.dumps(source))
        self.dist = self.root / "dist"

    def test_skipped_windows_submodule_uses_verified_visualizer_inputs(self):
        source_path = self.root / "upstream-source-lock.json"
        source = json.loads(source_path.read_text())
        pin = source["windowsTools"]
        cache = self.root / "third_party/.cache/v8/windows-tools" / pin["revision"]
        cache.mkdir(parents=True)
        for name, entry in pin["files"].items():
            path = self.upstream / "tools/win" / name
            encoded = base64.b64encode(path.read_bytes())
            (cache / (Path(name).name + ".base64")).write_bytes(encoded)
            entry["base64Sha256"] = hashlib.sha256(encoded).hexdigest()
            path.unlink()
        source_path.write_text(json.dumps(source))
        with self.assertRaisesRegex(ValueError, "visualizers"):
            upstream_toolchain(self.upstream, self.version, self.root)
        prepare_windows_tools(self.upstream, self.root)
        self.assertEqual(
            "1.91.0", upstream_toolchain(self.upstream, self.version, self.root)
        )
        # A cached transport blob cannot authorize different decoded content.
        pin["files"]["DebugVisualizers/absl.natvis"]["sha256"] = "0" * 64
        source_path.write_text(json.dumps(source))
        with self.assertRaisesRegex(ValueError, "content differs"):
            prepare_windows_tools(self.upstream, self.root)
        pin["files"]["DebugVisualizers/absl.natvis"]["sha256"] = hashlib.sha256(
            (self.upstream / "tools/win/DebugVisualizers/absl.natvis").read_bytes()
        ).hexdigest()
        source_path.write_text(json.dumps(source))
        (self.upstream / "tools/win/DebugVisualizers/absl.natvis").write_text("corrupt")
        with self.assertRaisesRegex(ValueError, "visualizers"):
            upstream_toolchain(self.upstream, self.version, self.root)
        pin["revision"] = "0" * 40
        source_path.write_text(json.dumps(source))
        with self.assertRaisesRegex(ValueError, "submodules"):
            upstream_toolchain(self.upstream, self.version, self.root)

    def write_source_output(self, target):
        source = json.loads((self.root / "upstream-source-lock.json").read_text())
        gn_out = self.upstream / "target" / target / "release" / "gn_out"
        compiler = gn_out.parent / "clang"
        (compiler / "bin").mkdir(parents=True)
        for stamp in ("cr_build_revision", "libclang_revision"):
            (compiler / stamp).write_text(source["clangRevision"])
        (compiler / "bin/libclang.dll").write_bytes(b"fixture library")
        (gn_out / "obj").mkdir(parents=True)
        (gn_out / "args.gn").write_text(
            "v8_enable_sandbox = true\nv8_enable_pointer_compression = true\n"
            "v8_enable_external_code_space = true\nuse_custom_libcxx = true\n"
            "v8_enable_partition_alloc = false\nis_debug = false\n"
            f"clang_base_path = {json.dumps(str(compiler))}\n"
        )
        with (gn_out / "args.gn").open("a") as args:
            if target == "aarch64-apple-darwin":
                args.write("v8_enable_webassembly = false\nv8_enable_maglev = false\n")
            if target.startswith("aarch64"):
                args.write('target_cpu = "arm64"\n')
            if target.endswith("-linux-gnu"):
                args.write("use_sysroot = true\n")
            if target.endswith("-musl"):
                args.write("use_musl = true\nrust_prebuilt_stdlib = false\n")
        library = "rusty_v8.lib" if target.endswith("msvc") else "librusty_v8.a"
        (gn_out / "obj" / library).write_bytes(b"archive for " + target.encode())
        (gn_out / "src_binding.rs").write_text("pub const V8_VALUE: u32 = 1;\n")
        return gn_out

    def stage_all(self):
        for target in BUILD_TARGETS:
            self.write_source_output(target)
            stage_pair(self.upstream, target, self.dist, self.root)

    def test_metadata_uses_exact_pins_and_rejects_wrong_release_tag(self):
        metadata = release_metadata(self.root, f"rusty-v8-v{self.version}-r2")
        with self.assertRaisesRegex(ValueError, "does not match"):
            release_metadata(self.root, f"rusty-v8-v{self.version}")
        matrix = json.loads(metadata["matrix"])["include"]
        self.assertEqual(set(load_v8_lock()), {row["target"] for row in matrix})
        self.assertEqual(7, len(matrix))
        self.assertEqual(
            ["aarch64-apple-darwin"],
            [
                row["target"]
                for row in matrix
                if row["target"].endswith("-apple-darwin")
            ],
        )
        arm_gnu = next(
            row for row in matrix if row["target"] == "aarch64-unknown-linux-gnu"
        )
        self.assertEqual("ubuntu-24.04", arm_gnu["runner"])
        self.assertEqual("link", arm_gnu["smoke"])
        with self.assertRaisesRegex(ValueError, "does not match"):
            release_metadata(self.root, "v1.0.0")
        manifest = self.root / "Cargo.toml"
        manifest.write_text(
            manifest.read_text().replace(f'v8 = "={self.version}"', 'v8 = "=0.0.0"')
        )
        with self.assertRaisesRegex(ValueError, "must agree"):
            release_metadata(self.root)

    def test_upstream_version_must_match_and_toolchain_comes_from_checkout(self):
        self.assertEqual(
            "1.91.0", upstream_toolchain(self.upstream, self.version, self.root)
        )
        with self.assertRaisesRegex(ValueError, "does not match"):
            upstream_toolchain(self.upstream, "0.0.0", self.root)

    def test_source_revision_and_rust_toolchain_are_enforced(self):
        toolchain = self.upstream / "rust-toolchain.toml"
        toolchain.write_text('[toolchain]\nchannel = "stable"\n')
        with self.assertRaisesRegex(ValueError, "differs from source lock"):
            upstream_toolchain(self.upstream, self.version, self.root)
        toolchain.write_text('[toolchain]\nchannel = "1.91.0"\n')
        path = self.root / "upstream-source-lock.json"
        pin = json.loads(path.read_text())
        pin["revision"] = "0" * 40
        path.write_text(json.dumps(pin))
        with self.assertRaisesRegex(ValueError, "differs from source lock"):
            upstream_toolchain(self.upstream, self.version, self.root)

    def test_stage_matches_consumer_names_and_produces_stable_compressed_bytes(self):
        for target, pair in load_v8_lock().items():
            with self.subTest(target=target):
                self.write_source_output(target)
                outputs = stage_pair(self.upstream, target, self.dist, self.root)
                archive = Path(outputs["archive"])
                self.assertEqual(pair.archive.name, archive.name)
                self.assertEqual(pair.binding.name, Path(outputs["binding"]).name)
                self.assertEqual(
                    b"archive for " + target.encode(),
                    gzip.decompress(archive.read_bytes()),
                )
                first = archive.read_bytes()
                stage_pair(self.upstream, target, self.dist, self.root)
                self.assertEqual(first, archive.read_bytes())
                self.assertEqual(
                    2, len((self.dist / checksum_name(target)).read_text().splitlines())
                )
                self.assertEqual(
                    {"tool": "python-gzip", "level": 6},
                    json.loads((self.dist / provenance_name(target)).read_text())[
                        "compression"
                    ],
                )

    def test_failed_parallel_compression_preserves_the_previous_complete_pair(self):
        target = "x86_64-unknown-linux-gnu"
        gn_out = self.write_source_output(target)
        outputs = stage_pair(self.upstream, target, self.dist, self.root)
        before = {path.name: path.read_bytes() for path in self.dist.iterdir()}
        library = gn_out / "obj/librusty_v8.a"
        library.write_bytes(b"new archive")
        binding = Path(outputs["binding"])

        def failed_compression(command, **kwargs):
            self.assertNotIn("GZIP", kwargs["env"])
            self.assertNotIn("PIGZ", kwargs["env"])
            kwargs["stdout"].write(b"partial compressed archive")
            raise subprocess.CalledProcessError(1, command)

        with (
            patch.dict(os.environ, {"GZIP": "-1", "PIGZ": "-9 --rsyncable"}),
            patch(
                "build.v8.release.subprocess.check_output", return_value="pigz 2.8\n"
            ),
            patch("build.v8.release.subprocess.run", side_effect=failed_compression),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            stage_outputs(
                library,
                binding,
                target,
                self.dist,
                {"builder": "cargo-gn"},
                self.root,
                pigz="test-pigz",
                compression_jobs=12,
            )
        self.assertEqual(
            before, {path.name: path.read_bytes() for path in self.dist.iterdir()}
        )
        with (
            patch(
                "build.v8.release.subprocess.check_output", return_value="pigz 2.7\n"
            ),
            self.assertRaisesRegex(ValueError, "pigz 2.8"),
        ):
            stage_outputs(
                library,
                binding,
                target,
                self.dist,
                {"builder": "cargo-gn"},
                self.root,
                pigz="test-pigz",
            )
        self.assertEqual(
            before, {path.name: path.read_bytes() for path in self.dist.iterdir()}
        )

    def test_verify_rejects_unknown_or_invalid_compression_provenance(self):
        self.stage_all()
        target = "x86_64-unknown-linux-gnu"
        path = self.dist / provenance_name(target)
        provenance = json.loads(path.read_text())
        for compression in (
            None,
            {"tool": "python-gzip", "level": 9},
            {"tool": "pigz", "level": 6, "version": "2.7", "jobs": 12},
            {"tool": "pigz", "level": 6, "version": "2.8", "jobs": 0},
        ):
            with self.subTest(compression=compression):
                path.write_text(json.dumps({**provenance, "compression": compression}))
                with self.assertRaisesRegex(
                    ValueError, "Invalid compression provenance"
                ):
                    verify_release(self.dist, "chogng/rusty-v8", self.root)
        self.assertFalse((self.dist / "runtime-lock.json").exists())

    def test_mac_requires_compact_engine(self):
        target = "aarch64-apple-darwin"
        args = self.write_source_output(target) / "args.gn"
        original = args.read_text()
        for feature in ("v8_enable_webassembly", "v8_enable_maglev"):
            args.write_text(original.replace(f"{feature} = false", f"{feature} = true"))
            with self.assertRaisesRegex(ValueError, feature):
                stage_pair(self.upstream, target, self.dist, self.root)

    def test_stage_rejects_incorrect_features_and_missing_or_empty_outputs(self):
        target = "x86_64-pc-windows-msvc"
        gn_out = self.write_source_output(target)
        args = gn_out / "args.gn"
        original = args.read_text()
        for feature in (
            "v8_enable_sandbox",
            "v8_enable_pointer_compression",
            "v8_enable_external_code_space",
            "use_custom_libcxx",
        ):
            args.write_text(original.replace(f"{feature} = true", f"{feature} = false"))
            with self.assertRaisesRegex(ValueError, feature):
                stage_pair(self.upstream, target, self.dist, self.root)
        args.write_text(
            original.replace(
                "v8_enable_partition_alloc = false", "v8_enable_partition_alloc = true"
            )
        )
        with self.assertRaisesRegex(ValueError, "v8_enable_partition_alloc"):
            stage_pair(self.upstream, target, self.dist, self.root)
        args.write_text(original)
        binding = gn_out / "src_binding.rs"
        binding.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "Missing or empty"):
            stage_pair(self.upstream, target, self.dist, self.root)
        binding.unlink()
        with self.assertRaisesRegex(ValueError, "Missing or empty"):
            stage_pair(self.upstream, target, self.dist, self.root)
        self.assertFalse(self.dist.exists())

    def test_verify_produces_complete_candidate_without_changing_consumer_lock(self):
        lock = self.root / "third_party/v8/runtime-lock.json"
        published = json.loads(lock.read_text())
        published["version"] = "1.0.0"
        published["source"]["release"] = "rusty-v8-v1.0.0"
        lock.write_text(json.dumps(published))
        before = lock.read_bytes()
        self.stage_all()
        candidate = verify_release(self.dist, "chogng/rusty-v8", self.root)
        pairs = load_v8_lock(candidate)
        self.assertEqual(set(BUILD_TARGETS), set(pairs))
        for pair in pairs.values():
            self.assertEqual(pair.version, self.version)
            self.assertTrue(
                pair.archive.url.startswith(
                    "https://github.com/chogng/rusty-v8/releases/"
                )
            )
        self.assertEqual(4 * len(pairs) + 1, len(list(self.dist.iterdir())))
        self.assertEqual(before, lock.read_bytes())

    def test_reject_host_glibc_before_reusing_gnu_archive(self):
        target = "x86_64-unknown-linux-gnu"
        gn_out = self.write_source_output(target)
        args = gn_out / "args.gn"
        args.write_text(args.read_text().replace("use_sysroot = true", ""))
        with self.assertRaisesRegex(ValueError, "use_sysroot"):
            stage_pair(self.upstream, target, self.dist, self.root)

    def test_reuse_checks_one_target_independently(self):
        target = "x86_64-unknown-linux-gnu"
        self.write_source_output(target)
        stage_pair(self.upstream, target, self.dist, self.root)
        verify_staged(self.dist, target, self.root)
        with self.assertRaisesRegex(ValueError, "staged files"):
            verify_staged(self.dist, "aarch64-unknown-linux-gnu", self.root)
        path = self.dist / provenance_name(target)
        original = path.read_bytes()
        provenance = json.loads(original)
        provenance["source"]["revision"] = "0" * 40
        path.write_text(json.dumps(provenance))
        with self.assertRaisesRegex(ValueError, "source provenance"):
            verify_staged(self.dist, target, self.root)
        path.write_bytes(original)
        checksum = self.dist / checksum_name(target)
        checksum.write_text("corrupt")
        with self.assertRaisesRegex(ValueError, "checksum"):
            verify_staged(self.dist, target, self.root)
        checksum.unlink()
        with self.assertRaisesRegex(ValueError, "staged files"):
            verify_staged(self.dist, target, self.root)

    def test_verify_checks_existing_candidate_and_release_assets(self):
        self.stage_all()
        repository = "chogng/rusty-v8"
        with self.assertRaisesRegex(ValueError, "exactly one"):
            verify_release(self.dist, repository, self.root, check_lock=True)

        candidate = verify_release(self.dist, repository, self.root)
        original = candidate.read_bytes()
        self.assertEqual(
            candidate, verify_release(self.dist, repository, self.root, check_lock=True)
        )
        candidate.write_bytes(b"{}\n")
        with self.assertRaisesRegex(ValueError, "Candidate runtime lock"):
            verify_release(self.dist, repository, self.root, check_lock=True)
        self.assertEqual(b"{}\n", candidate.read_bytes())

        candidate.write_bytes(original)
        target = next(iter(BUILD_TARGETS))
        (self.dist / load_v8_lock()[target].binding.name).write_text("corrupt binding")
        with self.assertRaisesRegex(ValueError, "Invalid release checksum"):
            verify_release(self.dist, repository, self.root, check_lock=True)

    def test_verify_rejects_missing_extra_and_corrupt_assets(self):
        self.stage_all()
        target = next(iter(BUILD_TARGETS))
        path = self.dist / load_v8_lock()[target].binding.name
        original = path.read_bytes()
        path.unlink()
        with self.assertRaisesRegex(ValueError, "exactly one"):
            verify_release(self.dist, "chogng/rusty-v8", self.root)
        path.write_bytes(original)
        extra = self.dist / "extra.txt"
        extra.write_text("unexpected")
        with self.assertRaisesRegex(ValueError, "exactly one"):
            verify_release(self.dist, "chogng/rusty-v8", self.root)
        extra.unlink()
        path.write_text("corrupt binding")
        with self.assertRaisesRegex(ValueError, "Invalid release checksum"):
            verify_release(self.dist, "chogng/rusty-v8", self.root)
        path.write_bytes(original)
        checksum = self.dist / checksum_name(target)
        checksum.write_text(checksum.read_text() + "0" * 64 + "  extra.txt\n")
        with self.assertRaisesRegex(ValueError, "Invalid release checksum"):
            verify_release(self.dist, "chogng/rusty-v8", self.root)
        self.assertFalse((self.dist / "runtime-lock.json").exists())

    def test_verify_rejects_wrong_source_provenance(self):
        self.stage_all()
        target = "x86_64-pc-windows-msvc"
        path = self.dist / provenance_name(target)
        provenance = json.loads(path.read_text())
        provenance["source"]["revision"] = "0" * 40
        path.write_text(json.dumps(provenance))
        with self.assertRaisesRegex(ValueError, "Invalid source provenance"):
            verify_release(self.dist, "chogng/rusty-v8", self.root)

    def test_verify_checks_gn_target_and_musl_inputs(self):
        self.stage_all()
        target = "aarch64-unknown-linux-musl"
        path = self.dist / provenance_name(target)
        original = json.loads(path.read_text())
        for key, value, error in (
            ("builder", "bazel", "Invalid source provenance"),
            ("gnArgs", original["gnArgs"].replace("arm64", "x64"), "target_cpu"),
            ("gnArgs", original["gnArgs"].replace("use_musl = true", ""), "use_musl"),
            (
                "source",
                {**original["source"], "muslDev": {}},
                "Invalid source provenance",
            ),
        ):
            with self.subTest(key=key, error=error):
                path.write_text(json.dumps({**original, key: value}))
                with self.assertRaisesRegex(ValueError, error):
                    verify_release(self.dist, "chogng/rusty-v8", self.root)

    def test_stage_rejects_mismatched_compiler_and_libclang(self):
        target = "x86_64-pc-windows-msvc"
        gn_out = self.write_source_output(target)
        compiler = gn_out.parent / "clang"
        for stamp, message in (
            ("cr_build_revision", r"pinned C\+\+ compiler"),
            ("libclang_revision", "matching pinned libclang"),
        ):
            path = compiler / stamp
            original = path.read_text()
            path.write_text("wrong revision")
            with self.assertRaisesRegex(ValueError, message):
                stage_pair(self.upstream, target, self.dist, self.root)
            path.write_text(original)
        (compiler / "bin/libclang.dll").unlink()
        with self.assertRaisesRegex(ValueError, "matching pinned libclang"):
            stage_pair(self.upstream, target, self.dist, self.root)
        self.assertFalse(self.dist.exists())

    def test_upstream_requires_the_source_pinned_compiler_and_backport(self):
        update = self.upstream / "tools/clang/scripts/update.py"
        original = update.read_text()
        update.write_text("PACKAGE_VERSION = 'wrong revision'\n")
        with self.assertRaisesRegex(ValueError, "Chromium compiler differs"):
            upstream_toolchain(self.upstream, self.version, self.root)
        update.write_text(original)
        (self.upstream / "v8/base.txt").write_text("before\n")
        with self.assertRaises(subprocess.CalledProcessError):
            upstream_toolchain(self.upstream, self.version, self.root)
        (self.upstream / "v8/base.txt").write_text("after\n")
        patch = self.root / "third_party/v8/patches/test_backport.patch"
        patch.write_text(patch.read_text() + "\n")
        with self.assertRaisesRegex(ValueError, "patch differs from source lock"):
            upstream_toolchain(self.upstream, self.version, self.root)

    def test_metadata_cli_writes_real_github_outputs(self):
        output = self.root / "github-output"
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                str(ROOT / "build/v8/release.py"),
                "metadata",
                "--github-output",
                str(output),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        values = json.loads(result.stdout)
        self.assertEqual(release_metadata(), values)
        self.assertIn(f"release_tag={values['release_tag']}\n", output.read_text())
        self.assertIn(f"matrix={values['matrix']}\n", output.read_text())


if __name__ == "__main__":
    unittest.main()
