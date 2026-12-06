from __future__ import annotations

import hashlib
import io
import json
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from pipeline.release.product import (  # noqa: E402
    ProductReleaseError,
    prepare_product_release,
    verify_product_release_assets,
)

SOURCE_SHA = "a" * 40
PRODUCT_VERSION = "0.3.0-beta.1"
WORKFLOW_PATH = ".github/workflows/product-acceptance.yml"
REPOSITORY = "cdin-editor/cdin"
RUN_ID = "123456789"
RUN_ATTEMPT = "2"
MATRIX = json.dumps([
    {"target": "linux-x86_64", "profile": "tui"},
    {"target": "macos-arm64", "profile": "gui-sdl"},
    {"target": "windows-x86_64", "profile": "tui"},
])


class ProductReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="pipeline-product-release-test-")
        self.root = Path(self.temporary.name)
        self.artifacts = self.root / "downloaded"
        self.artifacts.mkdir()
        self.output = self.root / "prepared"
        self.targets = [
            ("linux", "x86_64", "gnu-glibc-2.39", "tui", "linux-x86_64"),
            ("darwin", "arm64", "macos-15", "gui-sdl", "macos-arm64"),
            ("windows", "x86_64", "windows-ucrt64", "tui", "windows-x86_64"),
        ]
        for os_name, architecture, abi, profile, target_id in self.targets:
            self.write_artifact(
                os_name=os_name,
                architecture=architecture,
                abi=abi,
                profile=profile,
                target_id=target_id,
            )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    @staticmethod
    def _json_bytes(value: dict[str, Any]) -> bytes:
        return (json.dumps(value, sort_keys=True) + "\n").encode("utf-8")

    def write_artifact(
        self,
        *,
        os_name: str,
        architecture: str,
        abi: str,
        profile: str,
        target_id: str,
        source_sha: str = SOURCE_SHA,
        version: str = PRODUCT_VERSION,
        run_id: str = RUN_ID,
        run_attempt: str = RUN_ATTEMPT,
        archive_kind: str | None = None,
        member_override: list[tuple[str, bytes]] | None = None,
    ) -> Path:
        target = {"os": os_name, "architecture": architecture, "abi": abi}
        components = [
            {"component_id": "runtime", "variant": "default", "version": "1.1.0"},
            {"component_id": "backend", "variant": "default", "version": "1.2.2"},
        ]
        registry_manifest = {
            "schema_version": "1.1.0",
            "registry_version": "1.0.1",
            "resolution": {"target": target, "delivery_mode": "artifact"},
            "components": components,
            "environment_contracts": [
                {"contract_id": "org.cdin.kernel-abi", "version": "1.1.0"}
            ],
        }
        registry_bytes = self._json_bytes(registry_manifest)
        registry_digest = hashlib.sha256(registry_bytes).hexdigest()
        build_info = {
            "schema_version": 1,
            "product": "com.cdin.editor",
            "product_version": version,
            "source_commit": source_sha,
            "target": target,
            "profile": profile,
            "registry_version": "1.0.1",
            "registry_manifest_sha256": registry_digest,
            "components": components,
            "environment_contracts": [
                {"contract_id": "org.cdin.kernel-abi", "version": "1.1.0"}
            ],
            "build_dependencies": {"lua_c_api": "5.4.0"},
            "workflow": {"run_id": run_id, "run_attempt": run_attempt},
        }
        root_name = f"cdin-{version}-{os_name}-{architecture}-{profile}"
        is_zip = archive_kind == "zip" or (archive_kind is None and os_name == "windows")
        suffix = ".zip" if is_zip else ".tar.gz"
        archive_name = root_name + suffix
        manifest_name = root_name + ".manifest.json"
        artifact_dir = self.artifacts / f"cdin-installed-product-{target_id}-{profile}"
        artifact_dir.mkdir()
        archive_path = artifact_dir / archive_name
        members = member_override or [
            ("BUILD-INFO.json", self._json_bytes(build_info)),
            ("share/cdin/registry-manifest.json", registry_bytes),
            ("LICENSE", b"test license\n"),
        ]
        if is_zip:
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
                for name, payload in members:
                    bundle.writestr(f"{root_name}/{name}", payload)
        else:
            with tarfile.open(archive_path, "w:gz") as bundle:
                root_info = tarfile.TarInfo(root_name + "/")
                root_info.type = tarfile.DIRTYPE
                bundle.addfile(root_info)
                for name, payload in members:
                    info = tarfile.TarInfo(f"{root_name}/{name}")
                    info.size = len(payload)
                    bundle.addfile(info, io.BytesIO(payload))
        digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
        size = archive_path.stat().st_size
        (artifact_dir / (archive_name + ".sha256")).write_text(
            f"{digest}  {archive_name}\n", encoding="ascii"
        )
        package_manifest = {
            "schema_version": 1,
            "product": "com.cdin.editor",
            "version": version,
            "source_commit": source_sha,
            "target": target,
            "profile": profile,
            "registry_version": "1.0.1",
            "registry_manifest_sha256": registry_digest,
            "components": components,
            "environment_contracts": build_info["environment_contracts"],
            "build_dependencies": build_info["build_dependencies"],
            "archive": {"name": archive_name, "size_bytes": size, "sha256": digest},
            "workflow": {"run_id": run_id, "run_attempt": run_attempt},
        }
        (artifact_dir / manifest_name).write_bytes(self._json_bytes(package_manifest))
        return artifact_dir

    def prepare(self, **overrides: Any) -> dict[str, Any]:
        args = {
            "artifact_root": self.artifacts,
            "output_directory": self.output,
            "repository": REPOSITORY,
            "source_workflow_path": WORKFLOW_PATH,
            "source_sha": SOURCE_SHA,
            "source_run_id": RUN_ID,
            "source_run_attempt": RUN_ATTEMPT,
            "product_prefix": "cdin",
            "product_version": PRODUCT_VERSION,
            "expected_target_profiles": MATRIX,
        }
        args.update(overrides)
        return prepare_product_release(**args)

    def test_prepares_and_verifies_exact_versioned_target_profile_inventory(self) -> None:
        result = self.prepare()
        self.assertEqual(result["source_commit"], SOURCE_SHA)
        self.assertEqual(result["tag"], "v0.3.0-beta.1")
        self.assertTrue(result["prerelease"])
        self.assertEqual(result["package_count"], 3)
        self.assertEqual(result["asset_count"], 11)
        manifest = json.loads((self.output / result["manifest_name"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["source_workflow"]["event"], "workflow_dispatch")
        self.assertEqual(manifest["source_workflow"]["run_id"], int(RUN_ID))
        self.assertEqual(
            {(item["target"], item["profile"]) for item in manifest["packages"]},
            {("linux-x86_64", "tui"), ("macos-arm64", "gui-sdl"), ("windows-x86_64", "tui")},
        )
        self.assertTrue((self.output / "SHA256SUMS").is_file())
        verified = verify_product_release_assets(
            output_directory=self.output,
            manifest_name=result["manifest_name"],
            source_sha=SOURCE_SHA,
            repository=REPOSITORY,
            product_version=PRODUCT_VERSION,
            expected_target_profiles=MATRIX,
        )
        self.assertEqual(verified["manifest_sha256"], result["manifest_sha256"])

    def test_preserves_darwin_filename_while_normalizing_matrix_target(self) -> None:
        result = self.prepare()
        names = {path.name for path in self.output.iterdir()}
        self.assertIn(
            "cdin-0.3.0-beta.1-darwin-arm64-gui-sdl.tar.gz",
            names,
        )
        self.assertIn(
            "cdin-0.3.0-beta.1-darwin-arm64-gui-sdl.manifest.json",
            names,
        )
        self.assertEqual(result["package_count"], 3)

    def test_rejects_windows_arm64_target_matrix_entry(self) -> None:
        invalid_matrix = json.dumps([{"target": "windows-arm64", "profile": "tui"}])
        with self.assertRaisesRegex(ProductReleaseError, "invalid expected native target"):
            self.prepare(expected_target_profiles=invalid_matrix)

    def test_rejects_linux_target_with_unapproved_abi(self) -> None:
        directory = next(self.artifacts.glob("*linux-x86_64-tui"))
        package_path = next(directory.glob("*.manifest.json"))
        package = json.loads(package_path.read_text(encoding="utf-8"))
        package["target"]["abi"] = "gnu-glibc-2.invalid"
        package_path.write_text(json.dumps(package), encoding="utf-8")
        with self.assertRaisesRegex(ProductReleaseError, "unsupported Linux target ABI"):
            self.prepare()

    def test_rejects_missing_target_profile_artifact(self) -> None:
        directory = next(self.artifacts.glob("*windows-x86_64-tui"))
        for path in directory.iterdir():
            path.unlink()
        directory.rmdir()
        with self.assertRaisesRegex(ProductReleaseError, "expected 3 downloaded"):
            self.prepare()

    def test_rejects_artifact_from_another_source_commit(self) -> None:
        directory = next(self.artifacts.glob("*linux-x86_64-tui"))
        package_path = next(directory.glob("*.manifest.json"))
        package = json.loads(package_path.read_text(encoding="utf-8"))
        package["source_commit"] = "b" * 40
        package_path.write_text(json.dumps(package), encoding="utf-8")
        with self.assertRaisesRegex(ProductReleaseError, "source provenance mismatch"):
            self.prepare()

    def test_rejects_artifact_from_another_workflow_attempt(self) -> None:
        directory = next(self.artifacts.glob("*linux-x86_64-tui"))
        package_path = next(directory.glob("*.manifest.json"))
        package = json.loads(package_path.read_text(encoding="utf-8"))
        package["workflow"]["run_attempt"] = "1"
        package_path.write_text(json.dumps(package), encoding="utf-8")
        with self.assertRaisesRegex(ProductReleaseError, "workflow identity mismatch"):
            self.prepare()

    def test_rejects_wrong_product_version(self) -> None:
        directory = next(self.artifacts.glob("*linux-x86_64-tui"))
        package_path = next(directory.glob("*.manifest.json"))
        package = json.loads(package_path.read_text(encoding="utf-8"))
        package["version"] = "0.3.0-beta.2"
        package_path.write_text(json.dumps(package), encoding="utf-8")
        with self.assertRaisesRegex(ProductReleaseError, "version/source provenance mismatch"):
            self.prepare()

    def test_rejects_invalid_semver_leading_zero(self) -> None:
        with self.assertRaisesRegex(ProductReleaseError, "leading zeroes"):
            self.prepare(product_version="0.3.0-beta.01")

    def test_rejects_checksum_mismatch(self) -> None:
        directory = next(self.artifacts.glob("*linux-x86_64-tui"))
        checksum = next(directory.glob("*.sha256"))
        checksum.write_text("0" * 64 + "  " + checksum.name[:-7] + "\n", encoding="ascii")
        with self.assertRaisesRegex(ProductReleaseError, "checksum sidecar mismatch"):
            self.prepare()

    def test_rejects_embedded_registry_manifest_digest_mismatch(self) -> None:
        directory = next(self.artifacts.glob("*linux-x86_64-tui"))
        archive = next(directory.glob("*.tar.gz"))
        package_path = next(directory.glob("*.manifest.json"))
        package = json.loads(package_path.read_text(encoding="utf-8"))
        package["registry_manifest_sha256"] = "f" * 64
        package_path.write_text(json.dumps(package), encoding="utf-8")
        with self.assertRaisesRegex(ProductReleaseError, "embedded Registry Manifest digest mismatch"):
            self.prepare()

    def test_rejects_unsafe_archive_member(self) -> None:
        os_name, architecture, abi, profile, target_id = self.targets[0]
        for path in next(self.artifacts.glob("*linux-x86_64-tui")).iterdir():
            path.unlink()
        next(self.artifacts.glob("*linux-x86_64-tui")).rmdir()
        self.write_artifact(
            os_name=os_name,
            architecture=architecture,
            abi=abi,
            profile=profile,
            target_id=target_id,
            member_override=[
                ("../escape.txt", b"escape"),
                ("BUILD-INFO.json", b"{}"),
                ("share/cdin/registry-manifest.json", b"{}"),
            ],
        )
        with self.assertRaisesRegex(ProductReleaseError, "unsafe archive member"):
            self.prepare()

    def test_verifier_rejects_modified_archive_or_untracked_file(self) -> None:
        result = self.prepare()
        archive = next(self.output.glob("*.tar.gz"))
        archive.write_bytes(b"tampered")
        with self.assertRaisesRegex(ProductReleaseError, "asset digest/size mismatch"):
            verify_product_release_assets(
                output_directory=self.output,
                manifest_name=result["manifest_name"],
                source_sha=SOURCE_SHA,
                repository=REPOSITORY,
                product_version=PRODUCT_VERSION,
                expected_target_profiles=MATRIX,
            )

    def test_verifier_rejects_extra_files(self) -> None:
        result = self.prepare()
        (self.output / "unexpected.txt").write_text("extra", encoding="utf-8")
        with self.assertRaisesRegex(ProductReleaseError, "untracked or unsafe files"):
            verify_product_release_assets(
                output_directory=self.output,
                manifest_name=result["manifest_name"],
                source_sha=SOURCE_SHA,
                repository=REPOSITORY,
                product_version=PRODUCT_VERSION,
                expected_target_profiles=MATRIX,
            )


if __name__ == "__main__":
    unittest.main()
