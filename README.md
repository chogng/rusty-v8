# rusty-v8

[chogng/rusty-v8](https://github.com/chogng/rusty-v8) builds sandbox-enabled
V8 libraries and matching Rust bindings for Ash. It builds all seven targets
without an Ash checkout. The
[release workflow](https://github.com/chogng/rusty-v8/actions/workflows/rusty-v8-release.yml)
checks each pair before publishing the full set to
[GitHub Releases](https://github.com/chogng/rusty-v8/releases).

## Build inputs

[upstream-source-lock.json](upstream-source-lock.json) pins the
[upstream rusty_v8](https://github.com/denoland/rusty_v8) revision, compiler,
Windows tools and musl development packages. All seven targets use the
upstream Cargo build script, GN and Ninja. Bazel only links staged pairs into
the standalone probe. Both consumers resolve the v8 crate from Cargo.lock.

The source pin is **158.1.0** (V8 **15.8.62.23**). The engine includes the
mixed-elements sort fix. The optimized sort regression runs on every native target.
Revision 2 omits WebAssembly and Maglev on Apple Silicon macOS and makes
Turbolev permanently inactive there. The native probe checks that TurboFan
remains available. This recipe only affects the standalone engine.
Electron and the other six targets keep their existing features.

[build/lib/v8.py](build/lib/v8.py) defines the target list, runner selection,
sandbox profile and file names. The producer checks the
[runtime lock](third_party/v8/runtime-lock.json) against these definitions.
Only a complete verified matrix generates a new lock. Bazel smoke tests
require staged inputs and cannot fall back to an older download.

## Validation and publication

- Pull requests and main pushes run script tests and version checks only.
- Run `rusty-v8-release` manually before adopting a new engine or build recipe.
  It checks all seven targets without publishing. Each target can restore its
  own archive and bindings from the last 20 manual runs on the branch.
  For missing pairs, the workflow also checks the 20 most recent successful
  manual runs in this repository. A run from another branch must use the
  same release workflow and its commit must be an ancestor of the current
  commit. Documentation, published lock updates and approved consumer edits
  preserve reuse. Target-specific compiler steps
  invalidate the affected target. Shared build changes invalidate all targets.
  The current validator checks the recorded GN arguments on every restore.
  Tags still require the exact commit.
  Missing or invalid pairs are rebuilt. Set `staged_run_id` to select a compatible
  run on this branch. A staged `probe_target` fails if its pair is missing.
  Without a staged run, a native probe may build from source. The x64 musl
  probe requires a staged GNU host pair.
  ARM probes wait for their own producer. Linux cross-link checks also need
  the x64 GNU host pair. All required checks gate the release.
- Each producer uses disk-only sccache and transfers the cache as one archive.
- Set `bindings_target` to check Bindgen for one Linux target before running the
  full matrix. The check generates real bindings without building the archive.
- The first build uses `rusty-v8-v<version>`. For a new recipe on the same
  crate, increment `releaseRevision` and use `rusty-v8-v<version>-r<revision>`.
  Reset the revision to 1 when updating the crate.
  A tag reuses the complete release artifact from a successful
  manual run on the same commit. It checks the files, digests, provenance and
  candidate lock before publication. If no artifact passes those checks, it
  builds and tests all seven targets. It publishes an immutable prerelease
  without changing `latest`.
- After publication, the workflow compares the downloaded lock with the
  verified candidate and commits only the lock to `main`. It skips releases
  outside the history of `main` or with a different source pin. If a concurrent
  push prevents a fast-forward, rerun the failed `sync-lock` job.

The shared build action checks out the pinned Git revision with recursive
submodules. The crates.io package omits required GN inputs, including ICU data
and metagen. For local staging, use that checkout and the target-specific build
steps in [.github/actions/build-v8/action.yml](.github/actions/build-v8/action.yml)
before running the stage command.

```sh
python3 -B -m unittest -v build.v8.test_release build.v8.test_smoke
python3 -B build/v8/release.py metadata
python3 -B build/v8/release.py stage --upstream upstream-rusty-v8 --target x86_64-unknown-linux-gnu --output dist/x86_64-unknown-linux-gnu
python3 -B build/v8/smoke.py cargo-test --target x86_64-unknown-linux-gnu --artifacts dist/x86_64-unknown-linux-gnu
python3 -B build/v8/smoke.py bazel --target x86_64-unknown-linux-gnu --artifacts dist/x86_64-unknown-linux-gnu --output .cache/bazel-probe
```

Bazel and the Cargo toolchain are pinned by `.bazelversion` and `rust-toolchain.toml`.
GNU and musl ARM64 probes are cross-linked and executed on
native ARM64 runners. Every release contains checksums and source/build provenance.
Aggregation rejects incomplete, corrupt or mixed input sets before creating a
candidate `runtime-lock.json`.

Ash owns its consumer lock, verified acquisition and product runtime mitigations.
Consumers adopt a verified candidate lock separately from dependency production;
product CI does not invoke this repository's source builds or release workflow.
Third-party engine code retains its upstream licenses. Local build recipes retain
the repository license.
