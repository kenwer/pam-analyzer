#!/bin/bash
set -euo pipefail
# This script guides you through the release process with confirmations at
# each step, like release.sh, but uses the GitHub CLI (gh) to check CI, rerun
# failed jobs, publish the GitHub release and watch the build. It automates the
# following tasks:
#
#   1. Update TOCs (Table of Contents) in README.md and FAQ.md
#      ./scripts/update-TOCs.sh
#
#   2. Run linter to check code quality
#      uv run ruff check
#
#   3. Check if the working directory is clean
#      git status
#
#   4. Update the version in pyproject.toml and uv.lock
#      uv version X.Y.Z
#
#   5. Update CITATION.cff (version and date-released)
#      sed -i "s/^version: .../version: .../; s/^date-released: .../date-released: .../"
#
#   6. Update the citation BibTeX block in README.md (version and year)
#      sed -i "s/version = {...}/version = {...}/; s/year    = {....}/year    = {....}/"
#
#   7. Adjust CHANGELOG.md (replace "## unreleased" with the new version and date)
#      sed -i "s/## unreleased/## [X.Y.Z] - YYYY-MM-DD/"
#
#   8. Commit the changes with a message like "Bump version to 0.2.0"
#      git add pyproject.toml uv.lock CITATION.cff README.md CHANGELOG.md && git commit -m "Bump version to X.Y.Z"
#
#   9. Push to remote and wait for every GitHub Actions run on the commit
#      git push --no-verify && gh run list --commit <sha>
#
#  10. Tag the release and push the tag
#      V="0.2.0"; git tag -a "v${V}" -m "Release version ${V}" && git push --no-verify origin "v${V}"
#
#  11. Publish the GitHub release, with the CHANGELOG section as its notes
#      gh release create "v${V}" --title "v${V}" --notes-file <section> --verify-tag
#
#  12. Watch the Build Distributable run that the published release triggers
#      gh run watch <run id> --exit-status
#
# Pushes are retried, and a push that reports an error but did reach the remote
# counts as done. When a CI run fails, the script can rerun its failed jobs.
#
# Requires gh, logged in with "gh auth login".
#
# Usage:
#   ./scripts/release-gh.sh                         # Run the release process
#   ./scripts/release-gh.sh --delete-tag            # Interactively select a tag to delete
#   ./scripts/release-gh.sh --delete-tag <version>  # Delete a specific tag and its GitHub release

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

# File paths
VERSION_FILE="pyproject.toml"
LOCK_FILE="uv.lock"
CITATION_FILE="CITATION.cff"
README_FILE="README.md"
CHANGELOG_FILE="CHANGELOG.md"
BUILD_WORKFLOW="build.yml"

# Helper functions
info() { echo -e "${BLUE}ℹ${NC} $1"; }
success() { echo -e "${GREEN}✓${NC} $1"; }
warn() { echo -e "${YELLOW}⚠${NC} $1"; }
error() { echo -e "${RED}✗${NC} $1"; exit 1; }

confirm() {
    local prompt="${1:-Continue?}"
    local yn
    while true; do
        # At end of input read fails and leaves yn empty, which would count as
        # "yes" for every remaining prompt, tagging included.
        if ! read -rp "$(echo -e "${YELLOW}?${NC} ${prompt} [Y/n]: ")" yn; then
            echo ""
            error "No answer (end of input), aborting."
        fi
        case $yn in
            [Yy]* | "" ) return 0;;
            [Nn]* ) return 1;;
            * ) echo "Please answer y or n.";;
        esac
    done
}

# Abort a transfer that stalls below 1 KB/s for 30s instead of hanging for
# minutes, so the retry loops below get a chance to run.
export GIT_HTTP_LOW_SPEED_LIMIT=1000
export GIT_HTTP_LOW_SPEED_TIME=30

