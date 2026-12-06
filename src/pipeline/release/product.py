"""Verify and prepare immutable versioned product prerelease assets."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import stat
import tarfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
HEX_SHA256 = re.compile(r"^[0-9a-f]{64}$")
SEMVER = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
ARCHIVE_SUFFIXES = (".tar.gz", ".zip")
PRODUCT_PROFILES = frozenset({"tui", "gui-sdl"})
MAX_ARCHIVE_MEMBERS = 100_000
MAX_ARCHIVE_BYTES = 4 * 1024 * 1024 * 1024
MAX_METADATA_BYTES = 8 * 1024 * 1024
MAX_MANIFEST_BYTES = 16 * 1024 * 1024


class ProductReleaseError(ValueError):
    """Raised when Product Acceptance artifacts cannot form one immutable release."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _json_object_bytes(payload: bytes, label: str) -> dict[str, Any]:
    if len(payload) > MAX_METADATA_BYTES:
        raise ProductReleaseError(f"{label} exceeds the metadata size limit")
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ProductReleaseError(f"{label} is not valid UTF-8 JSON: {error}") from error
    if not isinstance(value, dict):
        raise ProductReleaseError(f"{label} root must be a JSON object")
    return value


def _json_object(path: Path, label: str) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise ProductReleaseError(f"{label} is missing or unsafe: {path}")
    if path.stat().st_size > MAX_MANIFEST_BYTES:
        raise ProductReleaseError(f"{label} exceeds the size limit: {path.name}")
    try:
        return _json_object_bytes(path.read_bytes(), label)
    except OSError as error:
        raise ProductReleaseError(f"cannot read {label}: {error}") from error


def _safe_component(value: str, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}", value):
        raise ProductReleaseError(f"{label} is not a safe filename component: {value!r}")
    return value


def _validate_version(version: str) -> tuple[str, bool]:
    if not isinstance(version, str) or not SEMVER.fullmatch(version):
        raise ProductReleaseError(f"product version is not valid SemVer: {version!r}")
    match = SEMVER.fullmatch(version)
    assert match is not None
    prerelease = match.group(4)
    if prerelease and any(
        item.isdigit() and len(item) > 1 and item.startswith("0")
        for item in prerelease.split(".")
    ):
        raise ProductReleaseError("numeric prerelease identifiers must not contain leading zeroes")
    _safe_component(version, "product version")
    return "v" + version, prerelease is not None


def _expected_pairs(value: str) -> set[tuple[str, str]]:
    try:
        raw = json.loads(value)
    except json.JSONDecodeError as error:
        raise ProductReleaseError(f"expected target/profile matrix is invalid JSON: {error}") from error
    if not isinstance(raw, list) or not raw:
        raise ProductReleaseError("expected target/profile matrix must be a non-empty JSON array")
    result: set[tuple[str, str]] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ProductReleaseError("expected target/profile entries must be objects")
        target = item.get("target")
        profile = item.get("profile")
        if (
            not isinstance(target, str)
            or not re.fullmatch(r"(linux|macos|windows)-(x86_64|arm64)", target)
            or target == "windows-arm64"
        ):
            raise ProductReleaseError(f"invalid expected native target: {target!r}")
        if profile not in PRODUCT_PROFILES:
            raise ProductReleaseError(f"invalid expected product profile: {profile!r}")
        pair = (target, profile)
        if pair in result:
            raise ProductReleaseError(f"duplicate expected target/profile: {target}/{profile}")
        result.add(pair)
    return result


def _target_id(target: Any) -> str:
    if not isinstance(target, dict):
        raise ProductReleaseError("package manifest has no target identity")
    os_name = target.get("os")
    architecture = target.get("architecture")
    abi = target.get("abi")
    if not all(isinstance(item, str) and item for item in (os_name, architecture, abi)):
        raise ProductReleaseError("package target must identify OS, architecture and ABI")
    normalized_os = {"darwin": "macos"}.get(os_name, os_name)
    if normalized_os not in {"linux", "macos", "windows"}:
        raise ProductReleaseError(f"unsupported target operating system: {os_name!r}")
    if architecture not in {"x86_64", "arm64"}:
        raise ProductReleaseError(f"unsupported target architecture: {architecture!r}")
    if normalized_os == "linux" and not re.fullmatch(r"gnu-glibc-[0-9]+\\.[0-9]+", abi):
        raise ProductReleaseError(f"unsupported Linux target ABI: {abi!r}")
    if normalized_os == "macos" and not re.fullmatch(r"macos-[0-9]+", abi):
        raise ProductReleaseError(f"unsupported macOS target ABI: {abi!r}")
    if normalized_os == "windows" and (
        architecture != "x86_64" or abi != "windows-ucrt64"
    ):
        raise ProductReleaseError("Windows product assets must use the x86_64 UCRT64 ABI")
    return f"{normalized_os}-{architecture}"


