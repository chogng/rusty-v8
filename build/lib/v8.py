"""Checksum-verified rusty_v8 inputs for Cargo builds."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from build.download.artifacts import download_and_verify, sha256

PROFILE = "ptrcomp_sandbox_release"
# ARM64 Linux and Windows producers cross-link their probes on x64.
BUILD_TARGETS = {
    "aarch64-apple-darwin": ("macos-26", "run"),
    "aarch64-unknown-linux-gnu": ("ubuntu-24.04", "link"),
    "x86_64-unknown-linux-gnu": ("ubuntu-24.04", "run"),
    "aarch64-unknown-linux-musl": ("ubuntu-24.04", "link"),
    "x86_64-unknown-linux-musl": ("ubuntu-24.04", "run"),
    "aarch64-pc-windows-msvc": ("windows-2022", "link"),
    "x86_64-pc-windows-msvc": ("windows-2022", "run"),
}


def tag_for_version(version: str, revision: int = 1) -> str:
    if type(revision) is not int or revision < 1:
        raise ValueError("Expected a positive release revision")
    return f"rusty-v8-v{version}" + (f"-r{revision}" if revision > 1 else "")


def artifact_stem(target: str) -> str:
    return f"rusty_v8_{PROFILE}_{target}"


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LOCK = REPOSITORY_ROOT / "third_party" / "v8" / "runtime-lock.json"
# The previous supplier used the same crate version and artifact filenames.
DEFAULT_CACHE = REPOSITORY_ROOT / "third_party" / ".cache" / "v8" / "ash-release"
DOWNLOAD_TIMEOUT_SECONDS = 120
MAX_ARTIFACT_BYTES = 256 * 1024 * 1024


@dataclass(frozen=True)
class LockedFile:
    name: str
    sha256: str
    url: str
    size: int | None = None


@dataclass(frozen=True)
class V8ArtifactPair:
    archive: LockedFile
    binding: LockedFile
    version: str


def load_v8_lock(path: Path = DEFAULT_LOCK) -> dict[str, V8ArtifactPair]:
    document = json.loads(path.read_text(encoding="utf-8"))
    if document.get("schemaVersion") != 1 or document.get("runtime") != "rusty-v8":
        raise RuntimeError(f"Unsupported rusty_v8 lock: {path}")

    version = required_string(document, "version", path)
    if document.get("profile") != PROFILE:
        raise RuntimeError(f"Unsupported rusty_v8 profile: {path}")
    source = document.get("source")
    if not isinstance(source, dict):
        raise TypeError(f"rusty_v8 lock is missing source metadata: {path}")
    repository = required_string(source, "repository", path).rstrip("/")
    release = required_string(source, "release", path)
    parsed_repository = urlsplit(repository)
    if (
        parsed_repository.scheme != "https"
        or not parsed_repository.hostname
        or parsed_repository.username
        or parsed_repository.password
        or parsed_repository.query
        or parsed_repository.fragment
    ):
        raise RuntimeError("rusty_v8 repository must be a credential-free HTTPS URL")
    base_tag = re.escape(tag_for_version(version))
    if not re.fullmatch(rf"{base_tag}(?:-r(?:[2-9]|[1-9][0-9]+))?", release):
        raise RuntimeError("rusty_v8 release tag does not match the locked version")

    artifacts = document.get("artifacts")
    if not isinstance(artifacts, dict) or artifacts.keys() != BUILD_TARGETS.keys():
        missing = (
            sorted(BUILD_TARGETS.keys() - artifacts.keys())
            if isinstance(artifacts, dict)
            else sorted(BUILD_TARGETS)
        )
        extra = (
            sorted(artifacts.keys() - BUILD_TARGETS.keys())
            if isinstance(artifacts, dict)
            else []
        )
        raise RuntimeError(
            f"rusty_v8 lock target set is incomplete (missing={missing}, extra={extra})"
        )

    base_url = f"{repository}/releases/download/{release}"
    result: dict[str, V8ArtifactPair] = {}
    for target, entry in artifacts.items():
        if not isinstance(entry, dict):
            raise TypeError(f"Invalid rusty_v8 artifact entry for {target}")
        archive_name = (
            f"{artifact_stem(target)}.lib.gz"
            if target.endswith("-windows-msvc")
            else f"lib{artifact_stem(target)}.a.gz"
        )
        binding_name = f"src_binding_{PROFILE}_{target}.rs"
        result[target] = V8ArtifactPair(
            archive=locked_file(entry, "archive", archive_name, base_url, target),
            binding=locked_file(entry, "binding", binding_name, base_url, target),
            version=version,
        )
    return result


def materialize(artifact: LockedFile, cache_directory: Path) -> Path:
    destination = cache_directory / artifact.name
    if has_checksum(destination, artifact.sha256):
        return destination

    download_and_verify(
        artifact,
        destination,
        max_bytes=MAX_ARTIFACT_BYTES,
        timeout=DOWNLOAD_TIMEOUT_SECONDS,
    )
    return destination


def has_checksum(path: Path, expected: str) -> bool:
    if not path.is_file():
        return False
    return sha256(path) == expected


def required_string(document: dict[object, object], key: str, path: Path) -> str:
    value = document.get(key)
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"rusty_v8 lock field {key} is invalid: {path}")
    return value


def locked_file(
    entry: dict[object, object],
    kind: str,
    expected_name: str,
    base_url: str,
    target: str,
) -> LockedFile:
    value = entry.get(kind)
    if not isinstance(value, dict):
        raise TypeError(f"rusty_v8 {kind} is missing for {target}")
    name = value.get("name")
    digest = value.get("sha256")
    if name != expected_name:
        raise RuntimeError(f"rusty_v8 {kind} name is invalid for {target}: {name}")
    if (
        not isinstance(digest, str)
        or len(digest) != 64
        or any(character not in "0123456789abcdef" for character in digest)
    ):
        raise RuntimeError(f"rusty_v8 {kind} SHA-256 is invalid for {target}")
    return LockedFile(name=name, sha256=digest, url=f"{base_url}/{name}")