# Usage: push_with_retry <remote ref> <expected object id> <git push args...>
# A push can land on the remote and still fail locally when the connection
# drops before the server's acknowledgement, so check the remote ref before
# retrying.
push_with_retry() {
    local ref="$1" expected="$2"
    shift 2
    local attempt remote_id
    for attempt in 1 2 3 4 5; do
        if git push --no-verify "$@"; then
            return 0
        fi
        remote_id=$(git ls-remote origin "$ref" 2>/dev/null | awk '{print $1}') || true
        if [[ "$remote_id" == "$expected" ]]; then
            success "Push reported an error, but ${ref} is on the remote"
            return 0
        fi
        warn "Push failed (attempt ${attempt}/5), retrying in $((attempt * 15))s..."
        sleep $((attempt * 15))
    done
    return 1
}

# Usage: wait_for_ci <commit sha>
# Waits until every workflow run on the commit has finished. Returns 0 when all
# succeeded, 1 when the user gives up on a failure.
wait_for_ci() {
    local sha="$1"
    local interval=20
    local runs id name status conclusion attempt url pending failed failed_ids
    local waited_for_start=0

    while true; do
        # A pending run has an empty conclusion. read collapses adjacent tabs,
        # so an empty field would shift the ones after it.
        if ! runs=$(gh run list --commit "$sha" --limit 100 \
            --json databaseId,name,status,conclusion,attempt,url \
            --jq '.[] | [.databaseId, .name, .status, (if .conclusion == "" then "-" else .conclusion end), .attempt, .url] | @tsv'); then
            warn "gh run list failed, retrying in ${interval}s..."
            sleep "$interval"
            continue
        fi

        if [[ -z "$runs" ]]; then
            echo "  Waiting for workflows to start..."
            sleep 15
            waited_for_start=$((waited_for_start + 15))
            if (( waited_for_start == 600 )); then
                warn "No workflow run after 10 min. Check https://github.com/${REPO_PATH}/actions"
            fi
            continue
        fi

        pending=0
        failed=""
        failed_ids=""
        while IFS=$'\t' read -r id name status conclusion attempt url; do
            if [[ "$status" != "completed" ]]; then
                pending=$((pending + 1))
            elif [[ "$conclusion" != "success" && "$conclusion" != "skipped" && "$conclusion" != "neutral" ]]; then
                failed+="  ${name} (${conclusion}, attempt ${attempt}): ${url}"$'\n'
                failed_ids+="${id} "
            fi
        done <<<"$runs"

        if (( pending > 0 )); then
            while IFS=$'\t' read -r id name status conclusion attempt url; do
                if [[ "$conclusion" == "-" ]]; then
                    echo "  ${name}: ${status}"
                else
                    echo "  ${name}: ${status} (${conclusion})"
                fi
            done <<<"$runs"
            sleep "$interval"
            continue
        fi

        if [[ -z "$failed" ]]; then
            return 0
        fi

        warn "CI failed:"
        printf '%s' "$failed"
        echo ""
        info "Runner timeouts and capacity problems often pass on a rerun."
        if ! confirm "Rerun the failed jobs and keep waiting?"; then
            return 1
        fi
        for id in $failed_ids; do
            if gh run rerun "$id" --failed; then
                success "Rerun requested: ${id}"
            else
                warn "Rerun request failed for ${id}. Rerun it on GitHub."
            fi
        done
        # Give a rerun time to move its run out of the completed state.
        sleep 30
    done
}

# Usage: changelog_section <version>
# Prints the CHANGELOG.md section of the version, heading included, up to the
# next version heading, without trailing blank lines.
changelog_section() {
    awk -v heading="## [$1]" '
        index($0, heading) == 1 { found = 1; print; next }
        found && /^## \[/ { exit }
        found { print }
    ' "$CHANGELOG_FILE" | awk 'NF { for (; blank > 0; blank--) print ""; print; next } { blank++ }'
}

# Usage: find_release_run <tag>
# Prints the id of the Build run that publishing the release triggered, waiting
# up to 3 min for it to appear. Prints nothing when none appears.
find_release_run() {
    local tag="$1" run_id attempt
    for attempt in $(seq 1 18); do
        run_id=$(gh run list --workflow "$BUILD_WORKFLOW" --event release --limit 20 \
            --json databaseId,headBranch \
            --jq ".[] | select(.headBranch == \"${tag}\") | .databaseId" 2>/dev/null | head -1) || true
        if [[ -n "$run_id" ]]; then
            echo "$run_id"
            return 0
        fi
        sleep 10
    done
}