def _artifact_files(directory: Path) -> tuple[Path, Path, Path]:
    if directory.is_symlink() or not directory.is_dir():
        raise ProductReleaseError(f"downloaded artifact directory is missing or unsafe: {directory}")
    entries = sorted(directory.iterdir(), key=lambda item: item.name)
    if any(item.is_symlink() or not item.is_file() for item in entries):
        raise ProductReleaseError(f"artifact contains a symlink, directory or special file: {directory.name}")
    archives = [item for item in entries if item.name.endswith(ARCHIVE_SUFFIXES)]
    checksums = [item for item in entries if item.name.endswith(".sha256")]
    manifests = [item for item in entries if item.name.endswith(".manifest.json")]
    if len(entries) != 3 or len(archives) != 1 or len(checksums) != 1 or len(manifests) != 1:
        raise ProductReleaseError(
            f"artifact {directory.name} must contain exactly one archive, checksum and package manifest"
        )
    archive, checksum, manifest = archives[0], checksums[0], manifests[0]
    if checksum.name != archive.name + ".sha256":
        raise ProductReleaseError(f"checksum sidecar does not match archive name in {directory.name}")
    if archive.stat().st_size <= 0:
        raise ProductReleaseError(f"application archive is empty: {archive.name}")
    return archive, checksum, manifest


def _safe_member_name(name: str, label: str) -> tuple[str, str]:
    if not isinstance(name, str) or not name or "\\" in name or name.startswith("/"):
        raise ProductReleaseError(f"unsafe archive member in {label}: {name!r}")
    normalized = name[:-1] if name.endswith("/") else name
    parts = normalized.split("/")
    if (
        not normalized
        or not parts
        or any(part in {"", ".", ".."} for part in parts)
        or PurePosixPath(normalized).as_posix() != normalized
        or re.match(r"^[A-Za-z]:", parts[0])
    ):
        raise ProductReleaseError(f"unsafe archive member in {label}: {name!r}")
    return normalized, parts[0]


def _read_tar_metadata(path: Path) -> tuple[dict[str, Any], dict[str, Any], str]:
    label = path.name
    try:
        with tarfile.open(path, mode="r:gz") as archive:
            members = archive.getmembers()
            if not members or len(members) > MAX_ARCHIVE_MEMBERS:
                raise ProductReleaseError(f"archive member count is invalid in {label}")
            roots: set[str] = set()
            names: set[str] = set()
            total = 0
            required: dict[str, tarfile.TarInfo] = {}
            for member in members:
                normalized, root = _safe_member_name(member.name, label)
                if normalized.casefold() in names:
                    raise ProductReleaseError(f"archive contains duplicate/case-colliding paths: {member.name}")
                names.add(normalized.casefold())
                roots.add(root)
                if member.isdir():
                    continue
                if not member.isreg():
                    raise ProductReleaseError(f"archive contains a link or special file: {member.name}")
                if member.size < 0 or member.size > MAX_ARCHIVE_BYTES:
                    raise ProductReleaseError(f"archive member exceeds size limit: {member.name}")
                total += member.size
                if total > MAX_ARCHIVE_BYTES:
                    raise ProductReleaseError(f"archive exceeds uncompressed size limit: {label}")
                if normalized.endswith("/BUILD-INFO.json") or normalized.endswith(
                    "/share/cdin/registry-manifest.json"
                ):
                    required[normalized.split("/", 1)[1]] = member
            if len(roots) != 1:
                raise ProductReleaseError(f"archive must contain exactly one application root: {label}")
            required_build = "BUILD-INFO.json"
            required_registry = "share/cdin/registry-manifest.json"
            if set(required) != {required_build, required_registry}:
                raise ProductReleaseError(f"archive is missing required product metadata: {label}")
            payloads: dict[str, bytes] = {}
            for key, member in required.items():
                if member.size > MAX_METADATA_BYTES:
                    raise ProductReleaseError(f"embedded metadata exceeds size limit: {key}")
                stream = archive.extractfile(member)
                if stream is None:
                    raise ProductReleaseError(f"cannot read embedded metadata: {key}")
                payload = stream.read(MAX_METADATA_BYTES + 1)
                if len(payload) > MAX_METADATA_BYTES:
                    raise ProductReleaseError(f"embedded metadata exceeds size limit: {key}")
                payloads[key] = payload
    except (OSError, tarfile.TarError) as error:
        raise ProductReleaseError(f"cannot inspect application archive {label}: {error}") from error
    build_info = _json_object_bytes(payloads[required_build], "embedded BUILD-INFO.json")
    registry_manifest = _json_object_bytes(
        payloads[required_registry], "embedded Registry Resolved Manifest"
    )
    registry_digest = hashlib.sha256(payloads[required_registry]).hexdigest()
    return build_info, registry_manifest, registry_digest


