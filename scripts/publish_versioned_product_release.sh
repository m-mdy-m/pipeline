#!/usr/bin/env bash
# Publish a versioned product prerelease from an exact successful workflow_dispatch run.
# Existing tags and published assets are immutable; conflicts fail closed.
set -euo pipefail

: "${GH_TOKEN:?GH_TOKEN is required}"
: "${REPOSITORY:?REPOSITORY is required}"
: "${SOURCE_RUN_ID:?SOURCE_RUN_ID is required}"
: "${SOURCE_RUN_ATTEMPT:?SOURCE_RUN_ATTEMPT is required}"
: "${SOURCE_WORKFLOW_PATH:?SOURCE_WORKFLOW_PATH is required}"
: "${SOURCE_BRANCH:?SOURCE_BRANCH is required}"
: "${SOURCE_SHA:?SOURCE_SHA is required}"
: "${RELEASE_TAG:?RELEASE_TAG is required}"
: "${PRODUCT_VERSION:?PRODUCT_VERSION is required}"
: "${PRODUCT_PREFIX:?PRODUCT_PREFIX is required}"
: "${ASSET_DIRECTORY:?ASSET_DIRECTORY is required}"
: "${MANIFEST_NAME:?MANIFEST_NAME is required}"

[[ "$SOURCE_BRANCH" == "main" ]]
[[ "$SOURCE_SHA" =~ ^[0-9a-f]{40}$ ]]
[[ "$SOURCE_RUN_ID" =~ ^[1-9][0-9]*$ && "$SOURCE_RUN_ATTEMPT" =~ ^[1-9][0-9]*$ ]]
[[ "$RELEASE_TAG" == "v$PRODUCT_VERSION" ]]
[[ "$PRODUCT_PREFIX" =~ ^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$ ]]

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

verify_source_and_tag() {
  gh api "repos/$REPOSITORY/actions/runs/$SOURCE_RUN_ID" > "$tmp/source-run.json"
  jq -e \
    --arg repo "$REPOSITORY" \
    --arg sha "$SOURCE_SHA" \
    --arg attempt "$SOURCE_RUN_ATTEMPT" \
    --arg workflow "$SOURCE_WORKFLOW_PATH" \
    '(.event == "workflow_dispatch") and
     (.conclusion == "success") and
     (.path == $workflow) and
     (.head_branch == "main") and
     (.head_sha == $sha) and
     (.repository.full_name == $repo) and
     (.head_repository.full_name == $repo) and
     ((.run_attempt | tostring) == $attempt)' \
    "$tmp/source-run.json" >/dev/null

  gh api "repos/$REPOSITORY/compare/$SOURCE_SHA...main" > "$tmp/main-ancestry.json"
  jq -e '(.status == "ahead") or (.status == "identical")' "$tmp/main-ancestry.json" >/dev/null

  gh api "repos/$REPOSITORY/git/ref/tags/$RELEASE_TAG" > "$tmp/tag-ref.json"
  local object_type object_sha tag_json depth=0
  object_type="$(jq -r '.object.type' "$tmp/tag-ref.json")"
  object_sha="$(jq -r '.object.sha' "$tmp/tag-ref.json")"
  while [[ "$object_type" == "tag" ]]; do
    (( depth += 1 ))
    (( depth <= 8 )) || { echo "Excessive annotated tag nesting." >&2; return 1; }
    tag_json="$(gh api "repos/$REPOSITORY/git/tags/$object_sha")"
    object_type="$(jq -r '.object.type' <<< "$tag_json")"
    object_sha="$(jq -r '.object.sha' <<< "$tag_json")"
  done
  [[ "$object_type" == "commit" && "$object_sha" == "$SOURCE_SHA" ]] || {
    echo "Tag $RELEASE_TAG does not resolve to the accepted source SHA." >&2
    return 1
  }
}

load_inventory() {
  gh api --paginate "repos/$REPOSITORY/releases/$RELEASE_ID/assets?per_page=100" \
    --jq '.[] | [.name, (.size | tostring), (.digest // ""), (.id | tostring)] | @tsv' > "$1"
}

