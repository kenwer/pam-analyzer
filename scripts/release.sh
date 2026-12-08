#!/bin/bash
set -euo pipefail
# This script guides you through the release process with confirmations at
# each step. It automates the following tasks:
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
#      git push --no-verify
#
#  10. Tag the release and push the tag to trigger the release workflow
#      V="0.2.0"; git tag -a "v${V}" -m "Release version ${V}" && git push --no-verify origin "v${V}"
#
# Pushes are retried, and a push that reports an error but did reach the remote
# counts as done. The CI wait survives network errors and rate limits. When a
# run fails, it lets you rerun the failed jobs on GitHub and keeps waiting.
#
# Usage:
#   ./scripts/release.sh                         # Run the release process
#   ./scripts/release.sh --delete-tag            # Interactively select a tag to delete
#   ./scripts/release.sh --delete-tag <version>  # Delete a specific tag (e.g., 0.1.0)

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

wait_for_enter() {
    local prompt="${1:-Press Enter to continue...}"
    read -rp "$(echo -e "${BLUE}→${NC} ${prompt}")"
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

# Usage: github_api <url> <headers file>
# Prints the response body and returns curl's exit status, never aborting the
# script, so callers decide how to handle a failed request.
github_api() {
    local url="$1" headers_file="$2"
    curl --silent --show-error --location \
        --connect-timeout 10 --max-time 60 \
        --retry 3 --retry-delay 5 --retry-all-errors \
        -H "Accept: application/vnd.github+json" \
        -D "$headers_file" \
        "$url"
}

# Usage: http_status <headers file>
# The last status line wins because --location may record a redirect first.
http_status() {
    tr -d '\r' <"$1" | awk 'toupper($1) ~ /^HTTP\// {code = $2} END {print code}'
}

# Usage: wait_for_ci <repo path> <commit sha>
# Waits until every workflow run on the commit has finished. Returns 0 when all
# succeeded, 1 when the user gives up on a failure.
wait_for_ci() {
    local repo="$1" sha="$2"
    local url="https://api.github.com/repos/${repo}/actions/runs?head_sha=${sha}&per_page=100"
    # Unauthenticated requests are limited to 60 per hour.
    local interval=90
    local headers body code reset now delay total pending failed
    local waited_for_start=0
    headers=$(mktemp)

    while true; do
        if ! body=$(github_api "$url" "$headers"); then
            warn "GitHub API request failed, retrying in ${interval}s..."
            sleep "$interval"
            continue
        fi
        code=$(http_status "$headers")

        if [[ "$code" == "403" || "$code" == "429" ]]; then
            reset=$(awk -F': *' 'tolower($1) == "x-ratelimit-reset" {print $2}' "$headers" | tr -d '\r')
            now=$(date +%s)
            delay=$(( ${reset:-0} - now + 5 ))
            if (( delay < 60 )); then
                delay=60
            fi
            warn "GitHub API rate limit hit (HTTP ${code}), waiting $((delay / 60)) min."
            sleep "$delay"
            continue
        fi
        if [[ "$code" != "200" ]]; then
            warn "GitHub API returned HTTP ${code:-none}, retrying in ${interval}s..."
            sleep "$interval"
            continue
        fi

        total=$(jq '.workflow_runs | length' <<<"$body")
        if [[ "$total" == "0" ]]; then
            echo "  Waiting for workflows to start..."
            sleep 15
            waited_for_start=$((waited_for_start + 15))
            if (( waited_for_start == 600 )); then
                warn "No workflow run after 10 min. Check https://github.com/${repo}/actions"
            fi
            continue
        fi

        pending=$(jq '[.workflow_runs[] | select(.status != "completed")] | length' <<<"$body")
        if [[ "$pending" != "0" ]]; then
            jq -r '.workflow_runs[] | "  \(.name): \(.status)\(if .conclusion then " (\(.conclusion))" else "" end)"' <<<"$body"
            sleep "$interval"
            continue
        fi

        failed=$(jq -r '.workflow_runs[]
            | select(.conclusion != "success" and .conclusion != "skipped" and .conclusion != "neutral")
            | "  \(.name) (\(.conclusion), attempt \(.run_attempt)): \(.html_url)"' <<<"$body")
        if [[ -z "$failed" ]]; then
            rm -f "$headers"
            return 0
        fi

        warn "CI failed:"
        echo "$failed"
        echo ""
        info "Runner timeouts and capacity problems often pass on a rerun."
        if ! confirm "Rerun the failed jobs on GitHub (\"Re-run failed jobs\"), then keep waiting?"; then
            rm -f "$headers"
            return 1
        fi
        # Give a rerun time to move its run out of the completed state.
        sleep 30
    done
}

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
    warn "This will delete tag ${TAG} locally and from the remote."
    echo ""

    if ! confirm "Delete tag ${TAG}?"; then
        info "Cancelled."
        exit 0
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
    success "Tag ${TAG} deleted!"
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

echo ""
info "Release plan:"
echo -e "  4. Update ${VERSION_FILE} and ${LOCK_FILE} (${CURRENT_VERSION} -> ${GREEN}${NEW_VERSION}${NC})"
echo -e "  5. Update ${CITATION_FILE} (version and date-released)"
echo -e "  6. Update citation BibTeX block in ${README_FILE} (version and year)"
echo -e "  7. Update CHANGELOG.md (unreleased -> [${NEW_VERSION}] - $(date +%Y-%m-%d))"
echo -e "  8. Commit: \"Bump version to ${NEW_VERSION}\""
echo -e "  9. Push to remote and wait for CI"
echo -e " 10. Tag: v${NEW_VERSION}"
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
REPO_PATH=$(echo "$REMOTE_URL" | sed 's|.*github\.com[:/]||; s/\.git$//')
info "Waiting for CI on $(git rev-parse --short HEAD): https://github.com/${REPO_PATH}/actions"
if ! wait_for_ci "$REPO_PATH" "$COMMIT_SHA"; then
    info "Release cancelled. Once CI passes, tag with: git tag -a \"v${NEW_VERSION}\" -m \"Release version ${NEW_VERSION}\" && git push --no-verify origin \"v${NEW_VERSION}\""
    exit 1
fi
success "CI passed!"

# Step 10: Create and push tag
echo ""
info "Step 10: Create and push tag"
echo ""
info "This will create:"
echo "  • Tag: v${NEW_VERSION}"
echo "  • Message: \"Release version ${NEW_VERSION}\""
echo "  • At commit: $(git rev-parse --short HEAD) ($(git log -1 --format=%s))"
echo ""

if ! confirm "Create this tag?"; then
    warn "Tag creation cancelled."
    info "You can create the tag manually with: git tag -a \"v${NEW_VERSION}\" -m \"Release version ${NEW_VERSION}\""
    info "Release cancelled."
    exit 1
fi

git tag -a "v${NEW_VERSION}" -m "Release version ${NEW_VERSION}"
success "Tag created locally"

echo ""
info "This will push tag v${NEW_VERSION} to origin"
echo ""

if ! confirm "Push tag to remote?"; then
    warn "Tag push cancelled. Tag exists locally but not pushed."
    info "You can push manually with: git push -u origin \"v${NEW_VERSION}\""
    info "Release partially complete (tag not pushed)."
    exit 1
fi

if ! push_with_retry "refs/tags/v${NEW_VERSION}" "$(git rev-parse "v${NEW_VERSION}")" origin "v${NEW_VERSION}"; then
    error "Could not push tag v${NEW_VERSION}. It exists locally, push it with: git push --no-verify origin \"v${NEW_VERSION}\""
fi
success "Tag pushed"

echo ""
success "Tag v${NEW_VERSION} pushed!"
echo ""
info "Next steps:"
echo " - Watch the release workflow: https://github.com/$(git remote get-url origin | sed 's|.*github\.com[:/]||; s/\.git$//')/actions"
echo " - Once complete, check the tag: https://github.com/$(git remote get-url origin | sed 's|.*github\.com[:/]||; s/\.git$//')/releases/tag/v${NEW_VERSION}"
echo " - You may want to create a release from the tag: https://github.com/$(git remote get-url origin | sed 's|.*github\.com[:/]||; s/\.git$//')/releases/new?tag=v${NEW_VERSION}"
echo ""