def _read_zip_metadata(path: Path) -> tuple[dict[str, Any], dict[str, Any], str]:
    label = path.name
    try:
        with zipfile.ZipFile(path, mode="r") as archive:
            infos = archive.infolist()
            if not infos or len(infos) > MAX_ARCHIVE_MEMBERS:
                raise ProductReleaseError(f"archive member count is invalid in {label}")
            roots: set[str] = set()
            names: set[str] = set()
            total = 0
            required: dict[str, zipfile.ZipInfo] = {}
            for info in infos:
                normalized, root = _safe_member_name(info.filename, label)
                if normalized.casefold() in names:
                    raise ProductReleaseError(f"archive contains duplicate/case-colliding paths: {info.filename}")
                names.add(normalized.casefold())
                roots.add(root)
                mode = (info.external_attr >> 16) & 0xFFFF
                file_type = stat.S_IFMT(mode)
                if info.is_dir():
                    if file_type not in {0, stat.S_IFDIR}:
                        raise ProductReleaseError(f"archive contains a special directory entry: {info.filename}")
                    continue
                if file_type not in {0, stat.S_IFREG}:
                    raise ProductReleaseError(f"archive contains a link or special file: {info.filename}")
                if info.flag_bits & 0x1:
                    raise ProductReleaseError(f"encrypted archive member is not supported: {info.filename}")
                if info.file_size < 0 or info.file_size > MAX_ARCHIVE_BYTES:
                    raise ProductReleaseError(f"archive member exceeds size limit: {info.filename}")
                total += info.file_size
                if total > MAX_ARCHIVE_BYTES:
                    raise ProductReleaseError(f"archive exceeds uncompressed size limit: {label}")
                if normalized.endswith("/BUILD-INFO.json") or normalized.endswith(
                    "/share/cdin/registry-manifest.json"
                ):
                    required[normalized.split("/", 1)[1]] = info
            if len(roots) != 1:
                raise ProductReleaseError(f"archive must contain exactly one application root: {label}")
            required_build = "BUILD-INFO.json"
            required_registry = "share/cdin/registry-manifest.json"
            if set(required) != {required_build, required_registry}:
                raise ProductReleaseError(f"archive is missing required product metadata: {label}")
            payloads: dict[str, bytes] = {}
            for key, info in required.items():
                if info.file_size > MAX_METADATA_BYTES:
                    raise ProductReleaseError(f"embedded metadata exceeds size limit: {key}")
                payload = archive.read(info)
                if len(payload) > MAX_METADATA_BYTES:
                    raise ProductReleaseError(f"embedded metadata exceeds size limit: {key}")
                payloads[key] = payload
    except (OSError, zipfile.BadZipFile, RuntimeError) as error:
        raise ProductReleaseError(f"cannot inspect application archive {label}: {error}") from error
    build_info = _json_object_bytes(payloads[required_build], "embedded BUILD-INFO.json")
    registry_manifest = _json_object_bytes(
        payloads[required_registry], "embedded Registry Resolved Manifest"
    )
    registry_digest = hashlib.sha256(payloads[required_registry]).hexdigest()
    return build_info, registry_manifest, registry_digest


