#!/usr/bin/env bash
# Copies a merged pull request to every release branch its labels name (`backport release/2.1`), as a pull request.
#
#   copy_to_release.sh <pull request number>
#
# Run in a clone of main, with GH_TOKEN and GH_REPO set (.github/workflows/release-copy.yml). What cannot be copied as it
# is gets a comment with the commands to do it by hand, and the script fails, so the miss shows.
set -euo pipefail

pr="$1"
info="$(gh pr view "$pr" --json state,title,mergeCommit,labels)"
if [ "$(jq -r .state <<<"$info")" != MERGED ]; then
  echo "#$pr is not merged; nothing to copy."
  exit 0
fi
title="$(jq -r .title <<<"$info")"
sha="$(jq -r .mergeCommit.oid <<<"$info")"

failed=0
while read -r target; do
  if ! [[ "$target" =~ ^release/[0-9]+\.[0-9]+$ ]]; then
    echo "::error::#$pr has a backport label that names no release branch: it must read 'backport release/<major>.<minor>'."
    failed=1
    continue
  fi
  # A rebase merge puts every commit on main, and $sha is only the last: the one before it is this pull request's too.
  parent="$(git rev-parse "$sha^")"
  several="$(gh api "repos/$GH_REPO/commits/$parent/pulls" --jq "any(.[]; .number == $pr)")"
  if [ "$several" = true ]; then
    echo "::error::#$pr put more than one commit on main: copy it to $target by hand, all its commits."
    failed=1
    continue
  fi
  branch="backport-$pr-to-${target//\//-}"
  # A fork can name its branch the same, so only a pull request from this repository counts.
  copy="$(gh pr list --head "$branch" --base "$target" --state all --json number,state,isCrossRepository \
    --jq '[.[] | select(.isCrossRepository | not) | "#\(.number) (\(.state))"] | join(", ")')"
  if [ -n "$copy" ]; then
    echo "::notice::#$pr was already copied to $target: $copy."
    continue
  fi
  if ! git fetch -q origin "$target"; then
    echo "::error::#$pr asks for $target, which does not exist."
    failed=1
    continue
  fi
  if [ -n "$(git ls-remote --heads origin "refs/heads/$branch")" ]; then
    # Left by a run that stopped here, or pushed by a person: never replaced.
    gh pr create --base "$target" --head "$branch" --title "$title ($target)" --body "Copies #$pr to \`$target\`, from a branch that was already there: compare it with #$pr.

Opened with the job token, so its checks have not started: close and reopen this pull request to run them." || failed=1
    continue
  fi
  git switch -q --detach FETCH_HEAD
  if git cherry-pick -x "$sha"; then
    # A change to a workflow file is refused here: the job's token may not push one.
    if git push -q origin "HEAD:refs/heads/$branch"; then
      gh pr create --base "$target" --head "$branch" --title "$title ($target)" --body "Copies #$pr to \`$target\` unchanged (\`git cherry-pick -x\`). What it fixes and how it was tested is described there.

Opened with the job token, so its checks have not started: close and reopen this pull request to run them."
      continue
    fi
  elif [ -z "$(git ls-files --unmerged)" ] && git diff --quiet HEAD; then
    git cherry-pick --skip
    echo "$target already has what #$pr changed."
    continue
  else
    git cherry-pick --abort
  fi
  failed=1
  gh pr comment "$pr" --body "This could not be copied to \`$target\` automatically. By hand:

\`\`\`bash
git fetch origin $target && git switch -c $branch origin/$target
git cherry-pick -x -s $sha    # resolve what conflicts, then: git cherry-pick --continue
git push -u origin $branch
\`\`\`

and open a pull request to \`$target\`."
done < <(jq -r '.labels[].name | select(startswith("backport release/")) | sub("^backport "; "")' <<<"$info")
exit "$failed"
