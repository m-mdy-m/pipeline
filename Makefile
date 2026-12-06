.PHONY: check docs-check workflow-inventory pipeline-config-check pipeline-tests

check: docs-check workflow-inventory pipeline-config-check pipeline-tests

docs-check:
	@test -s README.md
	@test -s LICENSE
	@test -s CHANGELOG.md
	@test -s pyproject.toml
	@test -s docs/index.md
	@test -s docs/getting-started.md
	@test -s docs/configuration.md
	@test -s docs/design.md
	@test -s docs/providers.md
	@test -s docs/benchmarking.md
	@test -s docs/releases.md
	@test -s docs/oci-packages.md
	@test -s docs/toolchains.md
	@test -s docs/development.md
	@test -s examples/README.md

workflow-inventory:
	@python -c "import pathlib; root=pathlib.Path('.'); files=list((root/'.github/workflows').glob('*.yml')); required={'ci-main.yml','ci.yml','docs-check.yml','benchmark.yml','benchmark-matrix.yml','benchmark-self.yml','release.yml','release-on-tag.yml','github-release-smoke.yml','source-release.yml','source-release-smoke.yml','docker-publish.yml','npm-publish.yml','pages.yml','python-publish.yml','security-check.yml','reusable-smoke.yml','release-assets-smoke.yml','dependency-review.yml','codeql.yml','zizmor.yml','yamllint.yml','typos.yml','pr-title.yml','python-compatibility.yml','scorecard.yml','toolchain-smoke.yml','benchmark-regression.yml','oci-publish.yml','oci-smoke-publish.yml','rolling-release.yml','versioned-product-release.yml'}; actions=root/'.github/actions'; wanted={'python-quality','python-setup','release-assets','run-pipeline','toolchain-quality','node-quality','go-quality','rust-quality','java-quality','dotnet-quality'}; absent=sorted(n for n in wanted if not (actions/n/'action.yml').is_file()); assert not absent, f'missing composite actions: {absent}'; missing=required-{p.name for p in files}; assert not missing, f'missing GitHub workflows: {sorted(missing)}'; template=root/'src/pipeline/providers/gitlab/workflows/ci.yml'; entry=root/'.gitlab-ci.yml'; assert template.is_file(), f'missing GitLab provider template: {template}'; assert 'local: /src/pipeline/providers/gitlab/workflows/ci.yml' in entry.read_text(encoding='utf-8'), '.gitlab-ci.yml must include the canonical provider template'; print(f'provider workflow inventory OK: {len(files)} GitHub workflows and 1 GitLab template')"

pipeline-config-check:
	@PYTHONPATH=src python -m pipeline validate --json

pipeline-tests:
	@PYTHONPATH=src python -m pipeline run test --json