def _verify_package(
    *,
    archive: Path,
    checksum: Path,
    package_manifest_path: Path,
    repository: str,
    source_sha: str,
    source_run_id: int,
    source_run_attempt: int,
    product_version: str,
    pair: tuple[str, str],
) -> dict[str, Any]:
    package = _json_object(package_manifest_path, "installed product distribution manifest")
    target = package.get("target")
    target_id = _target_id(target)
    profile = package.get("profile")
    if (target_id, profile) != pair:
        raise ProductReleaseError(f"package identity does not match artifact directory: {pair}")
    if (
        package.get("product") != "com.cdin.editor"
        or package.get("version") != product_version
        or package.get("source_commit") != source_sha
    ):
        raise ProductReleaseError(f"product/version/source provenance mismatch for {target_id}/{profile}")
    workflow = package.get("workflow")
    if not isinstance(workflow, dict):
        raise ProductReleaseError(f"package manifest lacks workflow provenance for {target_id}/{profile}")
    if (
        str(workflow.get("run_id")) != str(source_run_id)
        or str(workflow.get("run_attempt")) != str(source_run_attempt)
    ):
        raise ProductReleaseError(f"package workflow identity mismatch for {target_id}/{profile}")
    archive_identity = package.get("archive")
    if not isinstance(archive_identity, dict):
        raise ProductReleaseError(f"package manifest lacks archive identity for {target_id}/{profile}")
    if (
        archive_identity.get("name") != archive.name
        or archive_identity.get("size_bytes") != archive.stat().st_size
        or not isinstance(archive_identity.get("sha256"), str)
        or not HEX_SHA256.fullmatch(archive_identity["sha256"])
    ):
        raise ProductReleaseError(f"archive name/size/digest manifest mismatch for {target_id}/{profile}")
    digest = sha256_file(archive)
    if digest != archive_identity["sha256"]:
        raise ProductReleaseError(f"application archive digest mismatch for {target_id}/{profile}")
    try:
        sidecar = checksum.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError) as error:
        raise ProductReleaseError(f"cannot read checksum sidecar: {error}") from error
    if sidecar != f"{digest}  {archive.name}":
        raise ProductReleaseError(f"checksum sidecar mismatch for {target_id}/{profile}")
    if not isinstance(package.get("registry_manifest_sha256"), str) or not HEX_SHA256.fullmatch(
        package["registry_manifest_sha256"]
    ):
        raise ProductReleaseError(f"invalid Registry Manifest digest for {target_id}/{profile}")

    if archive.name.endswith(".tar.gz"):
        build_info, registry_manifest, registry_digest = _read_tar_metadata(archive)
    elif archive.name.endswith(".zip"):
        build_info, registry_manifest, registry_digest = _read_zip_metadata(archive)
    else:
        raise ProductReleaseError(f"unsupported product archive type: {archive.name}")
    if registry_digest != package["registry_manifest_sha256"]:
        raise ProductReleaseError(f"embedded Registry Manifest digest mismatch for {target_id}/{profile}")
    if (
        build_info.get("product") != "com.cdin.editor"
        or build_info.get("product_version") != product_version
        or build_info.get("source_commit") != source_sha
        or build_info.get("target") != target
        or build_info.get("profile") != profile
        or build_info.get("registry_manifest_sha256") != registry_digest
        or build_info.get("components") != package.get("components")
        or build_info.get("environment_contracts") != package.get("environment_contracts")
        or build_info.get("build_dependencies") != package.get("build_dependencies")
    ):
        raise ProductReleaseError(f"embedded BUILD-INFO identity mismatch for {target_id}/{profile}")
    resolution = registry_manifest.get("resolution")
    if not isinstance(resolution, dict) or resolution.get("target") != target:
        raise ProductReleaseError(f"embedded Registry Manifest target mismatch for {target_id}/{profile}")
    if registry_manifest.get("registry_version") != package.get("registry_version"):
        raise ProductReleaseError(f"Registry version mismatch for {target_id}/{profile}")

    return {
        "target": target_id,
        "target_identity": target,
        "profile": profile,
        "product_version": product_version,
        "registry_version": package.get("registry_version"),
        "registry_manifest_sha256": registry_digest,
        "components": package.get("components", []),
        "environment_contracts": package.get("environment_contracts", []),
        "build_dependencies": package.get("build_dependencies", {}),
        "archive": {
            "name": archive.name,
            "size_bytes": archive.stat().st_size,
            "sha256": digest,
        },
        "checksum": checksum.name,
        "package_manifest": package_manifest_path.name,
    }


