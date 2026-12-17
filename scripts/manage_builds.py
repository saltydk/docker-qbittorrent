#!/usr/bin/env python3
"""Manage qBittorrent image inputs and GitHub Actions build matrices."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil

# Docker inspections and Git reads use resolved executables without a shell.
import subprocess  # nosec B404
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

# Support both direct script execution in CI and imports from the test suite.
if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.package_locks import (
    BaseUpdateRequired,
    LockError,
    PackageLock,
    input_files_digest,
    lock_path,
    package_changes,
    parse_lock,
    resolve_lock,
    validate_lock,
    write_files,
)

LIBTORRENT_LINES = {"libtorrent1": "1.2", "libtorrent2": "2.0", "libtorrent21": "2.1"}
VARIANT_ORDER = (*LIBTORRENT_LINES, "legacy")
DOCKERFILES = {name: f"Dockerfile.{name}" for name in VARIANT_ORDER}
PLATFORMS = (
    ("linux/amd64", "amd64", "x86_64"),
    ("linux/arm64", "arm64", "aarch64"),
)
REQUIRED_ARGS = (
    "BASE_IMAGE",
    "QBITTORRENT_REPOSITORY",
    "QBITTORRENT_RELEASE",
    "QBITTORRENT_REVISION",
    "QBITTORRENT_SHA256_AMD64",
    "QBITTORRENT_SHA256_ARM64",
)
ARG_PATTERN = re.compile(
    r"^ARG\s+([A-Z0-9_]+)=(?:\"([^\"]*)\"|(\S+))\s*$", re.MULTILINE
)
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
GIT_SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
BASE_IMAGE_REPOSITORY = "saltydk/alpine-s6overlay"
BASE_IMAGE_PATTERN = re.compile(
    rf"^{re.escape(BASE_IMAGE_REPOSITORY)}:sha-[0-9a-f]{{40}}@sha256:[0-9a-f]{{64}}$"
)
MAIN_REPOSITORY = "userdocs/qbittorrent-nox-static"
LEGACY_REPOSITORY = "userdocs/qbittorrent-nox-static-legacy"
LEGACY_METADATA_URL = f"https://github.com/{LEGACY_REPOSITORY}/releases/latest/download/dependency-version.json"
BASE_IMAGE_TAG = f"{BASE_IMAGE_REPOSITORY}:latest"
BASE_IMAGE_PLATFORMS = ("linux/amd64", "linux/arm64", "linux/arm/v7")
OCI_REVISION_LABEL = "org.opencontainers.image.revision"
IMAGE_REPOSITORY = "saltydk/qbittorrent"
Runner = Callable[[list[str]], subprocess.CompletedProcess[str]]


class BuildInputError(ValueError):
    """Raised when tracked build inputs violate their required contract."""


class UpstreamVersionMismatch(BuildInputError):
    """The committed release or build revision differs from upstream."""


@dataclass(frozen=True)
class VariantState:
    name: str
    dockerfile: str
    repository: str
    release: str
    revision: int
    sha256_amd64: str
    sha256_arm64: str
    base_image: str

    @property
    def versioned_tag(self) -> str:
        return f"{self.release}-{self.revision}"


@dataclass(frozen=True)
class ArtifactTarget:
    release: str
    revision: int
    sha256_amd64: str
    sha256_arm64: str


@dataclass(frozen=True)
class UpdateDecision:
    state: VariantState
    reasons: tuple[str, ...]

    @property
    def changed(self) -> bool:
        return any(
            reason in {"release", "revision", "binary", "base", "packages"}
            for reason in self.reasons
        )

    @property
    def rebuild(self) -> bool:
        return bool(self.reasons)


class HttpClient:
    def __init__(self, token: str | None = None, retries: int = 3) -> None:
        self.token = token
        self.retries = retries

    def get_json(self, url: str, allow_not_found: bool = False) -> object | None:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise BuildInputError("upstream requests require an HTTPS URL")
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "docker-qbittorrent-updater",
        }
        if self.token and url.startswith("https://api.github.com/"):
            headers["Authorization"] = f"Bearer {self.token}"

        for attempt in range(1, self.retries + 1):
            try:
                # URLs come from the GitHub/Docker Hub providers and require HTTPS above.
                with urlopen(Request(url, headers=headers), timeout=30) as response:  # nosec B310
                    return json.load(response)
            except HTTPError as error:
                if error.code == 404 and allow_not_found:
                    return None
                if (
                    error.code not in {429, 500, 502, 503, 504}
                    or attempt == self.retries
                ):
                    raise BuildInputError(
                        f"failed to fetch {url}: HTTP {error.code}"
                    ) from error
            except (URLError, TimeoutError, json.JSONDecodeError) as error:
                if attempt == self.retries:
                    raise BuildInputError(f"failed to fetch {url}: {error}") from error
            time.sleep(attempt)
        raise AssertionError("unreachable")


def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
    if not command or command[0] != "docker":
        raise BuildInputError("image inspection requires Docker")
    executable = shutil.which("docker")
    if executable is None:
        raise BuildInputError("required Docker executable is unavailable")
    # Provider methods use resolved Docker with checked inputs and no shell expansion.
    return subprocess.run(  # nosec B603
        [executable, *command[1:]],
        check=False,
        shell=False,
        capture_output=True,
        text=True,
    )


def _mapping(value: object, description: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise BuildInputError(f"{description} must be a JSON object")
    return value


def _required_string(data: Mapping[str, object], key: str, description: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise BuildInputError(f"{description} is missing {key}")
    return value


def _revision(data: Mapping[str, object], key: str, description: str) -> int:
    value = _required_string(data, key, description)
    try:
        revision = int(value)
    except ValueError as error:
        raise BuildInputError(f"{description} has an invalid {key}") from error
    if revision < 0:
        raise BuildInputError(f"{description} has an invalid {key}")
    return revision


class LiveProvider:
    def __init__(self, http: HttpClient, runner: Runner = _run) -> None:
        self.http = http
        self.runner = runner

    def _target(self, repository: str, release: str, revision: int) -> ArtifactTarget:
        encoded_release = quote(release, safe="")
        release_data = _mapping(
            self.http.get_json(
                f"https://api.github.com/repos/{repository}/releases/tags/{encoded_release}"
            ),
            f"{release} release",
        )
        amd64, arm64 = extract_asset_checksums(release_data)
        return ArtifactTarget(release, revision, amd64, arm64)

    def _latest_libtorrent_releases(self) -> dict[str, str]:
        # Each line can use a different qBittorrent version, including prereleases.
        variants = {line: name for name, line in LIBTORRENT_LINES.items()}
        candidates: dict[str, tuple[tuple[int, ...], int, str]] = {}
        page = 1
        while True:
            releases = self.http.get_json(
                f"https://api.github.com/repos/{MAIN_REPOSITORY}/releases"
                f"?per_page=100&page={page}"
            )
            if not isinstance(releases, list):
                raise BuildInputError("upstream releases must be a JSON array")
            for value in releases:
                release = _mapping(value, "upstream release")
                if release.get("draft"):
                    continue
                tag = _required_string(release, "tag_name", "upstream release")
                match = re.fullmatch(r"release-(\d+\.\d+\.\d+)_v(\d+\.\d+)\.(\d+)", tag)
                if match and match.group(2) in variants:
                    name = variants[match.group(2)]
                    candidate = (
                        tuple(int(part) for part in match.group(1).split(".")),
                        int(match.group(3)),
                        tag,
                    )
                    if name not in candidates or candidate > candidates[name]:
                        candidates[name] = candidate
            if len(releases) < 100:
                break
            page += 1
        for name, line in LIBTORRENT_LINES.items():
            if name not in candidates:
                raise BuildInputError(
                    f"no published libtorrent {line} release was found"
                )
        return {name: candidates[name][2] for name in LIBTORRENT_LINES}

    def artifact_targets(self) -> Mapping[str, ArtifactTarget]:
        targets: dict[str, ArtifactTarget] = {}
        for name, release in self._latest_libtorrent_releases().items():
            metadata = _mapping(
                self.http.get_json(
                    f"https://github.com/{MAIN_REPOSITORY}/releases/download/{quote(release, safe='')}/dependency-version.json"
                ),
                f"{release} dependency metadata",
            )
            revision = _revision(metadata, "revision", f"{release} dependency metadata")
            targets[name] = self._target(MAIN_REPOSITORY, release, revision)

        legacy = _mapping(
            self.http.get_json(LEGACY_METADATA_URL), "legacy dependency metadata"
        )
        legacy_qbittorrent = _required_string(
            legacy, "qbittorrent", "legacy dependency metadata"
        )
        legacy_libtorrent = _required_string(
            legacy, "libtorrent_1_2", "legacy dependency metadata"
        )
        legacy_revision = _revision(legacy, "revision", "legacy dependency metadata")
        legacy_release = f"release-{legacy_qbittorrent}_v{legacy_libtorrent}"
        targets["legacy"] = self._target(
            LEGACY_REPOSITORY, legacy_release, legacy_revision
        )
        return targets

    def referenced_targets(
        self, states: Mapping[str, VariantState]
    ) -> Mapping[str, ArtifactTarget]:
        """Validate committed release assets without discovering newer releases."""
        targets = {}
        for name, current in states.items():
            metadata = _mapping(
                self.http.get_json(
                    f"https://github.com/{current.repository}/releases/download/"
                    f"{quote(current.release, safe='')}/dependency-version.json"
                ),
                f"{current.release} dependency metadata",
            )
            targets[name] = self._target(
                current.repository,
                current.release,
                _revision(metadata, "revision", current.release),
            )
        return targets

    def is_current(self, variant: VariantState, input_sha: str) -> bool:
        if not self.is_published(variant):
            return False
        image = f"{IMAGE_REPOSITORY}:{variant.versioned_tag}"
        completed = self.runner(
            [
                "docker",
                "buildx",
                "imagetools",
                "inspect",
                image,
                "--format",
                "{{json .Image}}",
            ]
        )
        if completed.returncode:
            raise BuildInputError(
                f"failed to inspect published {image}: {completed.stderr.strip()}"
            )
        try:
            images = _mapping(json.loads(completed.stdout), "published image platforms")
        except json.JSONDecodeError as error:
            raise BuildInputError(
                f"invalid published image metadata for {image}"
            ) from error
        for platform, _, _ in PLATFORMS:
            if platform not in images:
                return False
            platform_image = _mapping(images[platform], f"published {platform} image")
            config = _mapping(
                platform_image.get("config"), f"published {platform} config"
            )
            labels = _mapping(
                config.get("Labels") or {}, f"published {platform} labels"
            )
            if labels.get("io.saltydk.image-inputs.sha256") != input_sha:
                return False
        return True

    def base_image(self) -> str:
        command = [
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            BASE_IMAGE_TAG,
            "--format",
            "{{json .}}",
        ]
        completed = self.runner(command)
        if completed.returncode != 0:
            detail = (
                completed.stderr.strip() or completed.stdout.strip() or "unknown error"
            )
            raise BuildInputError(f"failed to inspect base image: {detail}")
        try:
            manifest_json = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise BuildInputError(
                "base image inspection returned invalid JSON"
            ) from error
        metadata = _mapping(manifest_json, "base image metadata")
        manifest = _mapping(metadata.get("manifest"), "base image manifest")
        digest = _required_string(manifest, "digest", "base image manifest")
        images = _mapping(metadata.get("image"), "base image platform metadata")
        revisions: set[str] = set()
        for platform in BASE_IMAGE_PLATFORMS:
            image = _mapping(images.get(platform), f"base image {platform} metadata")
            config = _mapping(image.get("config"), f"base image {platform} config")
            labels = _mapping(config.get("Labels"), f"base image {platform} labels")
            revision = _required_string(
                labels, OCI_REVISION_LABEL, f"base image {platform} labels"
            )
            if not GIT_SHA_PATTERN.fullmatch(revision):
                raise BuildInputError(
                    f"base image {platform} has an invalid OCI revision label"
                )
            revisions.add(revision)
        if len(revisions) != 1:
            raise BuildInputError(
                "base image platforms do not share one OCI revision label"
            )

        revision = revisions.pop()
        sha_tag = f"{BASE_IMAGE_REPOSITORY}:sha-{revision}"
        tag_command = [
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            sha_tag,
            "--format",
            "{{json .Manifest}}",
        ]
        tag_completed = self.runner(tag_command)
        if tag_completed.returncode != 0:
            detail = (
                tag_completed.stderr.strip()
                or tag_completed.stdout.strip()
                or "unknown error"
            )
            raise BuildInputError(f"failed to inspect base image SHA tag: {detail}")
        try:
            tag_manifest_json = json.loads(tag_completed.stdout)
        except json.JSONDecodeError as error:
            raise BuildInputError(
                "base image SHA tag inspection returned invalid JSON"
            ) from error
        tag_manifest = _mapping(tag_manifest_json, "base image SHA tag manifest")
        tag_digest = _required_string(
            tag_manifest, "digest", "base image SHA tag manifest"
        )
        if tag_digest != digest:
            raise BuildInputError(
                "base image SHA tag does not match the latest manifest digest"
            )

        base_image = f"{sha_tag}@{digest}"
        if not BASE_IMAGE_PATTERN.fullmatch(base_image):
            raise BuildInputError(
                "base image manifest returned an invalid source SHA tag or digest"
            )
        return base_image

    def is_published(self, variant: VariantState) -> bool:
        tag = quote(variant.versioned_tag, safe="")
        response = self.http.get_json(
            f"https://hub.docker.com/v2/repositories/{IMAGE_REPOSITORY}/tags/{tag}",
            allow_not_found=True,
        )
        return response is not None


def _validate_sha256(value: str, field: str) -> None:
    if not SHA256_PATTERN.fullmatch(value):
        raise BuildInputError(f"{field} must be a lowercase SHA-256 digest")


def parse_variant(name: str, dockerfile: str, text: str) -> VariantState:
    values = {
        match.group(1): match.group(2) if match.group(2) is not None else match.group(3)
        for match in ARG_PATTERN.finditer(text)
    }
    missing = [argument for argument in REQUIRED_ARGS if argument not in values]
    if missing:
        raise BuildInputError(
            f"{dockerfile} is missing required arguments: {', '.join(missing)}"
        )

    if not BASE_IMAGE_PATTERN.fullmatch(values["BASE_IMAGE"]):
        raise BuildInputError(
            f"{dockerfile} BASE_IMAGE must include the source SHA tag and manifest digest"
        )
    _validate_sha256(values["QBITTORRENT_SHA256_AMD64"], "QBITTORRENT_SHA256_AMD64")
    _validate_sha256(values["QBITTORRENT_SHA256_ARM64"], "QBITTORRENT_SHA256_ARM64")

    try:
        revision = int(values["QBITTORRENT_REVISION"])
    except ValueError as error:
        raise BuildInputError(
            f"{dockerfile} QBITTORRENT_REVISION must be a non-negative integer"
        ) from error
    if revision < 0:
        raise BuildInputError(
            f"{dockerfile} QBITTORRENT_REVISION must be a non-negative integer"
        )

    return VariantState(
        name=name,
        dockerfile=dockerfile,
        repository=values["QBITTORRENT_REPOSITORY"],
        release=values["QBITTORRENT_RELEASE"],
        revision=revision,
        sha256_amd64=values["QBITTORRENT_SHA256_AMD64"],
        sha256_arm64=values["QBITTORRENT_SHA256_ARM64"],
        base_image=values["BASE_IMAGE"],
    )


def render_variant(text: str, state: VariantState) -> str:
    replacements = {
        "BASE_IMAGE": state.base_image,
        "QBITTORRENT_REPOSITORY": state.repository,
        "QBITTORRENT_RELEASE": state.release,
        "QBITTORRENT_REVISION": str(state.revision),
        "QBITTORRENT_SHA256_AMD64": state.sha256_amd64,
        "QBITTORRENT_SHA256_ARM64": state.sha256_arm64,
    }

    rendered = text
    for argument, value in replacements.items():
        pattern = re.compile(rf"^ARG\s+{re.escape(argument)}=.*$", re.MULTILINE)
        rendered, count = pattern.subn(f'ARG {argument}="{value}"', rendered, count=1)
        if count != 1:
            raise BuildInputError(
                f"{state.dockerfile} must contain exactly one {argument} argument"
            )
    return rendered


def load_states(root: Path) -> dict[str, VariantState]:
    states = {
        name: parse_variant(
            name, dockerfile, (root / dockerfile).read_text(encoding="utf-8")
        )
        for name, dockerfile in DOCKERFILES.items()
    }
    if len({variant.base_image for variant in states.values()}) != 1:
        raise BuildInputError("all variants must use the same BASE_IMAGE")
    return states


def write_updates(root: Path, decisions: Mapping[str, UpdateDecision]) -> None:
    rendered: dict[Path, str] = {}
    for decision in decisions.values():
        if not decision.changed:
            continue
        path = root / decision.state.dockerfile
        original = path.read_text(encoding="utf-8")
        rendered[path] = render_variant(original, decision.state)

    for path, content in rendered.items():
        path.write_text(content, encoding="utf-8")


def extract_asset_checksums(release: Mapping[str, object]) -> tuple[str, str]:
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise BuildInputError("release response is missing assets")

    digests: dict[str, str] = {}
    for item in assets:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        digest = item.get("digest")
        if name in {"x86_64-qbittorrent-nox", "aarch64-qbittorrent-nox"} and isinstance(
            digest, str
        ):
            value = digest.removeprefix("sha256:")
            _validate_sha256(value, str(name))
            digests[str(name)] = value

    missing = [
        name
        for name in ("x86_64-qbittorrent-nox", "aarch64-qbittorrent-nox")
        if name not in digests
    ]
    if missing:
        raise BuildInputError(
            f"release response is missing checksums for: {', '.join(missing)}"
        )
    return digests["x86_64-qbittorrent-nox"], digests["aarch64-qbittorrent-nox"]


def compute_update(
    current: VariantState,
    target: ArtifactTarget,
    base_image: str,
    *,
    packages_changed: bool,
) -> UpdateDecision:
    _validate_sha256(target.sha256_amd64, "target amd64 checksum")
    _validate_sha256(target.sha256_arm64, "target arm64 checksum")
    if not BASE_IMAGE_PATTERN.fullmatch(base_image):
        raise BuildInputError(
            "target base image must include the source SHA tag and manifest digest"
        )
    if target.revision < 0:
        raise BuildInputError("target upstream revision must be non-negative")

    release_changed = current.release != target.release
    revision_changed = current.revision != target.revision
    binary_changed = (
        current.sha256_amd64 != target.sha256_amd64
        or current.sha256_arm64 != target.sha256_arm64
    )
    base_changed = current.base_image != base_image

    reasons: list[str] = []
    if release_changed:
        reasons.append("release")
    else:
        if revision_changed:
            reasons.append("revision")
        if binary_changed:
            reasons.append("binary")
    if base_changed:
        reasons.append("base")
    if packages_changed:
        reasons.append("packages")

    if not reasons:
        return UpdateDecision(current, ())

    updated = replace(
        current,
        release=target.release,
        revision=target.revision,
        sha256_amd64=target.sha256_amd64,
        sha256_arm64=target.sha256_arm64,
        base_image=base_image,
    )
    return UpdateDecision(updated, tuple(reasons))


def validate_artifact_inputs(
    states: Mapping[str, VariantState],
    targets: Mapping[str, ArtifactTarget],
) -> None:
    version_mismatches: list[str] = []
    for name, current in states.items():
        target = targets.get(name)
        if target is None:
            raise BuildInputError(
                f"no upstream artifact target was resolved for {name}"
            )
        if current.revision != target.revision:
            version_mismatches.append(
                f"{name} QBITTORRENT_REVISION is {current.revision}; "
                f"upstream requires {target.revision}"
            )
            continue
        if current.release != target.release:
            version_mismatches.append(
                f"{name} QBITTORRENT_RELEASE is {current.release}; "
                f"upstream requires {target.release}"
            )
            continue
        if current.sha256_amd64 != target.sha256_amd64:
            raise BuildInputError(
                f"{name} amd64 checksum does not match the upstream artifact"
            )
        if current.sha256_arm64 != target.sha256_arm64:
            raise BuildInputError(
                f"{name} arm64 checksum does not match the upstream artifact"
            )
    if version_mismatches:
        raise UpstreamVersionMismatch("; ".join(version_mismatches))


def select_variants(changed_paths: Iterable[str]) -> tuple[str, ...]:
    selected: set[str] = set()
    for path in changed_paths:
        if path.startswith(("root/", "packages/", ".github/workflows/")) or path in {
            "scripts/manage_builds.py",
            "scripts/package_locks.py",
        }:
            selected.update(VARIANT_ORDER)
        elif path.startswith("root-legacy/"):
            selected.add("legacy")
        else:
            for name, dockerfile in DOCKERFILES.items():
                if path == dockerfile:
                    selected.add(name)
                    break
    return tuple(name for name in VARIANT_ORDER if name in selected)


def image_inputs_digest(
    root: Path, name: str, overrides: Mapping[Path, str] | None = None
) -> str:
    overrides = overrides or {}
    paths = {root / DOCKERFILES[name]}
    for directory in (
        "packages",
        "root",
        *(("root-legacy",) if name == "legacy" else ()),
    ):
        paths.update(
            path
            for path in (root / directory).rglob("*")
            if path.is_file() or path.is_symlink()
        )
    paths.update(overrides)
    paths = {
        path
        for path in paths
        if path.name == DOCKERFILES[name]
        or path.relative_to(root).parts[0] in {"packages", "root", "root-legacy"}
    }
    if name != "legacy":
        paths = {p for p in paths if p.relative_to(root).parts[0] != "root-legacy"}
    return input_files_digest(root, list(paths), overrides)


@dataclass
class PreparedUpdate:
    files: dict[Path, str]
    report: dict[str, object]

    def write(self) -> None:
        write_files(self.files)


def prepare_updates(
    root: Path, provider: LiveProvider, *, resolver=resolve_lock
) -> PreparedUpdate:
    """Resolve one complete input set before writing or requesting a build."""
    states = load_states(root)
    targets = provider.artifact_targets()
    parent = provider.base_image()
    locks: dict[str, PackageLock] = {}
    old_locks: dict[str, PackageLock | None] = {}
    files: dict[Path, str] = {}
    for platform, _, architecture in PLATFORMS:
        path = lock_path(root, "runtime", architecture)
        old_text = path.read_text(encoding="utf-8") if path.exists() else None
        old_locks[architecture] = parse_lock(old_text) if old_text is not None else None
        lock = resolver(root, "runtime", platform, parent, inherited=True)
        locks[architecture] = lock
        if old_text != lock.render():
            files[path] = lock.render()
    packages_changed = bool(files)
    decisions: dict[str, UpdateDecision] = {}
    for name, current in states.items():
        if name not in targets:
            raise BuildInputError(f"no artifact target was resolved for {name}")
        decision = compute_update(
            current, targets[name], parent, packages_changed=packages_changed
        )
        path = root / current.dockerfile
        original = path.read_text(encoding="utf-8")
        rendered = render_variant(original, decision.state)
        if rendered != original:
            files[path] = rendered
        decisions[name] = decision

    # Verify publication against the content relevant to each image, rather than
    # the current branch SHA (other variants or documentation may have changed).
    for name, decision in decisions.items():
        if not decision.reasons and not provider.is_current(
            decision.state, image_inputs_digest(root, name, files)
        ):
            decisions[name] = UpdateDecision(decision.state, ("pending-publication",))

    changed = [name for name, decision in decisions.items() if decision.changed]
    rebuild = [name for name, decision in decisions.items() if decision.reasons]
    pending = [
        name
        for name, decision in decisions.items()
        if decision.reasons == ("pending-publication",)
    ]
    images = []
    for name, current in states.items():
        target = decisions[name].state
        for platform, slug, architecture in PLATFORMS:
            old = old_locks[architecture]
            lock = locks[architecture]
            inputs = [
                {
                    "name": "qBittorrent release",
                    "old": current.release,
                    "new": target.release,
                },
                {
                    "name": "qBittorrent revision",
                    "old": str(current.revision),
                    "new": str(target.revision),
                },
                {
                    "name": "base image",
                    "old": current.base_image,
                    "new": target.base_image,
                },
                {
                    "name": "qBittorrent binary SHA-256",
                    "old": getattr(current, f"sha256_{slug}"),
                    "new": getattr(target, f"sha256_{slug}"),
                },
            ]
            if old is None:
                inputs.append(
                    {"name": "initial package lock", "old": None, "new": lock.digest}
                )
            images.append(
                {
                    "name": name,
                    "platform": platform,
                    "stage": "runtime",
                    "changes": package_changes(old.packages, lock.packages)
                    if old
                    else None,
                    "inputs": inputs,
                    "lock_digest": lock.digest,
                    "packages": lock.packages,
                }
            )
    report = {
        "schema": 1,
        "kind": "update",
        "repository": "saltyorg/docker-qbittorrent",
        "status": "update-available"
        if files
        else "pending-publication"
        if pending
        else "no-changes",
        "changed": changed,
        "rebuild": rebuild,
        "pending": pending,
        "images": images,
        "changed_files": [p.relative_to(root).as_posix() for p in sorted(files)],
        "variants": {
            name: {
                "current": states[name].versioned_tag,
                "target": decision.state.versioned_tag,
                "reasons": list(decision.reasons),
            }
            for name, decision in decisions.items()
        },
    }
    return PreparedUpdate(files, report)


def _tags(state: VariantState) -> list[str]:
    tags = [
        f"saltydk/qbittorrent:{state.versioned_tag}",
        f"saltydk/qbittorrent:{state.release}",
        f"saltydk/qbittorrent:{state.name}",
    ]
    if state.name == "libtorrent1":
        tags.append("saltydk/qbittorrent:latest")
    return tags


def build_matrices(
    states: Mapping[str, VariantState],
    selected: Sequence[str],
    root: Path | None = None,
) -> dict[str, object]:
    candidates: list[dict[str, object]] = []
    publish: list[dict[str, object]] = []
    for name in selected:
        current = states[name]
        release_match = re.fullmatch(
            r"release-([^_]+)_v(\d+\.\d+)\.\d+", current.release
        )
        if not release_match:
            raise BuildInputError(
                f"{current.dockerfile} has an invalid QBITTORRENT_RELEASE"
            )
        expected_line = LIBTORRENT_LINES[name] if name != "legacy" else "1.2"
        if release_match.group(2) != expected_line:
            raise BuildInputError(
                f"{current.dockerfile} must use libtorrent {expected_line}"
            )
        qbittorrent_version = release_match.group(1)
        libtorrent_prefix = f"{release_match.group(2)}."
        config_profile = "legacy" if name == "legacy" else "modern"
        input_sha = image_inputs_digest(root, name) if root is not None else ""
        publish.append(
            {
                "variant": name,
                "dockerfile": current.dockerfile,
                "release": current.release,
                "revision": current.revision,
                "tags": _tags(current),
                "input_sha": input_sha,
            }
        )
        for platform, slug, architecture in PLATFORMS:
            candidates.append(
                {
                    "variant": name,
                    "dockerfile": current.dockerfile,
                    "platform": platform,
                    "platform_slug": slug,
                    "architecture": architecture,
                    "qbittorrent_version": qbittorrent_version,
                    "libtorrent_prefix": libtorrent_prefix,
                    "config_profile": config_profile,
                    "release": current.release,
                    "revision": current.revision,
                    "input_sha": input_sha,
                }
            )
    return {"candidates": {"include": candidates}, "publish": {"include": publish}}


def _changed_paths(root: Path, before: str, after: str) -> list[str]:
    executable = shutil.which("git")
    if executable is None:
        raise BuildInputError("required Git executable is unavailable")
    # Workflow revisions stay separate argv in a resolved Git read without a shell.
    completed = subprocess.run(  # nosec B603
        [executable, "diff", "--name-only", before, after, "--"],
        cwd=root,
        check=False,
        shell=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or "git diff failed"
        raise BuildInputError(detail)
    return [line for line in completed.stdout.splitlines() if line]


def _write_github_outputs(path: Path, values: Mapping[str, str]) -> None:
    with path.open("a", encoding="utf-8") as output:
        for key, value in values.items():
            output.write(f"{key}={value}\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path.cwd())
    subparsers = parser.add_subparsers(dest="command", required=True)

    update = subparsers.add_parser("update")
    update.add_argument("--write", action="store_true")
    update.add_argument("--github-output", type=Path)
    update.add_argument("--report", type=Path)
    update.add_argument("--summary", type=Path)

    subparsers.add_parser("verify")

    matrix = subparsers.add_parser("matrix")
    selection = matrix.add_mutually_exclusive_group(required=True)
    selection.add_argument("--all", action="store_true")
    selection.add_argument("--before")
    selection.add_argument("--variants", help="JSON list of explicit variant names")
    matrix.add_argument("--after")
    matrix.add_argument("--github-output", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    root = args.root.resolve()
    try:
        states = load_states(root)
        if args.command == "update":
            provider = LiveProvider(
                HttpClient(os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN"))
            )
            prepared = prepare_updates(root, provider)
            if args.write:
                prepared.write()
            report = prepared.report
            from scripts.build_report import write_report

            write_report(report, json_path=args.report, summary_path=args.summary)
            if args.github_output:
                _write_github_outputs(
                    args.github_output,
                    {
                        "changed": str(bool(report["changed"])).lower(),
                        "waiting-for-base": "false",
                        "changed-variants": json.dumps(
                            report["changed"], separators=(",", ":")
                        ),
                        "rebuild": str(bool(report["rebuild"])).lower(),
                        "rebuild-variants": json.dumps(
                            report["rebuild"], separators=(",", ":")
                        ),
                        "report": json.dumps(report, separators=(",", ":")),
                    },
                )
        elif args.command == "verify":
            for _, _, architecture in PLATFORMS:
                validate_lock(
                    root, "runtime", architecture, states["libtorrent1"].base_image
                )
            provider = LiveProvider(
                HttpClient(os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN"))
            )
            validate_artifact_inputs(states, provider.referenced_targets(states))
            report = {"verified": list(VARIANT_ORDER)}
        else:
            if args.all:
                selected: tuple[str, ...] = VARIANT_ORDER
            elif args.variants is not None:
                try:
                    requested = json.loads(args.variants)
                except json.JSONDecodeError as error:
                    raise BuildInputError(
                        "--variants must be a JSON array of known variant names"
                    ) from error
                if (
                    not isinstance(requested, list)
                    or any(
                        not isinstance(name, str) or name not in VARIANT_ORDER
                        for name in requested
                    )
                    or len(set(requested)) != len(requested)
                ):
                    raise BuildInputError(
                        "--variants must contain unique known variant names"
                    )
                selected = tuple(name for name in VARIANT_ORDER if name in requested)
            else:
                if not args.after:
                    raise BuildInputError("matrix --before requires --after")
                if args.before == "0" * 40:
                    selected = VARIANT_ORDER
                else:
                    changed_paths = _changed_paths(root, args.before, args.after)
                    selected = select_variants(changed_paths)
            matrices = build_matrices(states, selected, root)
            report = {"selected": list(selected), **matrices}
            if args.github_output:
                _write_github_outputs(
                    args.github_output,
                    {
                        "has-builds": str(bool(selected)).lower(),
                        "candidate-matrix": json.dumps(
                            matrices["candidates"], separators=(",", ":")
                        ),
                        "publish-matrix": json.dumps(
                            matrices["publish"], separators=(",", ":")
                        ),
                    },
                )
    except UpstreamVersionMismatch as error:
        print(str(error), file=sys.stderr)
        return 3
    except (BuildInputError, LockError, OSError) as error:
        if args.command == "update":
            from scripts.build_report import write_report

            failure = {
                "schema": 1,
                "kind": "update",
                "repository": "saltyorg/docker-qbittorrent",
                "status": "waiting-for-base"
                if isinstance(error, BaseUpdateRequired)
                else "failed",
                "error": str(error),
                "images": [],
            }
            write_report(failure, json_path=args.report, summary_path=args.summary)
            if isinstance(error, BaseUpdateRequired):
                if args.github_output:
                    _write_github_outputs(
                        args.github_output,
                        {
                            "waiting-for-base": "true",
                            "changed": "false",
                            "changed-variants": "[]",
                            "rebuild": "false",
                            "rebuild-variants": "[]",
                            "report": json.dumps(failure, separators=(",", ":")),
                        },
                    )
                print(str(error), file=sys.stderr)
                return 4
        print(str(error), file=sys.stderr)
        return 1

    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
