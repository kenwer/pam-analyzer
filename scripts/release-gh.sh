#!/bin/bash
set -euo pipefail
# This script guides you through the release process, like release.sh, but
# uses the GitHub CLI (gh) to check CI, rerun failed jobs, publish the GitHub
# release and watch the build. It asks for confirmation up to the push in step
# 9 and runs the rest without questions. It automates the following tasks:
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
#  11. Publish the GitHub release as a pre-release, with the CHANGELOG section
#      as its notes. It stays one until its installers are attached.
#      gh release create "v${V}" --title "v${V}" --notes-file <section> --verify-tag --prerelease
#
#  12. Wait for the Build Distributable run that the published release
#      triggers, then mark the release as the latest one if that was chosen
#      gh run list --commit <sha> --event release && gh release edit "v${V}" --prerelease=false --latest
#
# Pushes are retried, and a push that reports an error but did reach the remote
# counts as done. A failed CI or build run has its failed jobs rerun, up to
# MAX_ATTEMPTS attempts in all.
#
# When a release fails after the push, fix the cause if there is one, commit,
# and run --retag. It deletes the pre-release and tag of the current version,
# if they exist, and runs steps 9 to 12 again from HEAD. It never deletes a
# release that is no longer a pre-release.
#
# Requires gh, logged in with "gh auth login".
#
# Usage:
#   ./scripts/release-gh.sh                         # Run the release process
#   ./scripts/release-gh.sh --retag                 # Publish the current version again from HEAD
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
MAX_ATTEMPTS=3
RETAG_CMD="./scripts/release-gh.sh --retag"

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

# Usage: job_summary <run id>
# Prints job counts per state, and the names of jobs still waiting for a runner.
# GitHub reports a whole run as queued while any one of its jobs is queued.
job_summary() {
    gh run view "$1" --json jobs --jq '
        if (.jobs | length) == 0 then error("no jobs yet") else . end
        | ([.jobs[] | if .status == "completed" then .conclusion else .status end]
            | group_by(.) | map("\(length) \(.[0])") | join(", "))
        + ([.jobs[] | select(.status == "queued") | .name]
            | if length > 0 then ", waiting for a runner: " + join(", ") else "" end)' \
        2>/dev/null
}

