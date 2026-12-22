"""Exercise producer outputs, version gates and complete-release verification."""

import gzip
import hashlib
import json
import os
import base64
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from build.lib.v8 import load_v8_lock
from build.v8.release import (
    BAZEL_PLATFORMS,
    BUILD_TARGETS,
    ROOT,
    SOURCE_RELEASE_PAIR,
    bazel_provenance,
    checksum_name,
    provenance_name,
    prepare_windows_tools,
    release_metadata,
    stage_bazel_pair,
    stage_outputs,
    stage_pair,
    upstream_toolchain,
    verify_release,
)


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

    def test_source_producer_rejects_crlf_inputs_before_starting_bazel(self):
        path = self.root / "third_party/v8/libcxx_config/__config_site"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"#define _LIBCPP_ABI_NAMESPACE __Cr\r\n")
        with (
            patch("build.v8.release.subprocess.check_output") as process,
            self.assertRaisesRegex(ValueError, "__config_site uses CRLF"),
        ):
            stage_bazel_pair("x86_64-unknown-linux-gnu", self.dist, root=self.root)
        process.assert_not_called()
        self.assertFalse(self.dist.exists())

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
            ".bazelversion",
            ".bazelrc",
            "BUILD.bazel",
            "MODULE.bazel",
            "MODULE.bazel.lock",
            "build/v8/release.py",
            "third_party/v8/BUILD.bazel",
            "third_party/v8/source.bzl",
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
        library = "rusty_v8.lib" if target.endswith("msvc") else "librusty_v8.a"
        (gn_out / "obj" / library).write_bytes(b"archive for " + target.encode())
        (gn_out / "src_binding.rs").write_text("pub const V8_VALUE: u32 = 1;\n")
        return gn_out

    def stage_all(self):
        for target in BUILD_TARGETS:
            if target in BAZEL_PLATFORMS:
                self.stage_bazel_output(target)
            else:
                self.write_source_output(target)
                stage_pair(self.upstream, target, self.dist, self.root)

    def stage_bazel_output(self, target):
        execroot = self.root / "execroot"
        execroot.mkdir(exist_ok=True)
        library = execroot / "original-runtime.a"
        library.write_bytes(b"raw Bazel archive for " + target.encode())
        binding = execroot / "fixed-crate-binding.rs"
        binding.write_text("pub const V8_VALUE: u32 = 1;\n")
        responses = [
            "release " + (self.root / ".bazelversion").read_text().strip(),
            f"{library.name}\n{binding.name}\n",
            str(execroot),
        ]
        with (
            patch("build.v8.release.subprocess.run") as build,
            patch(
                "build.v8.release.subprocess.check_output", side_effect=responses
            ) as query,
        ):
            outputs = stage_bazel_pair(target, self.dist, self.root, jobs=12)
        return outputs, build.call_args.args[0], query.call_args_list[1].args[0]

    def test_bazel_stages_raw_pair_for_each_cpu_and_libc_with_matching_query_flags(
        self,
    ):
        for target, platform in BAZEL_PLATFORMS.items():
            with self.subTest(target=target):
                outputs, build, query = self.stage_bazel_output(target)
                self.assertEqual(
                    b"raw Bazel archive for " + target.encode(),
                    gzip.decompress(Path(outputs["archive"]).read_bytes()),
                )
                config = bazel_provenance(target, self.root)["config"]
                for command in (build, query):
                    self.assertIn(f"--config={config}", command)
                    self.assertIn(f"--platforms={platform}", command)
                    self.assertIn("--lockfile_mode=error", command)
                    self.assertIn(SOURCE_RELEASE_PAIR, command)
                self.assertIn("--remote_download_toplevel", build)
                self.assertIn("--jobs=12", build)
                self.assertNotIn("rusty_v8_source_pair", build)
                first = Path(outputs["archive"]).read_bytes()
                self.stage_bazel_output(target)
                self.assertEqual(first, Path(outputs["archive"]).read_bytes())

    def test_matching_cpu_build_reuses_local_config_and_cross_build_sets_snapshot_cpu(
        self,
    ):
        for host, target, expected in (
            ("x64", "x86_64-unknown-linux-gnu", "v8-source"),
            ("x64", "aarch64-unknown-linux-musl", "v8-source-arm64"),
            ("arm64", "aarch64-apple-darwin", "v8-source"),
            ("arm64", "x86_64-unknown-linux-gnu", "v8-source-x64"),
        ):
            with self.subTest(host=host, target=target):
                self.assertEqual(
                    expected, bazel_provenance(target, self.root, host)["config"]
                )
        with self.assertRaisesRegex(ValueError, "x64 or ARM64 host"):
            bazel_provenance("x86_64-unknown-linux-gnu", self.root, "invalid")

    def test_metadata_rejects_a_stale_bazel_binding_crate_pin(self):
        path = self.root / "MODULE.bazel"
        path.write_text(
            path.read_text().replace(f"v8-{self.version}.crate", "v8-0.0.0.crate")
        )
        with self.assertRaisesRegex(ValueError, "must agree"):
            release_metadata(self.root)

    def test_bazel_rebuilds_before_querying_even_when_old_outputs_exist(self):
        target = "x86_64-unknown-linux-gnu"
        library = self.root / "old.a"
        binding = self.root / "old.rs"
        library.write_bytes(b"old archive")
        binding.write_bytes(b"old binding")
        events = []

        def build(command, **kwargs):
            events.append("build")
            library.write_bytes(b"new archive")

        def query(command, **kwargs):
            events.append(command[1])
            if command[1:3] == ["info", "release"]:
                return "release " + (self.root / ".bazelversion").read_text().strip()
            if command[1] == "cquery":
                return f"{library.name}\n{binding.name}\n"
            return str(self.root)

        with (
            patch("build.v8.release.subprocess.run", side_effect=build),
            patch("build.v8.release.subprocess.check_output", side_effect=query),
        ):
            outputs = stage_bazel_pair(target, self.dist, self.root)
        self.assertEqual(["info", "build", "cquery", "info"], events)
        self.assertEqual(
            b"new archive", gzip.decompress(Path(outputs["archive"]).read_bytes())
        )

    def test_bazel_rejects_wrong_toolchain_ambiguous_missing_and_changed_inputs(self):
        target = "x86_64-unknown-linux-gnu"
        version = "release " + (self.root / ".bazelversion").read_text().strip()
        with (
            patch(
                "build.v8.release.subprocess.check_output", return_value="release 0.0.0"
            ),
            patch("build.v8.release.subprocess.run") as build,
            self.assertRaisesRegex(ValueError, "Bazel version"),
        ):
            stage_bazel_pair(target, self.dist, self.root)
        build.assert_not_called()
        for files, message in (
            ("one.a\ntwo.a\nfixed.rs\n", "exactly one"),
            ("missing.a\nmissing.rs\n", "Missing or empty"),
        ):
            with (
                patch(
                    "build.v8.release.subprocess.check_output",
                    side_effect=[version, files, str(self.root)],
                ),
                patch("build.v8.release.subprocess.run"),
                self.assertRaisesRegex(ValueError, message),
            ):
                stage_bazel_pair(target, self.dist, self.root)
        library = self.root / "fresh.a"
        binding = self.root / "fixed.rs"
        library.write_bytes(b"archive")
        binding.write_bytes(b"binding")

        def change_graph(*args, **kwargs):
            path = self.root / "third_party/v8/source.bzl"
            path.write_text(
                path.read_text() + "\n# changed while building\n", newline="\n"
            )

        with (
            patch(
                "build.v8.release.subprocess.check_output",
                side_effect=[version, "fresh.a\nfixed.rs\n", str(self.root)],
            ),
            patch("build.v8.release.subprocess.run", side_effect=change_graph),
            self.assertRaisesRegex(ValueError, "changed while building"),
        ):
            stage_bazel_pair(target, self.dist, self.root)
        self.assertFalse(self.dist.exists())

    def test_metadata_uses_exact_pins_and_rejects_wrong_release_tag(self):
        metadata = release_metadata(self.root, f"rusty-v8-v{self.version}")
        matrix = json.loads(metadata["matrix"])["include"]
        self.assertEqual(set(load_v8_lock()), {row["target"] for row in matrix})
        self.assertEqual(7, len(matrix))
        self.assertEqual(
            ["aarch64-apple-darwin"],
            [row["target"] for row in matrix if row["target"].endswith("-apple-darwin")],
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
            if target in BAZEL_PLATFORMS:
                continue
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
        outputs, _, _ = self.stage_bazel_output(target)
        before = {path.name: path.read_bytes() for path in self.dist.iterdir()}
        library = self.root / "execroot/original-runtime.a"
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
                bazel_provenance(target, self.root),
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
                bazel_provenance(target, self.root),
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
                    verify_release(self.dist, "chogng/ash", self.root)
        self.assertFalse((self.dist / "runtime-lock.json").exists())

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
        candidate = verify_release(self.dist, "chogng/ash", self.root)
        pairs = load_v8_lock(candidate)
        self.assertEqual(set(BUILD_TARGETS), set(pairs))
        for pair in pairs.values():
            self.assertEqual(pair.version, self.version)
            self.assertTrue(
                pair.archive.url.startswith("https://github.com/chogng/ash/releases/")
            )
        self.assertEqual(4 * len(pairs) + 1, len(list(self.dist.iterdir())))
        self.assertEqual(before, lock.read_bytes())

    def test_verify_rejects_missing_extra_and_corrupt_assets(self):
        self.stage_all()
        target = next(iter(BUILD_TARGETS))
        path = self.dist / load_v8_lock()[target].binding.name
        original = path.read_bytes()
        path.unlink()
        with self.assertRaisesRegex(ValueError, "exactly one"):
            verify_release(self.dist, "chogng/ash", self.root)
        path.write_bytes(original)
        extra = self.dist / "extra.txt"
        extra.write_text("unexpected")
        with self.assertRaisesRegex(ValueError, "exactly one"):
            verify_release(self.dist, "chogng/ash", self.root)
        extra.unlink()
        path.write_text("corrupt binding")
        with self.assertRaisesRegex(ValueError, "Invalid release checksum"):
            verify_release(self.dist, "chogng/ash", self.root)
        path.write_bytes(original)
        checksum = self.dist / checksum_name(target)
        checksum.write_text(checksum.read_text() + "0" * 64 + "  extra.txt\n")
        with self.assertRaisesRegex(ValueError, "Invalid release checksum"):
            verify_release(self.dist, "chogng/ash", self.root)
        self.assertFalse((self.dist / "runtime-lock.json").exists())

    def test_verify_rejects_wrong_source_provenance(self):
        self.stage_all()
        target = "x86_64-pc-windows-msvc"
        path = self.dist / provenance_name(target)
        provenance = json.loads(path.read_text())
        provenance["source"]["revision"] = "0" * 40
        path.write_text(json.dumps(provenance))
        with self.assertRaisesRegex(ValueError, "Invalid source provenance"):
            verify_release(self.dist, "chogng/ash", self.root)

    def test_verify_requires_the_bazel_graph_cpu_and_backend_for_unix_targets(self):
        self.stage_all()
        target = "aarch64-unknown-linux-musl"
        path = self.dist / provenance_name(target)
        original = path.read_text()
        for key, value in (
            ("builder", "cargo-gn"),
            ("config", "v8-source-x64"),
            ("platform", BAZEL_PLATFORMS["aarch64-unknown-linux-gnu"]),
        ):
            provenance = json.loads(original)
            provenance[key] = value
            path.write_text(json.dumps(provenance))
            with self.assertRaisesRegex(ValueError, "Invalid Bazel source provenance"):
                verify_release(self.dist, "chogng/ash", self.root)
        path.write_text(original)
        graph = self.root / "MODULE.bazel"
        graph.write_text(graph.read_text() + "\n# changed pin\n", newline="\n")
        with self.assertRaisesRegex(ValueError, "Invalid Bazel source provenance"):
            verify_release(self.dist, "chogng/ash", self.root)
        self.assertFalse((self.dist / "runtime-lock.json").exists())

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

    def test_gn_cannot_stage_unix_releases(self):
        for target in BAZEL_PLATFORMS:
            with (
                self.subTest(target=target),
                self.assertRaisesRegex(ValueError, "must use the Bazel producer"),
            ):
                stage_pair(self.upstream, target, self.dist, self.root)
        self.assertFalse(self.dist.exists())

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
