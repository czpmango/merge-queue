# Setup Guide

This guide walks you through integrating the merge queue into a new repository.

## Prerequisites

1. **This repo must be public** — GitHub only allows cross-org reusable workflow calls from public repos (unless you have GitHub Enterprise with internal visibility).

2. **Personal Access Token (PAT)** — Create a fine-grained or classic PAT with:
   - `repo` (full access to repository)
   - `workflow` (update GitHub Actions workflows)

   Store it as a repository secret named `GH_PAT` in each consuming repo.

3. **Labels** — Create two labels in the consuming repo:
   - `merge-queue` — enqueue in manual mode
   - `merge-queue-auto-merge` — enqueue in auto-merge mode

## Step 1: Initialize the state branch

The merge queue stores its state (queue, current batch) in a JSON file on an orphan branch. Run this once per consuming repo:

```bash
cd /path/to/your-repo

# Create orphan branch
git checkout --orphan merge-queue-state
git rm -rf .

# Initialize state file
echo '{"queue": [], "current_batch": null}' > queue.json
git add queue.json
git commit -m "Initialize merge queue state"
git push origin merge-queue-state

# Return to your working branch
git checkout main  # or master
```

## Step 2: Copy trigger workflows

Copy all files from this repo's `templates/` directory to your repo's `.github/workflows/`:

```bash
# Option A: curl from GitHub
mkdir -p .github/workflows
curl -sL https://github.com/czpmango/merge-queue/archive/main.tar.gz | \
  tar xz --strip-components=2 merge-queue-main/templates/ -C .github/workflows/

# Option B: manual copy
# Copy each file from templates/ to .github/workflows/
```

## Step 3: Update target branch

If your default branch is not `master`, update each copied workflow:

1. In trigger workflows with `branches:` filter, change `master` to your branch name
2. In `with:` section, change `target_branch: master` to your branch name
3. In `mq-ci.yml`, change the push branch pattern from `mq/master-*` to `mq/<your-branch>-*`

## Step 4: Customize mq-ci.yml

This is the **only file** that needs significant customization. Replace the placeholder `ci` job with your actual build/test pipeline.

The CI workflow receives:
- The full merged code on the `mq/<branch>-*` temporary branch
- A `base_sha` output from the `resolve-base` job (useful for diff-based analysis)

Example for a Node.js project:
```yaml
  ci:
    name: CI
    needs: resolve-base
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
        with:
          node-version: 20
      - run: npm ci
      - run: npm test
```

Example for a C++ project using a reusable CI workflow:
```yaml
  ci:
    needs: resolve-base
    uses: ./.github/workflows/ci-common.yml
    with:
      base_sha: ${{ needs.resolve-base.outputs.base_sha }}
    secrets: inherit
```

## Step 5: Configure variables (optional)

Set these in your repo: Settings → Secrets and variables → Actions → Variables:

| Variable | Default | Description |
|----------|---------|-------------|
| `MQ_MAX_BATCH` | `5` | Maximum PRs per CI batch |
| `MQ_BATCH_SIZE_THRESHOLD` | `3` | Auto-start CI when queue size reaches this |
| `MQ_WAIT_MINUTES` | `5` | Auto-start CI when oldest PR waited this long (minutes) |

## Step 6: Verify

1. Create a test PR targeting your default branch
2. Get it approved (2 reviews by default)
3. Add the `merge-queue` label
4. Observe: enqueue comment appears, status check set to pending
5. Comment `/mq-ci` to start CI immediately (or wait for auto-start)
6. After CI passes: if manual mode, comment `/approve-merge`; if auto-merge, it merges automatically

## Troubleshooting

### "Resource not accessible by integration"
Your `GH_PAT` doesn't have sufficient permissions. Ensure it has `repo` and `workflow` scopes.

### Workflows not triggering
- Ensure the `merge-queue-state` branch exists
- Ensure workflows are committed to the default branch
- For `mq-finalize`: the `workflows:` field must exactly match the `name:` in your `mq-ci.yml`

### State branch conflicts
The merge queue uses optimistic locking with retries. If you see "Failed to push state after max retries", check for stuck workflows holding the concurrency lock.

### Stuck batch
If a batch is stuck (CI finished but finalize didn't run):
```bash
# Check state
gh api repos/OWNER/REPO/contents/queue.json?ref=merge-queue-state \
  --header "Accept: application/vnd.github.raw" | jq .

# Manual cleanup: dispatch finalize
gh workflow run mq-finalize.yml --ref main
```

## Updating

To update to a newer version of the merge queue:
1. In each trigger workflow, change `@main` to a specific tag (e.g., `@v1.2.0`) for stability
2. To update: change the tag reference in all trigger workflows
3. The `mq_version` input can also be set to pin a specific version
