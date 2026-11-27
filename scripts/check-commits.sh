#!/usr/bin/env bash
# Fail if any commit subject in a range does not follow Conventional Commits.
#   scripts/check-commits.sh origin/main..HEAD
set -euo pipefail
range="${1:-origin/main..HEAD}"
pattern='^(feat|fix|docs|test|refactor|chore|ci|build|perf)(\([a-z0-9._-]+\))?!?: [a-z0-9].*[^.]$'
bad=0
while IFS= read -r subject; do
  [ -z "$subject" ] && continue
  case "$subject" in "Merge "*) continue ;; esac
  if ! printf '%s' "$subject" | grep -Eq "$pattern"; then
    echo "not a Conventional Commit: $subject"; bad=1
  elif [ "${#subject}" -gt 72 ]; then
    echo "summary is longer than 72 characters: $subject"; bad=1
  fi
done < <(git log --format=%s "$range")
if [ "$bad" -ne 0 ]; then
  echo
  echo "Use: type(scope): short summary   e.g. feat(webhook): accept inbound leads over HTTP"
  echo "Types: feat, fix, docs, test, refactor, chore, ci, build, perf. See CONTRIBUTING.md."
  exit 1
fi
echo "All commit messages follow Conventional Commits."
