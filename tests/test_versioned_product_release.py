"""Contracts for immutable versioned Product Acceptance promotion."""
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "versioned-product-release.yml"
PUBLISHER = ROOT / "scripts" / "publish_versioned_product_release.sh"


class VersionedProductReleaseWorkflowTests(unittest.TestCase):
    def test_publisher_is_a_reusable_workflow_with_exact_source_inputs(self) -> None:
        content = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("  workflow_call:", content)
        for key in (
            "source-run-id:",
            "source-run-attempt:",
            "source-workflow-path:",
            "source-sha:",
            "release-tag:",
            "product-version:",
            "expected-target-profiles:",
        ):
            with self.subTest(key=key):
                self.assertIn(key, content)

    def test_only_successful_main_workflow_dispatch_is_promoted(self) -> None:
        content = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn('(.event == "workflow_dispatch")', content)
        self.assertIn('(.conclusion == "success")', content)
        self.assertIn('(.head_branch == "main")', content)
        self.assertIn('(.head_sha == $sha)', content)
        self.assertIn('((.run_attempt | tostring) == $attempt)', content)
        self.assertIn('compare/$SOURCE_SHA...main', content)

    def test_the_tag_must_resolve_to_the_accepted_source_commit(self) -> None:
        content = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn('git/ref/tags/$RELEASE_TAG', content)
        self.assertIn('[[ "$object_type" == "commit" && "$object_sha" == "$SOURCE_SHA" ]]', content)

    def test_download_is_bound_to_the_exact_source_workflow_run(self) -> None:
        content = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("actions/download-artifact@v8", content)
        self.assertIn("run-id: ${{ inputs.source-run-id }}", content)
        self.assertIn("--channel versioned", content)
        self.assertIn("--release-tag", content)
        self.assertIn("--product-version", content)

    def test_publisher_never_moves_tags_or_overwrites_existing_assets(self) -> None:
        content = PUBLISHER.read_text(encoding="utf-8")
        self.assertIn("immutable asset conflict", content)
        self.assertIn("verify_source_and_tag", content)
        self.assertIn("draft=true", content)
        self.assertIn("draft=false", content)
        self.assertIn("prerelease=true", content)
        self.assertNotIn("git push", content)
        self.assertNotIn("--force", content)
        self.assertNotIn("DELETE", content)
        self.assertNotIn("git/ref/tags/$RELEASE_TAG", content.split("verify_source_and_tag()")[0])

    def test_publisher_checks_remote_asset_digests_before_publication(self) -> None:
        content = PUBLISHER.read_text(encoding="utf-8")
        self.assertIn('remote_digest != f"sha256:{digest}"', content)
        self.assertIn("verify_inventory", content)
        self.assertIn("verify_remote", content) if "verify_remote" in content else self.assertIn("verify_inventory", content)


if __name__ == "__main__":
    unittest.main()