# Usage: wait_for_runs <commit sha> <event> [created since, epoch seconds]
# Waits until every workflow run of the event on the commit has finished, and
# reruns the failed jobs of a run until it has had MAX_ATTEMPTS attempts.
# Returns 0 when all succeeded, 1 when a run failed on its last attempt.
wait_for_runs() {
    local sha="$1" event="$2" since="${3:-0}"
    local interval=20
    local runs id name status conclusion attempt url pending exhausted rerun_ids
    local waited_for_start=0

    while true; do
        # A pending run has an empty conclusion. read collapses adjacent tabs,
        # so an empty field would shift the ones after it. The 60s margin
        # allows for a local clock that runs ahead of GitHub's.
        if ! runs=$(gh run list --commit "$sha" --event "$event" --limit 100 \
            --json databaseId,name,status,conclusion,attempt,url,createdAt \
            --jq ".[] | select((.createdAt | fromdate) >= ${since} - 60)
                | [.databaseId, .name, .status, (if .conclusion == \"\" then \"-\" else .conclusion end), .attempt, .url] | @tsv"); then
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
        exhausted=""
        rerun_ids=""
        while IFS=$'\t' read -r id name status conclusion attempt url; do
            if [[ "$status" != "completed" ]]; then
                pending=$((pending + 1))
            elif [[ "$conclusion" == "success" || "$conclusion" == "skipped" || "$conclusion" == "neutral" ]]; then
                continue
            elif (( attempt < MAX_ATTEMPTS )); then
                warn "${name} ${conclusion} on attempt ${attempt}/${MAX_ATTEMPTS}: ${url}"
                rerun_ids+="${id} "
            else
                exhausted+="  ${name} (${conclusion}, attempt ${attempt}/${MAX_ATTEMPTS}): ${url}"$'\n'
            fi
        done <<<"$runs"

        if (( pending > 0 )); then
            while IFS=$'\t' read -r id name status conclusion attempt url; do
                if [[ "$conclusion" == "-" ]]; then
                    echo "  ${name}: $(job_summary "$id" || echo "$status")"
                else
                    echo "  ${name}: ${status} (${conclusion})"
                fi
            done <<<"$runs"
            sleep "$interval"
            continue
        fi

        if [[ -n "$exhausted" ]]; then
            warn "Failed on the last attempt:"
            printf '%s' "$exhausted"
            return 1
        fi
        if [[ -z "$rerun_ids" ]]; then
            return 0
        fi

        # Runner timeouts and capacity problems often pass on a rerun.
        for id in $rerun_ids; do
            if gh run rerun "$id" --failed; then
                success "Rerun requested: ${id}"
            else
                warn "Rerun request failed for ${id}, retrying in ${interval}s..."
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

# Usage: ask_make_latest
# Sets MAKE_LATEST, the last decision the release needs before it runs on its own.
ask_make_latest() {
    MAKE_LATEST=true
    if ! confirm "Make ${TAG} the latest release once its build passes (n: keep it a pre-release)?"; then
        MAKE_LATEST=false
    fi
}

# Usage: delete_release_and_tag <tag>
# Deletes the GitHub release and the tag, locally and on the remote, skipping
# whichever of them does not exist.
delete_release_and_tag() {
    local tag="$1"
    # Delete the release first. Without its tag, a published release turns into
    # a draft that stays on GitHub.
    if gh release view "$tag" >/dev/null 2>&1; then
        gh release delete "$tag" --yes || error "Could not delete GitHub release ${tag}. The tag is unchanged."
        success "GitHub release ${tag} deleted"
    fi
    if git rev-parse -q --verify "refs/tags/${tag}" >/dev/null; then
        git tag -d "$tag" >/dev/null
        success "Local tag ${tag} deleted"
    fi
    if [[ -n $(git ls-remote origin "refs/tags/${tag}") ]]; then
        git push --no-verify origin ":refs/tags/${tag}" || error "Could not delete remote tag ${tag}."
        success "Remote tag ${tag} deleted"
    fi
}

# Usage: publish_from_head
# Steps 9 to 12 without questions. Expects TAG, NEW_VERSION and MAKE_LATEST.
publish_from_head() {
    local sha branch notes release_start
    sha=$(git rev-parse HEAD)
    branch=$(git branch --show-current)

    echo ""
    info "Step 9: Pushing ${branch} and waiting for CI on ${sha:0:7}"
    # Skip the pre-push hook (test-fast). The CI wait below gates the release.
    if ! push_with_retry "refs/heads/${branch}" "$sha" origin "$branch"; then
        error "Could not push ${branch}. Once the network is back, run: ${RETAG_CMD}"
    fi
    success "Pushed to remote"
    info "CI: https://github.com/${REPO_PATH}/actions"
    if ! wait_for_runs "$sha" push; then
        error "CI failed. Fix the cause if there is one, commit, and run: ${RETAG_CMD}"
    fi
    success "CI passed!"

    echo ""
    info "Step 10: Tagging ${sha:0:7} as ${TAG}"
    git tag -a "$TAG" -m "Release version ${NEW_VERSION}" "$sha"
    if ! push_with_retry "refs/tags/${TAG}" "$(git rev-parse "$TAG")" origin "$TAG"; then
        error "Could not push tag ${TAG}. Once the network is back, run: ${RETAG_CMD}"
    fi
    success "Tag pushed"

    echo ""
    info "Step 11: Publishing GitHub release ${TAG} as a pre-release"
    notes=$(mktemp)
    changelog_section "$NEW_VERSION" >"$notes"
    if [[ ! -s "$notes" ]]; then
        warn "No \"## [${NEW_VERSION}]\" section in ${CHANGELOG_FILE}, the release notes will be empty."
    fi
    sed 's/^/    /' "$notes"
    # A pre-release until the build has attached the installers, so users never
    # see a latest release without them. --verify-tag stops gh from creating
    # the tag on the remote when the push above has not arrived yet.
    release_start=$(date +%s)
    if ! gh release create "$TAG" --title "$TAG" --notes-file "$notes" --verify-tag --prerelease >/dev/null; then
        rm -f "$notes"
        error "Could not publish GitHub release ${TAG}. Run: ${RETAG_CMD}"
    fi
    rm -f "$notes"
    success "Published as a pre-release: https://github.com/${REPO_PATH}/releases/tag/${TAG}"

    echo ""
    info "Step 12: Waiting for the ${BUILD_WORKFLOW} run of ${TAG}"
    if ! wait_for_runs "$sha" release "$release_start"; then
        error "The build failed. ${TAG} stays a pre-release. Fix the cause if there is one, commit, and run: ${RETAG_CMD}"
    fi

    echo ""
    if [[ "$MAKE_LATEST" == true ]]; then
        if gh release edit "$TAG" --prerelease=false --latest >/dev/null; then
            success "Release ${TAG} built and published as the latest release!"
        else
            warn "Could not mark ${TAG} as the latest release. Run: gh release edit \"${TAG}\" --prerelease=false --latest"
        fi
    else
        success "Release ${TAG} built and published as a pre-release!"
    fi
    gh release view "$TAG" --json assets --jq '.assets[] | "  • \(.name)"'
}

# Bash reads a script while it runs it. Grouping the top level makes bash parse
# all of it first, so editing this file cannot disturb a release in progress.
{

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

    echo ""
    if gh release view "$TAG" >/dev/null 2>&1; then
        warn "This will delete the GitHub release ${TAG}, its assets, and tag ${TAG} locally and from the remote."
    else
        warn "This will delete tag ${TAG} locally and from the remote."
    fi
    echo ""

    if ! confirm "Delete ${TAG}?"; then
        info "Cancelled."
        exit 0
    fi
    delete_release_and_tag "$TAG"
    echo ""
    success "${TAG} deleted!"
    exit 0
fi

# Ensure we're in the project root
if [[ ! -f "pyproject.toml" ]]; then
    error "Cannot find pyproject.toml. Please run this script from the project root."
fi

if [[ "${1:-}" == "--retag" ]]; then
    NEW_VERSION=$(uv version --short --frozen)
    TAG="v${NEW_VERSION}"
    if [[ $(gh release view "$TAG" --json isPrerelease --jq .isPrerelease 2>/dev/null) == "false" ]]; then
        error "${TAG} is already published as a full release. Release a new version instead."
    fi
    if [[ -n $(git status --porcelain) ]]; then
        warn "The working directory is not clean. Only committed changes are released."
    fi
    echo ""
    info "This will delete the pre-release and tag ${TAG}, where they exist, then push"
    info "$(git log -1 --format='%h %s'), wait for CI, and publish ${TAG} from it."
    echo ""
    ask_make_latest
    if ! confirm "Publish ${TAG} again from HEAD? Everything after this runs without questions."; then
        info "Cancelled."
        exit 0
    fi
    delete_release_and_tag "$TAG"
    publish_from_head
    exit 0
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
echo -e " 11. Publish GitHub release ${TAG} as a pre-release"
echo -e " 12. Wait for the ${BUILD_WORKFLOW} run, then make ${TAG} the latest release if chosen"
echo ""
echo "Steps 9 to 12 run without questions, after the push is confirmed."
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

# Step 9: Push to remote. The last questions, everything after runs on its own.
echo ""
CURRENT_BRANCH=$(git branch --show-current)
info "Step 9: Push to remote"
echo ""
info "This will push:"
echo "  • Branch: ${CURRENT_BRANCH}"
echo "  • Remote: $(git remote get-url origin)"
echo ""
info "Commits to be pushed:"
git log --oneline "origin/${CURRENT_BRANCH}..HEAD" | sed 's/^/  • /'
echo ""
info "Release notes:"
changelog_section "$NEW_VERSION" | sed 's/^/    /'
echo ""

ask_make_latest
if ! confirm "Push, tag and publish ${TAG}? Everything after this runs without questions."; then
    warn "Push cancelled. The bump commit exists locally but is not pushed."
    info "Publish it later with: ${RETAG_CMD}"
    exit 1
fi

publish_from_head
exit 0
}
