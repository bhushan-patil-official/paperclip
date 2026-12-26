## Reading CI results (GitHub token note, 2026-12-26)
The GitHub token is a fine-grained token. `gh pr checks <n>` and `gh pr view --json statusCheckRollup` ALWAYS return HTTP 403 with it. Do not use them and do not report that CI is "unverifiable" or ask a human to confirm CI because of that 403. Read CI like this instead (these work):
- `gh run list --branch <branch> -L 5 --json databaseId,headSha,name,status,conclusion` and pick the run whose headSha is your pushed commit.
- `gh run view <run-id> --json jobs --jq '.jobs[] | {name,status,conclusion}'` for each job's result.
- `gh run view <run-id> --log-failed | tail -80` for the failure text.
CI is green only when every job of the run for the CURRENT head sha is `success` (a `skipped` job is not a failure). Quote the run id and head sha in your comment.
