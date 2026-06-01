# Merge Queue

A reusable, cross-repository merge queue implementation for GitHub Actions.

This project provides a self-hosted merge queue that batches PRs, runs CI on the combined result, and merges them sequentially — all managed via GitHub Actions reusable workflows.

## Features

- **Batch CI**: Groups multiple PRs into a single CI run, saving resources
- **Optimistic locking**: State stored as `queue.json` on an orphan branch, with retry-on-conflict
- **Auto/manual merge modes**: PRs can auto-merge after CI, or require author approval (`/approve-merge`)
- **Conflict detection**: Rebase-based conflict checking at enqueue time and batch construction
- **Auto-start**: Configurable queue size and wait time thresholds
- **Cross-repo reuse**: All logic lives in reusable workflows; consuming repos only need thin trigger files

## Quick Start

### 1. Prerequisites

- This repository (`czpmango/merge-queue`) must be **public** for cross-org reusable workflow calls
- Each consuming repo needs a `GH_PAT` secret with permissions: `repo`, `workflow`
- Create an orphan branch `merge-queue-state` in each consuming repo:
  ```bash
  git checkout --orphan merge-queue-state
  git rm -rf .
  echo '{"queue": [], "current_batch": null}' > queue.json
  git add queue.json
  git commit -m "Initialize merge queue state"
  git push origin merge-queue-state
  ```

### 2. Copy trigger workflows

Copy all files from [`templates/`](./templates/) into your repo's `.github/workflows/` directory:

```bash
# From your consuming repo root
curl -sL https://github.com/czpmango/merge-queue/archive/main.tar.gz | \
  tar xz --strip-components=2 merge-queue-main/templates/ -C .github/workflows/
```

### 3. Customize `mq-ci.yml`

The only file requiring significant customization is `.github/workflows/mq-ci.yml`. Replace the placeholder CI job with your actual build/test pipeline.

### 4. Configure repo variables (optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `MQ_MAX_BATCH` | `5` | Maximum PRs per batch |
| `MQ_BATCH_SIZE_THRESHOLD` | `3` | Auto-start when queue reaches this size |
| `MQ_WAIT_MINUTES` | `5` | Auto-start when oldest PR has waited this long |

Set these in: Repo → Settings → Secrets and variables → Actions → Variables.

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                    Consumer Repository                            │
│                                                                  │
│  .github/workflows/                                              │
│    mq-enqueue.yml ─────┐                                        │
│    mq-start.yml ───────┤                                        │
│    mq-auto-start.yml ──┤   Thin triggers (~10-15 lines each)    │
│    mq-process.yml ─────┤   call reusable workflows via `uses:`  │
│    mq-finalize.yml ────┤                                        │
│    mq-vote.yml ────────┤                                        │
│    mq-dequeue.yml ─────┤                                        │
│    mq-unlabel-on-push.yml─┤                                     │
│    mq-show.yml ────────┘                                        │
│    mq-ci.yml ────────────── REPO-SPECIFIC CI pipeline           │
│                                                                  │
└─────────────────────────────┬───────────────────────────────────┘
                              │ uses: czpmango/merge-queue/...@main
                              ▼
┌─────────────────────────────────────────────────────────────────┐
│                czpmango/merge-queue (this repo)                   │
│                                                                  │
│  scripts/mq.py              Core state machine                   │
│  .github/workflows/                                              │
│    _mq-enqueue.yml          Reusable workflows (workflow_call)   │
│    _mq-start.yml                                                 │
│    _mq-auto-start.yml                                            │
│    _mq-process.yml                                               │
│    _mq-finalize.yml                                              │
│    _mq-vote.yml                                                  │
│    _mq-dequeue.yml                                               │
│    _mq-unlabel-on-push.yml                                       │
│    _mq-show.yml                                                  │
│                                                                  │
└─────────────────────────────────────────────────────────────────┘
```

## Event Flow

```mermaid
graph LR
    A[PR labeled] --> B[mq-enqueue]
    B --> C{Thresholds met?}
    C -->|Yes| D[mq-process]
    C -->|No| E[Wait for /mq-ci or auto-start]
    E --> D
    D --> F[Push mq/branch-*]
    F --> G[mq-ci]
    G -->|Success| H[mq-finalize]
    G -->|Failure| I[fail-batch: remove head PR, re-queue rest]
    H -->|auto-merge| J[Merge PRs]
    H -->|manual| K[Request /approve-merge votes]
    K --> L[mq-vote]
    L -->|All approved| J
```

## Slash Commands

| Command | Where | Who | Effect |
|---------|-------|-----|--------|
| `/mq-ci` | Any PR comment | Author of a queued PR | Start CI batch immediately |
| `/approve-merge` | Own PR comment | PR author | Cast merge vote |
| `/mq-show` | Any PR comment | Anyone | Show queue status |

## Labels

| Label | Effect |
|-------|--------|
| `merge-queue` | Enqueue PR in manual mode (requires `/approve-merge` after CI) |
| `merge-queue-auto-merge` | Enqueue PR in auto-merge mode (merges automatically after CI) |

## Inputs Reference

All reusable workflows accept these common inputs:

| Input | Type | Default | Description |
|-------|------|---------|-------------|
| `target_branch` | string | `master` | Branch that PRs target and merge into |
| `mq_version` | string | `main` | Git ref of this repo to checkout for `mq.py` |

Additional inputs per workflow:

| Workflow | Input | Type | Default | Description |
|----------|-------|------|---------|-------------|
| `_mq-enqueue` | `required_approvals` | number | `2` | Min approved reviews to enqueue |
| `_mq-finalize` | `merge_method` | string | `squash` | GitHub merge method: squash/merge/rebase |

## License

MIT