asset_state() {
  python - "$1" "$2" "$3" <<'PY'
import hashlib, sys
from pathlib import Path
inventory, name, local_name = sys.argv[1:]
path = Path(local_name)
if path.is_symlink() or not path.is_file():
    raise SystemExit(f"unsafe or missing local asset: {path}")
digest = hashlib.sha256(path.read_bytes()).hexdigest()
matches = []
for line in Path(inventory).read_text(encoding="utf-8").splitlines():
    fields = line.split("\t")
    if len(fields) != 4:
        raise SystemExit("malformed GitHub asset inventory")
    if fields[0] == name:
        matches.append(fields)
if len(matches) > 1:
    raise SystemExit(f"duplicate remote asset name: {name}")
if not matches:
    print("missing")
    raise SystemExit(0)
_, size, remote_digest, _ = matches[0]
if size != str(path.stat().st_size) or remote_digest != f"sha256:{digest}":
    raise SystemExit(f"immutable asset conflict: {name}")
print("present")
PY
}

verify_inventory() {
  python - "$1" "$ASSET_DIRECTORY" "$2" <<'PY'
import hashlib, sys
from pathlib import Path
inventory, directory, names_file = sys.argv[1:]
remote = {}
for line in Path(inventory).read_text(encoding="utf-8").splitlines():
    fields = line.split("\t")
    if len(fields) != 4:
        raise SystemExit("malformed GitHub asset inventory")
    if fields[0] in remote:
        raise SystemExit(f"duplicate remote asset: {fields[0]}")
    remote[fields[0]] = fields
expected = {n for n in Path(names_file).read_text(encoding="utf-8").splitlines() if n}
if set(remote) != expected:
    raise SystemExit(f"asset inventory mismatch: missing={sorted(expected-set(remote))}, extra={sorted(set(remote)-expected)}")
root = Path(directory)
for name in expected:
    path = root / name
    if path.is_symlink() or not path.is_file():
        raise SystemExit(f"missing/unsafe local asset: {name}")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if remote[name][1] != str(path.stat().st_size) or remote[name][2] != f"sha256:{digest}":
        raise SystemExit(f"remote asset digest mismatch: {name}")
print(f"Verified {len(expected)} remote release assets.")
PY
}

upload_asset() {
  local path="$1" name encoded
  name="$(basename "$path")"
  [[ "$name" =~ ^[A-Za-z0-9._+-]+$ ]] || { echo "Unsafe asset name: $name" >&2; return 1; }
  encoded="$(python -c 'from urllib.parse import quote; import sys; print(quote(sys.argv[1], safe=""))' "$name")"
  curl --fail --silent --show-error \
    --header "Authorization: Bearer $GH_TOKEN" \
    --header 'Accept: application/vnd.github+json' \
    --header 'X-GitHub-Api-Version: 2022-11-28' \
    --header 'Content-Type: application/octet-stream' \
    --data-binary "@$path" \
    "$UPLOAD_URL?name=$encoded" > "$tmp/upload.json"
  jq -e --arg name "$name" '.name == $name' "$tmp/upload.json" >/dev/null
}

verify_source_and_tag
PYTHONPATH=".pipeline/src" python -m pipeline.release.rolling verify \
  --output-directory "$ASSET_DIRECTORY" \
  --manifest-name "$MANIFEST_NAME" \
  --source-sha "$SOURCE_SHA" \
  --repository "$REPOSITORY" \
  --expected-target-profiles "$EXPECTED_TARGET_PROFILES" \
  --channel versioned \
  --release-tag "$RELEASE_TAG" \
  --product-version "$PRODUCT_VERSION" > "$tmp/local-verification.json"

find "$ASSET_DIRECTORY" -mindepth 1 -maxdepth 1 -type f -printf '%f\n' | sort > "$tmp/local-assets.txt"
[[ -s "$tmp/local-assets.txt" ]]
while IFS= read -r name; do
  [[ "$name" =~ ^[A-Za-z0-9._+-]+$ ]] || { echo "Unsafe asset name: $name" >&2; exit 1; }
done < "$tmp/local-assets.txt"
manifest_path="$ASSET_DIRECTORY/$MANIFEST_NAME"
[[ -s "$manifest_path" && -s "$manifest_path.sha256" ]]
manifest_sha="$(sha256sum "$manifest_path" | awk '{print $1}')"
grep -Fxq "$manifest_sha  $MANIFEST_NAME" "$manifest_path.sha256"

gh api --paginate "repos/$REPOSITORY/releases?per_page=100" > "$tmp/releases.json"
count="$(jq --arg tag "$RELEASE_TAG" '[.[] | select(.tag_name == $tag)] | length' "$tmp/releases.json")"
if [[ "$count" -gt 1 ]]; then
  echo "Multiple releases exist for immutable tag $RELEASE_TAG." >&2
  exit 1