# Check gh before anything changes, so a missing login doesn't stop the release
# halfway, after the bump commit is pushed.
if ! command -v gh >/dev/null; then
    error "gh is not installed. Install it from https://cli.github.com or use scripts/release.sh."
fi
if ! gh auth status >/dev/null 2>&1; then
    error "gh is not logged in. Run: gh auth login"
fi
REPO_PATH=$(gh repo view --json nameWithOwner --jq .nameWithOwner) \
    || error "gh cannot resolve the GitHub repository of this checkout."

# Handle --delete-tag option
if [[ "${1:-}" == "--delete-tag" ]]; then
    if [[ -n "${2:-}" ]]; then # Version provided as argument
        VERSION="$2"
    else
        # Show recent tags and prompt for selection
        echo ""
        info "Recent tags:"
        RECENT_TAGS=$(git tag --sort=-version:refname | head -3)
        if [[ -z "$RECENT_TAGS" ]]; then
            error "No tags found in this repository."
        fi
        LATEST_TAG=$(echo "$RECENT_TAGS" | head -1)
        echo "$RECENT_TAGS" | nl -w2 -s') '
        echo ""
        read -rp "$(echo -e "${YELLOW}?${NC} Enter tag to delete (default: ${LATEST_TAG}): ")" TAG_INPUT
        if [[ -z "$TAG_INPUT" ]]; then
            TAG="$LATEST_TAG"
        else
            TAG="$TAG_INPUT"
        fi
        # Strip 'v' prefix if present, normalize to ensure consistent format
        VERSION="${TAG#v}"
    fi
    TAG="v${VERSION}"

    HAS_RELEASE=0
    if gh release view "$TAG" >/dev/null 2>&1; then
        HAS_RELEASE=1
    fi

    echo ""
    if (( HAS_RELEASE )); then
        warn "This will delete the GitHub release ${TAG}, its assets, and tag ${TAG} locally and from the remote."
    else
        warn "This will delete tag ${TAG} locally and from the remote."
    fi
    echo ""

    if ! confirm "Delete ${TAG}?"; then
        info "Cancelled."
        exit 0
    fi

    # Delete the release first. Without its tag, a published release turns into
    # a draft that stays on GitHub.
    if (( HAS_RELEASE )); then
        info "Deleting GitHub release ${TAG}..."
        if gh release delete "$TAG" --yes; then
            success "GitHub release deleted"
        else
            error "Could not delete GitHub release ${TAG}. The tag is unchanged."
        fi
    fi

    info "Deleting local tag ${TAG}..."
    if git tag -d "${TAG}"; then
        success "Local tag deleted"
    else
        warn "Local tag not found or already deleted"
    fi

    info "Deleting remote tag ${TAG}..."
    if git push --no-verify origin ":${TAG}"; then
        success "Remote tag deleted"
    else
        warn "Remote tag not found or already deleted"
    fi

    echo ""
    success "${TAG} deleted!"
    exit 0
fi

# Ensure we're in the project root
if [[ ! -f "pyproject.toml" ]]; then
    error "Cannot find pyproject.toml. Please run this script from the project root."
fi

# Step 1: Update TOCs
echo ""
info "Step 1: Updating TOCs..."
if [[ -x "scripts/update-TOCs.sh" ]]; then
    ./scripts/update-TOCs.sh
    success "TOCs updated"
else
    warn "scripts/update-TOCs.sh not found or not executable, skipping..."
fi

# Step 2: Run linter
echo ""
info "Step 2: Running linter..."
if ! uvx ruff check src/pam_analyzer/; then
    error "Linter check failed. Please fix the issues before releasing."
fi
success "Linter check passed"

# Step 3: Check working directory
echo ""
info "Step 3: Checking working directory..."
if [[ -n $(git status --porcelain) ]]; then
    warn "Working directory is not clean:"
    git status --short
    if ! confirm "Continue anyway?"; then
        exit 1
    fi
