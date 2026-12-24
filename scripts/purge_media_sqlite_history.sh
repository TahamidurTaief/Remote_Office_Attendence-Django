#!/usr/bin/env bash
set -euo pipefail

# Purge attendance photos (media/) and SQLite files (*.sqlite3) from all git history
# while keeping all code, commit messages, and untracked media/ files on disk.

DRY_RUN=false
BACKUP_DIR=""

usage() {
  cat <<'EOF'
Usage: purge_media_sqlite_history.sh [OPTIONS]

Safely remove media/ and *.sqlite3 from the entire git history (all branches & tags)
using git filter-repo, after creating a full mirror backup outside the repository.

Options:
  -n, --dry-run            Print the commands and checks without modifying anything
  -b, --backup-dir <path>  Override mirror backup directory (must be outside repo)
  -h, --help               Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -n|--dry-run)
      DRY_RUN=true
      shift
      ;;
    -b|--backup-dir)
      if [[ $# -lt 2 ]]; then
        echo "Error: --backup-dir requires a path argument" >&2
        exit 1
      fi
      BACKUP_DIR="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

REPO_ROOT="$(git rev-parse --show-toplevel)"
# Windows writes one folder as C:\repo, C:/repo and /c/repo: compare them in one form, or the check below never matches.
if command -v cygpath >/dev/null 2>&1; then
  REPO_ROOT="$(cygpath -m "$REPO_ROOT")"
  if [[ -n "$BACKUP_DIR" ]]; then BACKUP_DIR="$(cygpath -m "$BACKUP_DIR")"; fi
fi
REPO_NAME="$(basename "$REPO_ROOT")"
PARENT_DIR="$(dirname "$REPO_ROOT")"
TIMESTAMP="$(date +%Y%m%d_%H%M%S)"

if [[ -z "$BACKUP_DIR" ]]; then
  BACKUP_DIR="${PARENT_DIR}/${REPO_NAME}-mirror-backup-${TIMESTAMP}.git"
fi

# Ensure backup dir is outside the repository
case "$BACKUP_DIR" in
  "$REPO_ROOT"/*|"$REPO_ROOT")
    echo "Error: backup directory must be outside the repository ($REPO_ROOT)" >&2
    exit 1
    ;;
esac

ORIGIN_URL="$(git -C "$REPO_ROOT" remote get-url origin 2>/dev/null || true)"

run_cmd() {
  echo "+ $*"
  if [[ "$DRY_RUN" == false ]]; then
    "$@"
  fi
}

echo "=== Git History Purge: media/ and *.sqlite3 ==="
echo "Repo root  : $REPO_ROOT"
echo "Backup dir : $BACKUP_DIR"
echo "Dry-run    : $DRY_RUN"
echo ""

if [[ "$DRY_RUN" == false ]]; then
  if ! git filter-repo --version >/dev/null 2>&1; then
    echo "Error: git-filter-repo is not installed. Install it first (e.g. pip install git-filter-repo)." >&2
    exit 1
  fi
  if [[ -n "$(git -C "$REPO_ROOT" status --porcelain)" ]]; then
    echo "Error: working tree is not clean. Commit or stash changes before rewriting history." >&2
    exit 1
  fi
fi

echo "--- [Before] Repo size & matching history (all branches and tags) ---"
echo "+ git -C \"$REPO_ROOT\" count-objects -vH"
if [[ "$DRY_RUN" == false ]]; then
  git -C "$REPO_ROOT" count-objects -vH
fi
echo "+ git -C \"$REPO_ROOT\" log --all --oneline -- media/"
if [[ "$DRY_RUN" == false ]]; then
  git -C "$REPO_ROOT" log --all --oneline -- media/ | head -n 20 || true
fi
echo "+ git -C \"$REPO_ROOT\" log --all --oneline -- '*.sqlite3'"
if [[ "$DRY_RUN" == false ]]; then
  git -C "$REPO_ROOT" log --all --oneline -- '*.sqlite3' | head -n 20 || true
fi
echo ""

echo "--- [Step 1] Create full mirror backup outside the repo ---"
run_cmd git clone --mirror "$REPO_ROOT" "$BACKUP_DIR"
echo ""

echo "--- [Step 2] Rewrite all branches & tags with git filter-repo ---"
echo "# Note: untracked/gitignored media/ files on disk stay untouched for the running server."
run_cmd git -C "$REPO_ROOT" filter-repo --force --path media/ --path-glob '*.sqlite3' --invert-paths
if [[ -n "$ORIGIN_URL" ]]; then
  run_cmd git -C "$REPO_ROOT" remote add origin "$ORIGIN_URL"
fi
echo ""

echo "--- [Step 3] Expire reflogs, prune objects, and verify ---"
run_cmd git -C "$REPO_ROOT" reflog expire --expire=now --all
run_cmd git -C "$REPO_ROOT" gc --prune=now --aggressive
run_cmd git -C "$REPO_ROOT" count-objects -vH
run_cmd git -C "$REPO_ROOT" log --all --oneline -- media/
run_cmd git -C "$REPO_ROOT" log --all --oneline -- '*.sqlite3'
echo ""

echo "--- [Step 4] Stopped (NOT pushed) ---"
echo "History rewrite is local only. Inspect the output above."
echo "After you confirm (yes), push with:"
echo "  git push --force-with-lease origin main"
echo ""
echo "IMPORTANT: All other clones must re-clone the repository from scratch."
echo "Do NOT pull/merge old clones into the rewritten history."