def _write_checksum_inventory(directory: Path, names: list[str]) -> str:
    lines = []
    for name in sorted(names):
        path = directory / name
        lines.append(f"{sha256_file(path)}  {name}")
    content = "\n".join(lines) + "\n"
    (directory / "SHA256SUMS").write_text(content, encoding="ascii")
    return content


def prepare_product_release(
    *,
    artifact_root: str | Path,
    output_directory: str | Path,
    repository: str,
    source_workflow_path: str,
    source_sha: str,
    source_run_id: str,
    source_run_attempt: str,
    product_prefix: str,
    product_version: str,
    expected_target_profiles: str,
) -> dict[str, Any]:
    """Verify every installed-product artifact and prepare an immutable release set."""
    tag_name, prerelease = _validate_version(product_version)
    if not FULL_SHA.fullmatch(source_sha):
        raise ProductReleaseError("source SHA must be a full lowercase 40-character commit SHA")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ProductReleaseError("repository must use owner/name form")
    workflow_path = PurePosixPath(source_workflow_path)
    if (
        not source_workflow_path.startswith(".github/workflows/")
        or not source_workflow_path.endswith((".yml", ".yaml"))
        or workflow_path.is_absolute()
        or any(part in {"", ".", ".."} for part in workflow_path.parts)
        or workflow_path.as_posix() != source_workflow_path
    ):
        raise ProductReleaseError("source workflow path must identify a safe repository workflow file")
    if (
        not source_run_id.isdigit()
        or int(source_run_id) <= 0
        or not source_run_attempt.isdigit()
        or int(source_run_attempt) <= 0
    ):
        raise ProductReleaseError("workflow run ID and attempt must be positive decimal integers")
    product = _safe_component(product_prefix, "product prefix")
    expected = _expected_pairs(expected_target_profiles)
    root = Path(artifact_root)
    output = Path(output_directory)
    if root.is_symlink() or not root.is_dir():
        raise ProductReleaseError(f"downloaded artifact root is missing or unsafe: {root}")
    if output.exists() or output.is_symlink():
        if output.is_symlink() or not output.is_dir() or any(output.iterdir()):
            raise ProductReleaseError(f"product release output directory must be empty: {output}")
    else:
        output.mkdir(parents=True, exist_ok=False)

    directories = sorted(root.iterdir(), key=lambda item: item.name)
    if len(directories) != len(expected):
        raise ProductReleaseError(
            f"expected {len(expected)} downloaded target/profile artifacts, found {len(directories)}"
        )
    seen: set[tuple[str, str]] = set()
    packages: list[dict[str, Any]] = []
    assets: list[dict[str, Any]] = []
    for directory in directories:
        archive, checksum, package_manifest_path = _artifact_files(directory)
        package = _json_object(package_manifest_path, "installed product distribution manifest")
        target_id = _target_id(package.get("target"))
        profile = package.get("profile")
        pair = (target_id, profile)
        if pair not in expected:
            raise ProductReleaseError(f"unexpected target/profile artifact: {target_id}/{profile}")
        if pair in seen:
            raise ProductReleaseError(f"duplicate target/profile artifact: {target_id}/{profile}")
        if directory.name != f"{product}-installed-product-{target_id}-{profile}":
            raise ProductReleaseError(f"artifact directory name does not match package identity: {directory.name}")
        raw_os = package.get("target", {}).get("os")
        architecture = package.get("target", {}).get("architecture")
        archive_stem = f"{product}-{product_version}-{raw_os}-{architecture}-{profile}"
        expected_suffix = ".zip" if raw_os == "windows" else ".tar.gz"
        if archive.name != archive_stem + expected_suffix:
            raise ProductReleaseError(f"archive filename does not match product/target/profile: {archive.name}")
        if package_manifest_path.name != archive_stem + ".manifest.json":
            raise ProductReleaseError(f"package manifest filename does not match product/target/profile: {package_manifest_path.name}")
        seen.add(pair)
        package_info = _verify_package(
            archive=archive,
            checksum=checksum,
            package_manifest_path=package_manifest_path,
            repository=repository,
            source_sha=source_sha,
            source_run_id=int(source_run_id),
            source_run_attempt=int(source_run_attempt),
            product_version=product_version,
            pair=pair,
        )
        for path in (archive, checksum, package_manifest_path):
            destination = output / path.name
            if destination.exists() or destination.is_symlink():
                raise ProductReleaseError(f"duplicate product release asset: {path.name}")
            shutil.copyfile(path, destination)
            assets.append({
                "name": destination.name,
                "kind": (
                    "application-archive" if path == archive
                    else "sha256-checksum" if path == checksum
                    else "package-manifest"
                ),
                "target": target_id,
                "profile": profile,
                "size_bytes": destination.stat().st_size,
                "sha256": sha256_file(destination),
            })
        packages.append(package_info)

    missing = expected - seen
    if missing:
        formatted = ", ".join(f"{target}/{profile}" for target, profile in sorted(missing))
        raise ProductReleaseError(f"product release is missing target/profile artifacts: {formatted}")

    manifest_name = f"{product}-{product_version}-release-manifest.json"
    manifest = {
        "schema_version": 1,
        "product": "com.cdin.editor",
        "product_prefix": product,
        "version": product_version,
        "tag": tag_name,
        "prerelease": prerelease,
        "repository": repository,
        "source_commit": source_sha,
        "source_workflow": {
            "path": source_workflow_path,
            "event": "workflow_dispatch",
            "branch": "main",
            "run_id": int(source_run_id),
            "run_attempt": int(source_run_attempt),
        },
        "target_profiles": [
            {"target": target, "profile": profile}
            for target, profile in sorted(expected)
        ],
        "packages": sorted(packages, key=lambda item: (item["target"], item["profile"])),
        "assets": sorted(assets, key=lambda item: item["name"]),
    }
    manifest_path = output / manifest_name
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    checksum_names = [path.name for path in output.iterdir()]
    _write_checksum_inventory(output, checksum_names)
    return verify_product_release_assets(
        output_directory=output,
        manifest_name=manifest_name,
        source_sha=source_sha,
        repository=repository,
        product_version=product_version,
        expected_target_profiles=expected_target_profiles,
    )