else
    success "Working directory is clean"
fi

CURRENT_VERSION=$(uv version --short --frozen)
info "Current version: ${GREEN}${CURRENT_VERSION}${NC}"

PATCH_BUMP=$(uv version --bump patch --dry-run --short --frozen)
MINOR_BUMP=$(uv version --bump minor --dry-run --short --frozen)

# Prompt for new version
echo ""
info "Select new version:"
echo "  1) ${PATCH_BUMP} (patch)"
echo "  2) ${MINOR_BUMP} (minor)"
echo "  3) Enter custom version"
echo ""

while true; do
    read -rp "$(echo -e "${YELLOW}?${NC} Choose option [1/2/3] (default: 1): ")" VERSION_CHOICE
    case $VERSION_CHOICE in
        1 | "") NEW_VERSION="$PATCH_BUMP"; break;;
        2) NEW_VERSION="$MINOR_BUMP"; break;;
        3)
            while true; do
                read -rp "$(echo -e "${YELLOW}?${NC} Enter version (e.g., 1.0.0): ")" NEW_VERSION
                if [[ $NEW_VERSION =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
                    break
                else
                    warn "Invalid version format. Please use semver (e.g., 1.0.0)"
                fi
            done
            break;;
        *) warn "Please choose 1, 2, or 3";;
    esac
done
TAG="v${NEW_VERSION}"

# Catch a version that was already released before the bump commit is made.
if git rev-parse -q --verify "refs/tags/${TAG}" >/dev/null; then
    error "Tag ${TAG} already exists locally. Delete it with: ./scripts/release-gh.sh --delete-tag ${NEW_VERSION}"
fi
if gh release view "$TAG" >/dev/null 2>&1; then
    error "GitHub release ${TAG} already exists. Delete it with: ./scripts/release-gh.sh --delete-tag ${NEW_VERSION}"
fi

echo ""
info "Release plan:"
echo -e "  4. Update ${VERSION_FILE} and ${LOCK_FILE} (${CURRENT_VERSION} -> ${GREEN}${NEW_VERSION}${NC})"
echo -e "  5. Update ${CITATION_FILE} (version and date-released)"
echo -e "  6. Update citation BibTeX block in ${README_FILE} (version and year)"
echo -e "  7. Update CHANGELOG.md (unreleased -> [${NEW_VERSION}] - $(date +%Y-%m-%d))"
echo -e "  8. Commit: \"Bump version to ${NEW_VERSION}\""
echo -e "  9. Push to remote and wait for CI"
echo -e " 10. Tag: ${TAG}"
echo -e " 11. Publish GitHub release ${TAG}"
echo -e " 12. Watch the ${BUILD_WORKFLOW} run"
echo ""

if ! confirm "Proceed with release?"; then
    info "Release cancelled."
    exit 0
fi

# Step 4: Update version in pyproject.toml and uv.lock
echo ""
info "Step 4: Updating version in ${VERSION_FILE} and ${LOCK_FILE}..."
if ! uv version "$NEW_VERSION"; then
    error "uv version failed. Please resolve before releasing."
fi
success "Version updated to ${NEW_VERSION}"

# Step 5: Update CITATION.cff so its version and date-released track the
# release, instead of drifting from pyproject.toml as an unmaintained copy.
echo ""
info "Step 5: Updating ${CITATION_FILE}..."
TODAY=$(date +%Y-%m-%d)
sed -i.bak -e "s/^version: .*/version: ${NEW_VERSION}/" -e "s/^date-released: .*/date-released: ${TODAY}/" "$CITATION_FILE"
rm -f "${CITATION_FILE}.bak"
success "${CITATION_FILE} updated"

# Step 6: Update the citation BibTeX block in README.md so it doesn't drift
# from CITATION.cff the way it already had before this step existed.
echo ""
info "Step 6: Updating citation block in ${README_FILE}..."
YEAR="${TODAY:0:4}"
sed -i.bak \
    -e "s/^@software{Werner_PAM_Analyzer_[0-9]\{4\},/@software{Werner_PAM_Analyzer_${YEAR},/" \
    -e "s/^  version = {[^}]*},/  version = {${NEW_VERSION}},/" \
    -e "s/^  year    = {[0-9]\{4\}}/  year    = {${YEAR}}/" \
    "$README_FILE"
rm -f "${README_FILE}.bak"
success "${README_FILE} citation block updated"

# Step 7: Update CHANGELOG.md
echo ""
info "Step 7: Updating CHANGELOG.md..."
sed -i.bak "s/## \[*[Uu]nreleased\]*/## [${NEW_VERSION}] - ${TODAY}/" "$CHANGELOG_FILE"
rm -f "${CHANGELOG_FILE}.bak"
success "CHANGELOG.md updated"

# Show diff for review
echo ""
info "Review changes:"
git diff --color=always

echo ""
info "Files that will be staged:"
git status --short
echo ""

if ! confirm "Stage and commit these changes?"; then
    warn "Rolling back file changes..."
    git checkout -- "$VERSION_FILE" "$LOCK_FILE" "$CITATION_FILE" "$README_FILE" "$CHANGELOG_FILE" 2>/dev/null || true
    info "Changes rolled back."
    if ! confirm "Continue with remaining steps (push, tag) using existing commits?"; then
        info "Release cancelled."
        exit 1
    fi
fi

# Step 8: Commit changes
echo ""
info "Step 8: Staging and committing changes..."
git add "$VERSION_FILE" "$LOCK_FILE" "$CITATION_FILE" "$README_FILE" "$CHANGELOG_FILE"

echo ""
info "Staged files:"
git diff --cached --name-only | sed 's/^/  • /'
echo ""
info "Commit message: \"Bump version to ${NEW_VERSION}\""
echo ""

if ! confirm "Create this commit?"; then
    warn "Unstaging changes..."
    git reset HEAD -- "$VERSION_FILE" "$LOCK_FILE" "$CITATION_FILE" "$README_FILE" "$CHANGELOG_FILE"
    info "Commit cancelled. Files are still modified but not committed."
    if ! confirm "Continue with remaining steps (push, tag)?"; then
        info "Release cancelled."
        exit 1
    fi
fi

git commit -m "Bump version to ${NEW_VERSION}"
success "Changes committed"

# Step 9: Push to remote
echo ""
REMOTE_URL=$(git remote get-url origin)
CURRENT_BRANCH=$(git branch --show-current)
info "Step 9: Push to remote"
echo ""
info "This will push:"
echo "  • Branch: ${CURRENT_BRANCH}"
echo "  • Remote: ${REMOTE_URL}"
echo ""
info "Commits to be pushed:"
git log --oneline origin/${CURRENT_BRANCH}..HEAD | sed 's/^/  • /'
echo ""

if ! confirm "Push these commits to ${CURRENT_BRANCH}?"; then
    warn "Push cancelled. Commit exists locally but not pushed."
    info "You can push manually with: git push"
    if ! confirm "Continue with tagging step?"; then
        info "Release cancelled."
        exit 1
    fi
fi

# Skip the pre-push hook (test-fast). The CI wait below gates the release.
COMMIT_SHA=$(git rev-parse HEAD)
if ! push_with_retry "refs/heads/${CURRENT_BRANCH}" "$COMMIT_SHA" origin "$CURRENT_BRANCH"; then
    error "Could not push ${CURRENT_BRANCH}. The bump commit exists locally, push it with: git push --no-verify"
fi
success "Pushed to remote"

echo ""
info "Waiting for CI on $(git rev-parse --short HEAD): https://github.com/${REPO_PATH}/actions"
if ! wait_for_ci "$COMMIT_SHA"; then
    info "Release cancelled. Once CI passes, tag with: git tag -a \"${TAG}\" -m \"Release version ${NEW_VERSION}\" && git push --no-verify origin \"${TAG}\""
    exit 1
fi
success "CI passed!"

# Step 10: Create and push tag
echo ""
info "Step 10: Create and push tag"
echo ""
info "This will create:"
echo "  • Tag: ${TAG}"
echo "  • Message: \"Release version ${NEW_VERSION}\""
echo "  • At commit: $(git rev-parse --short HEAD) ($(git log -1 --format=%s))"
echo ""

if ! confirm "Create this tag?"; then
    warn "Tag creation cancelled."
    info "You can create the tag manually with: git tag -a \"${TAG}\" -m \"Release version ${NEW_VERSION}\""
    info "Release cancelled."
    exit 1
fi

git tag -a "$TAG" -m "Release version ${NEW_VERSION}"
success "Tag created locally"

echo ""
info "This will push tag ${TAG} to origin"
echo ""

if ! confirm "Push tag to remote?"; then
    warn "Tag push cancelled. Tag exists locally but not pushed."
    info "You can push manually with: git push --no-verify origin \"${TAG}\""
    info "Release partially complete (tag not pushed)."
    exit 1
fi

if ! push_with_retry "refs/tags/${TAG}" "$(git rev-parse "$TAG")" origin "$TAG"; then
    error "Could not push tag ${TAG}. It exists locally, push it with: git push --no-verify origin \"${TAG}\""
fi
success "Tag pushed"

# Step 11: Publish the GitHub release
echo ""
info "Step 11: Publish GitHub release ${TAG}"
NOTES_FILE=$(mktemp)
trap 'rm -f "$NOTES_FILE"' EXIT
changelog_section "$NEW_VERSION" >"$NOTES_FILE"
if [[ ! -s "$NOTES_FILE" ]]; then
    warn "No \"## [${NEW_VERSION}]\" section in ${CHANGELOG_FILE}, the release notes will be empty."
fi
echo ""
info "Release notes:"
sed 's/^/    /' "$NOTES_FILE"
echo ""

PRERELEASE_FLAG=""
if ! confirm "Mark ${TAG} as the latest release (n: publish it as a pre-release)?"; then
    PRERELEASE_FLAG="--prerelease"
fi
if ! confirm "Publish GitHub release ${TAG}${PRERELEASE_FLAG:+ as a pre-release}? This starts the ${BUILD_WORKFLOW} run."; then
    info "Release not published. Publish it with:"
    echo "  gh release create \"${TAG}\" --title \"${TAG}\" --verify-tag --notes-file <notes>"
    exit 1
fi

# --verify-tag stops gh from creating the tag on the remote when the push
# above has not arrived yet.
gh release create "$TAG" --title "$TAG" --notes-file "$NOTES_FILE" --verify-tag ${PRERELEASE_FLAG:+"$PRERELEASE_FLAG"}
success "GitHub release published: https://github.com/${REPO_PATH}/releases/tag/${TAG}"

# Step 12: Watch the build
echo ""
info "Step 12: Looking for the ${BUILD_WORKFLOW} run of ${TAG}..."
BUILD_RUN_ID=$(find_release_run "$TAG")
if [[ -z "$BUILD_RUN_ID" ]]; then
    warn "No ${BUILD_WORKFLOW} run for ${TAG} after 3 min. Check https://github.com/${REPO_PATH}/actions/workflows/${BUILD_WORKFLOW}"
    exit 1
fi
info "Build run: https://github.com/${REPO_PATH}/actions/runs/${BUILD_RUN_ID}"

if ! confirm "Watch the build until it finishes?"; then
    info "Watch it later with: gh run watch ${BUILD_RUN_ID} --exit-status"
    exit 0
fi

if gh run watch "$BUILD_RUN_ID" --exit-status --interval 60; then
    echo ""
    success "Release ${TAG} built and published!"
    gh release view "$TAG" --json assets --jq '.assets[] | "  • \(.name)"'
else
    echo ""
    warn "The ${BUILD_WORKFLOW} run failed: https://github.com/${REPO_PATH}/actions/runs/${BUILD_RUN_ID}"
    info "Rerun its failed jobs with: gh run rerun ${BUILD_RUN_ID} --failed"
    exit 1
fi