fi
if [[ "$count" == "1" ]]; then
  RELEASE_ID="$(jq -r --arg tag "$RELEASE_TAG" '.[] | select(.tag_name == $tag) | .id' "$tmp/releases.json")"
  gh api "repos/$REPOSITORY/releases/$RELEASE_ID" > "$tmp/release.json"
  jq -e --arg tag "$RELEASE_TAG" '(.tag_name == $tag) and (.prerelease == true)' "$tmp/release.json" >/dev/null
  if [[ "$(jq -r '.draft' "$tmp/release.json")" == "false" ]]; then
    load_inventory "$tmp/remote-assets.tsv"
    verify_inventory "$tmp/remote-assets.tsv" "$tmp/local-assets.txt"
    echo "The immutable prerelease already exists with the exact asset inventory."
    exit 0
  fi
else
  notes="$(cat <<EOF
Verified installable product prerelease.

- Product version: \`$PRODUCT_VERSION\`
- Source commit: \`$SOURCE_SHA\`
- Product Acceptance run: [$SOURCE_RUN_ID](https://github.com/$REPOSITORY/actions/runs/$SOURCE_RUN_ID), attempt $SOURCE_RUN_ATTEMPT
- Authoritative inventory: \`$MANIFEST_NAME\`
- Inventory SHA-256: \`$manifest_sha\`

The packages were promoted only from a successful post-merge workflow_dispatch run on main. The release tag and all package manifests refer to the same immutable source commit.
EOF
)"
  gh api --method POST "repos/$REPOSITORY/releases" \
    -f tag_name="$RELEASE_TAG" \
    -f target_commitish="$SOURCE_SHA" \
    -f name="$PRODUCT_PREFIX $RELEASE_TAG" \
    -f body="$notes" \
    -F draft=true -F prerelease=true > "$tmp/release.json"
  RELEASE_ID="$(jq -r '.id' "$tmp/release.json")"
fi

[[ "$RELEASE_ID" =~ ^[1-9][0-9]*$ ]]
jq -e --arg tag "$RELEASE_TAG" --argjson id "$RELEASE_ID" \
  '(.id == $id) and (.tag_name == $tag) and (.draft == true) and (.prerelease == true)' \
  "$tmp/release.json" >/dev/null
upload_template="$(jq -r '.upload_url // empty' "$tmp/release.json")"
UPLOAD_URL="$(printf '%s' "$upload_template" | cut -d'{' -f1)"
[[ "$UPLOAD_URL" == "https://uploads.github.com/repos/$REPOSITORY/releases/$RELEASE_ID/assets" ]]

load_inventory "$tmp/remote-assets.tsv"
while IFS= read -r name; do
  path="$ASSET_DIRECTORY/$name"
  if [[ "$name" != "$MANIFEST_NAME" && "$name" != "$MANIFEST_NAME.sha256" ]]; then
    state="$(asset_state "$tmp/remote-assets.tsv" "$name" "$path")"
    if [[ "$state" == "missing" ]]; then upload_asset "$path"; load_inventory "$tmp/remote-assets.tsv"; fi
  fi
done < "$tmp/local-assets.txt"
for name in "$MANIFEST_NAME" "$MANIFEST_NAME.sha256"; do
  path="$ASSET_DIRECTORY/$name"
  state="$(asset_state "$tmp/remote-assets.tsv" "$name" "$path")"
  if [[ "$state" == "missing" ]]; then upload_asset "$path"; load_inventory "$tmp/remote-assets.tsv"; fi
done

verify_inventory "$tmp/remote-assets.tsv" "$tmp/local-assets.txt"
verify_source_and_tag
gh api --method PATCH "repos/$REPOSITORY/releases/$RELEASE_ID" \
  -f name="$PRODUCT_PREFIX $RELEASE_TAG" -F prerelease=true -F draft=false > "$tmp/published.json"
jq -e --arg tag "$RELEASE_TAG" '(.tag_name == $tag) and (.prerelease == true) and (.draft == false)' "$tmp/published.json" >/dev/null
verify_source_and_tag

echo "Published immutable product prerelease: https://github.com/$REPOSITORY/releases/tag/$RELEASE_TAG"
echo "Product version: $PRODUCT_VERSION"
echo "Source commit: $SOURCE_SHA"
echo "Manifest: $MANIFEST_NAME ($manifest_sha)"
