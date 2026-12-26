# Octriv ops scripts

Host-side, zero-LLM automation that runs next to Paperclip on the Octriv server. Install under `/opt/octriv-ops/`
(`sweeper-act.mjs` goes in `/opt/octriv-ops/container/`, which is mounted read-only into the server container as `/opt/octriv/`).

| File | What it does | Schedule (`cron.d/`) |
| --- | --- | --- |
| `sweeper.py` | Wakes stalled tickets, closes tickets whose PR merged (also tickets parked with a person), merge-order conflict routing, CI billing guard, red-CI fix tickets (max 3 per PR), host-side CI report on each pushed commit, auto-resume of Paperclip "repair exhausted" blocks | every 10 min |
| `health-review.py` | Permanent health review: sweeper alive, containers, board API auth, disk, failed runs, blocked tickets, tickets waiting on a person. Posts to Slack | every 30 min |
| `token-watch.py` | Warns daily from 15 days before the Paperclip board API key expires | daily 07:15 UTC |
| `notify.py` | Slack incoming-webhook sender, de-duplicated (same message at most once per 6 h) | library |
| `sweeper-act.mjs` | Board-API operations used by the sweeper (comment, assign, create_issue, cancel_run, get, ...) | called by the sweeper |
| `refresh-board-token.mjs` | Gets a fresh board API key through the CLI approval flow; writes `/tmp/auth.new.json`, the operator installs it | manual |
| `agent-instructions/reading-ci-results.md` | Section appended to the engineer agents' `WORKFLOW.md`: fine-grained tokens get 403 on `gh pr checks`, use `gh run list/view` | n/a |

## Secrets are NOT in this repo
Create these on the server yourself (mode 600): `/opt/octriv-ops/container/auth.json` (board key), `/opt/octriv-ops/jira.env`
(`JIRA_SITE`, `JIRA_EMAIL`, `JIRA_TOKEN`), `/opt/octriv-ops/slack.env` (`SLACK_WEBHOOK_URL=...`), and the git credential helper for GitHub.

## Notes
- IDs, host names and repo names in `sweeper.py` are specific to the Octriv deployment.
- In the repo copy the sweeper's git author e-mail is the GitHub noreply address.
- Board keys last 30 days in stock Paperclip; ours is extended in the database. `token-watch.py` warns before expiry.
- `ci_report` exists because agents' fine-grained GitHub token cannot read check runs; the host token can.
