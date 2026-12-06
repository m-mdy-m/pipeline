from __future__ import annotations

from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "versioned-product-release.yml"


class VersionedProductReleaseWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = WORKFLOW.read_text(encoding="utf-8")

    def test_is_reusable_and_requires_exact_source_run_identity(self) -> None:
        for value in (
            "workflow_call:",
            "source-run-id:",
            "source-workflow-path:",
            "source-sha:",
            "product-version:",
            "expected-target-profiles:",
        ):
            with self.subTest(value=value):
                self.assertIn(value, self.workflow)
        source = self.workflow.split("name: Verify the exact successful Product Acceptance run", 1)[1]
        source = source.split("      - name:", 1)[0]
        for expression in (
            '(.event == "workflow_dispatch")',
            '(.status == "completed")',
            '(.conclusion == "success")',
            '(.path == $workflow)',
            '(.head_branch == "main")',
            '(.head_sha == $sha)',
            '(.repository.full_name == $repository)',
        ):
            self.assertIn(expression, source)

    def test_requires_source_commit_to_remain_reachable_from_main(self) -> None:
        self.assertIn('compare/$SOURCE_SHA...main', self.workflow)
        self.assertIn('(.status == "ahead") or (.status == "identical")', self.workflow)

    def test_downloads_only_artifacts_from_the_verified_source_run(self) -> None:
        download = self.workflow.split(
            "      - name: Download artifacts from the exact successful source run",
            1,
        )[1].split("      - name:", 1)[0]
        self.assertIn("repository: ${{ inputs.repository }}", download)
        self.assertIn("run-id: ${{ inputs.source-run-id }}", download)
        self.assertIn("github-token: ${{ github.token }}", download)
        self.assertIn("merge-multiple: false", download)

    def test_product_manifest_and_full_target_matrix_are_verified_before_tagging(self) -> None:
        prepare = self.workflow.split(
            "      - name: Prepare and independently verify the complete product release set",
            1,
        )[1].split("      - name:", 1)[0]
        self.assertIn("pipeline.release.product prepare", prepare)
        self.assertIn("pipeline.release.product verify", prepare)
        self.assertLess(
            self.workflow.index("Prepare and independently verify the complete product release set"),
            self.workflow.index("Create or verify the immutable tag and draft release"),
        )

    def test_tag_is_never_force_moved_and_must_resolve_to_the_accepted_sha(self) -> None:
        self.assertIn('git/tags" -f "tag=$TAG_NAME"', self.workflow)
        self.assertIn('-f "object=$SOURCE_SHA"', self.workflow)
        self.assertIn('[[ "$resolved" == "$SOURCE_SHA" ]]', self.workflow)
        self.assertNotIn("force=true", self.workflow)
        self.assertNotIn("git/refs/tags/$TAG_NAME", self.workflow.split("PATCH", 1)[-1])

    def test_assets_are_never_clobbered_or_deleted(self) -> None:
        self.assertIn("Refusing to overwrite an immutable conflicting asset", self.workflow)
        self.assertIn('item.get("digest") != "sha256:" + digest', self.workflow)
        self.assertNotIn("--clobber", self.workflow)
        self.assertNotIn("DELETE", self.workflow)
        self.assertIn("already_published", self.workflow)

    def test_optional_attestation_is_available(self) -> None:
        self.assertIn("attest-release:", self.workflow)
        self.assertIn("actions/attest@v4.2.2", self.workflow)
        self.assertIn("subject-path: product-assets/", self.workflow)
        self.assertIn("attestations: write", self.workflow)

    def test_release_assets_are_verified_before_draft_is_published(self) -> None:
        verify = self.workflow.index("Upload missing immutable assets and verify remote bytes")
        publish = self.workflow.index("Publish the verified draft Release")
        self.assertLess(verify, publish)
        self.assertIn("draft=false", self.workflow)
        self.assertIn("prerelease=$PRERELEASE", self.workflow)

    def test_publisher_is_serialized_without_cancelling_other_releases(self) -> None:
        self.assertIn("group: versioned-product-${{ inputs.repository }}-${{ inputs.product-version }}", self.workflow)
        self.assertIn("cancel-in-progress: false", self.workflow)


if __name__ == "__main__":
    unittest.main()