def verify_product_release_assets(
    *,
    output_directory: str | Path,
    manifest_name: str,
    source_sha: str,
    repository: str,
    product_version: str,
    expected_target_profiles: str,
) -> dict[str, Any]:
    """Independently verify the complete candidate asset set before publication."""
    tag_name, prerelease = _validate_version(product_version)
    if not FULL_SHA.fullmatch(source_sha):
        raise ProductReleaseError("source SHA must be a full lowercase 40-character commit SHA")
    root = Path(output_directory)
    if root.is_symlink() or not root.is_dir():
        raise ProductReleaseError("product release asset directory is missing or unsafe")
    if Path(manifest_name).name != manifest_name:
        raise ProductReleaseError("product release manifest name is unsafe")
    manifest = _json_object(root / manifest_name, "product release manifest")
    product_prefix = _safe_component(manifest.get("product_prefix"), "product prefix")
    if manifest_name != f"{product_prefix}-{product_version}-release-manifest.json":
        raise ProductReleaseError("product release manifest filename does not match product/version")
    expected = _expected_pairs(expected_target_profiles)
    if (
        manifest.get("product") != "com.cdin.editor"
        or manifest.get("version") != product_version
        or manifest.get("tag") != tag_name
        or manifest.get("prerelease") is not prerelease
        or manifest.get("source_commit") != source_sha
        or manifest.get("repository") != repository
    ):
        raise ProductReleaseError("product release manifest identity does not match this promotion")
    source_workflow = manifest.get("source_workflow")
    if not isinstance(source_workflow, dict) or (
        source_workflow.get("event") != "workflow_dispatch"
        or source_workflow.get("branch") != "main"
    ):
        raise ProductReleaseError("product release manifest source workflow is not an accepted main dispatch")
    workflow_path = source_workflow.get("path")
    if (
        not isinstance(workflow_path, str)
        or not workflow_path.startswith(".github/workflows/")
        or not workflow_path.endswith((".yml", ".yaml"))
        or PurePosixPath(workflow_path).as_posix() != workflow_path
        or any(part in {"", ".", ".."} for part in PurePosixPath(workflow_path).parts)
    ):
        raise ProductReleaseError("product release manifest source workflow path is unsafe")
    run_id = source_workflow.get("run_id")
    run_attempt = source_workflow.get("run_attempt")
    if (
        not isinstance(run_id, int) or isinstance(run_id, bool) or run_id <= 0
        or not isinstance(run_attempt, int) or isinstance(run_attempt, bool) or run_attempt <= 0
    ):
        raise ProductReleaseError("product release manifest workflow run identity is invalid")
    pairs_raw = manifest.get("target_profiles")
    if not isinstance(pairs_raw, list) or any(not isinstance(item, dict) for item in pairs_raw):
        raise ProductReleaseError("product release target/profile inventory is malformed")
    pairs = [(item.get("target"), item.get("profile")) for item in pairs_raw]
    if len(pairs) != len(expected) or set(pairs) != expected:
        raise ProductReleaseError("product release target/profile inventory is incomplete or duplicated")
    packages_raw = manifest.get("packages")
    if not isinstance(packages_raw, list) or any(not isinstance(item, dict) for item in packages_raw):
        raise ProductReleaseError("product release package inventory is malformed")
    package_pairs = [(item.get("target"), item.get("profile")) for item in packages_raw]
    if len(package_pairs) != len(expected) or set(package_pairs) != expected:
        raise ProductReleaseError("product release package inventory is incomplete or duplicated")
    assets_raw = manifest.get("assets")
    if not isinstance(assets_raw, list) or not assets_raw:
        raise ProductReleaseError("product release manifest has no asset inventory")

    seen_names: set[str] = set()
    records: dict[str, dict[str, Any]] = {}
    kinds: dict[tuple[str, str], set[str]] = {}
    for item in assets_raw:
        if not isinstance(item, dict):
            raise ProductReleaseError("product release manifest contains an invalid asset record")
        name, digest, size = item.get("name"), item.get("sha256"), item.get("size_bytes")
        pair = (item.get("target"), item.get("profile"))
        kind = item.get("kind")
        if (
            not isinstance(name, str)
            or Path(name).name != name
            or name in {"", ".", ".."}
            or name in seen_names
            or not isinstance(digest, str)
            or not HEX_SHA256.fullmatch(digest)
            or not isinstance(size, int)
            or isinstance(size, bool)
            or size <= 0
            or pair not in expected
            or kind not in {"application-archive", "sha256-checksum", "package-manifest"}
        ):
            raise ProductReleaseError("product release manifest contains an unsafe or duplicate asset")
        path = root / name
        if path.is_symlink() or not path.is_file():
            raise ProductReleaseError(f"product release asset is missing or unsafe: {name}")
        if path.stat().st_size != size or sha256_file(path) != digest:
            raise ProductReleaseError(f"product release asset digest/size mismatch: {name}")
        seen_names.add(name)
        records[name] = item
        asset_kinds = kinds.setdefault(pair, set())
        if kind in asset_kinds:
            raise ProductReleaseError(f"duplicate asset kind for {pair[0]}/{pair[1]}: {kind}")
        asset_kinds.add(kind)

    required_kinds = {"application-archive", "sha256-checksum", "package-manifest"}
    for pair in expected:
        if kinds.get(pair) != required_kinds:
            raise ProductReleaseError(f"product release asset kinds are incomplete for {pair[0]}/{pair[1]}")

    for package in packages_raw:
        pair = (package["target"], package["profile"])
        archive = package.get("archive")
        if not isinstance(archive, dict):
            raise ProductReleaseError(f"package inventory lacks archive identity for {pair}")
        refs = {
            "application-archive": archive.get("name"),
            "sha256-checksum": package.get("checksum"),
            "package-manifest": package.get("package_manifest"),
        }
        for kind, name in refs.items():
            record = records.get(name)
            if (
                record is None
                or record.get("kind") != kind
                or (record.get("target"), record.get("profile")) != pair
            ):
                raise ProductReleaseError(f"package/asset inventory mismatch for {pair[0]}/{pair[1]}")
        archive_path = root / archive["name"]
        checksum_path = root / package["checksum"]
        manifest_path = root / package["package_manifest"]
        if checksum_path.read_text(encoding="ascii").strip() != f'{archive["sha256"]}  {archive["name"]}':
            raise ProductReleaseError(f"archive checksum sidecar mismatch for {pair[0]}/{pair[1]}")
        package_manifest = _json_object(manifest_path, "package manifest")
        if (
            package_manifest.get("version") != product_version
            or package_manifest.get("source_commit") != source_sha
            or package_manifest.get("profile") != pair[1]
            or _target_id(package_manifest.get("target")) != pair[0]
            or package_manifest.get("registry_manifest_sha256") != package.get("registry_manifest_sha256")
        ):
            raise ProductReleaseError(f"package manifest provenance mismatch for {pair[0]}/{pair[1]}")
        package_archive = package_manifest.get("archive")
        if (
            not isinstance(package_archive, dict)
            or package_archive.get("name") != archive["name"]
            or package_archive.get("sha256") != archive["sha256"]
            or package_archive.get("size_bytes") != archive["size_bytes"]
            or archive_path.stat().st_size != archive["size_bytes"]
        ):
            raise ProductReleaseError(f"package archive identity mismatch for {pair[0]}/{pair[1]}")
        embedded_package = _verify_package(
            archive=archive_path,
            checksum=checksum_path,
            package_manifest_path=manifest_path,
            repository=repository,
            source_sha=source_sha,
            source_run_id=run_id,
            source_run_attempt=run_attempt,
            product_version=product_version,
            pair=pair,
        )
        if embedded_package != package:
            raise ProductReleaseError(f"independent package verification differs from release inventory for {pair[0]}/{pair[1]}")

    checksum_path = root / "SHA256SUMS"
    if checksum_path.is_symlink() or not checksum_path.is_file():
        raise ProductReleaseError("product SHA256SUMS is missing or unsafe")
    checksum_expected_names = seen_names | {manifest_name}
    checksum_lines: dict[str, str] = {}
    for line in checksum_path.read_text(encoding="ascii").splitlines():
        try:
            digest, name = line.split("  ", 1)
        except ValueError as error:
            raise ProductReleaseError("SHA256SUMS contains a malformed line") from error
        if name in checksum_lines or not HEX_SHA256.fullmatch(digest):
            raise ProductReleaseError("SHA256SUMS contains duplicate or malformed entries")
        checksum_lines[name] = digest
    if set(checksum_lines) != checksum_expected_names:
        raise ProductReleaseError("SHA256SUMS inventory is incomplete or contains unexpected files")
    for name, digest in checksum_lines.items():
        if sha256_file(root / name) != digest:
            raise ProductReleaseError(f"SHA256SUMS digest mismatch: {name}")
    expected_files = checksum_expected_names | {"SHA256SUMS"}
    actual_files = {item.name for item in root.iterdir()}
    if actual_files != expected_files or any(item.is_symlink() or not item.is_file() for item in root.iterdir()):
        raise ProductReleaseError("product release asset directory contains untracked or unsafe files")
    return {
        "manifest_name": manifest_name,
        "manifest_sha256": sha256_file(root / manifest_name),
        "checksums_name": "SHA256SUMS",
        "source_commit": source_sha,
        "repository": repository,
        "tag": tag_name,
        "prerelease": prerelease,
        "package_count": len(expected),
        "asset_count": len(actual_files),
        "assets": sorted(actual_files),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "verify"):
        sub = subparsers.add_parser(name)
        sub.add_argument("--output-directory", required=True)
        sub.add_argument("--manifest-name", default="")
        sub.add_argument("--source-sha", required=True)
        sub.add_argument("--repository", required=True)
        sub.add_argument("--product-version", required=True)
        sub.add_argument("--expected-target-profiles", required=True)
        if name == "prepare":
            sub.add_argument("--artifact-root", required=True)
            sub.add_argument("--source-workflow-path", required=True)
            sub.add_argument("--source-run-id", required=True)
            sub.add_argument("--source-run-attempt", required=True)
            sub.add_argument("--product-prefix", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            result = prepare_product_release(
                artifact_root=args.artifact_root,
                output_directory=args.output_directory,
                repository=args.repository,
                source_workflow_path=args.source_workflow_path,
                source_sha=args.source_sha,
                source_run_id=args.source_run_id,
                source_run_attempt=args.source_run_attempt,
                product_prefix=args.product_prefix,
                product_version=args.product_version,
                expected_target_profiles=args.expected_target_profiles,
            )
        else:
            if not args.manifest_name:
                raise ProductReleaseError("--manifest-name is required for verification")
            result = verify_product_release_assets(
                output_directory=args.output_directory,
                manifest_name=args.manifest_name,
                source_sha=args.source_sha,
                repository=args.repository,
                product_version=args.product_version,
                expected_target_profiles=args.expected_target_profiles,
            )
    except ProductReleaseError as error:
        parser.exit(2, f"product release: {error}\n")
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
