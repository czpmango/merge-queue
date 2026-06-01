#!/usr/bin/env python3
# Copyright (c) 2026 vesoft inc. All rights reserved.
#
# Merge Queue state management tool.
# State is stored as queue.json on the `merge-queue-state` orphan branch.
#
# Usage:
#   mq.py enqueue --pr N --sha S --title T --author A [--auto-merge]
#   mq.py dequeue --pr N
#   mq.py start-batch [--max N] [--branch BRANCH]
#   mq.py update-batch-branch --branch BRANCH
#   mq.py restore-batch
#   mq.py clear-batch
#   mq.py succeed-batch
#   mq.py fail-batch
#   mq.py add-vote --pr N --voter USER
#   mq.py check-votes
#   mq.py get-state
#   mq.py has-batch
#
# Environment variables:
#   MQ_REPO_DIR   – path to a git clone that has the merge-queue-state branch
#                   (defaults to CWD)
#   MQ_GIT_USER   – git commit author name  (default: "Merge Queue Bot")
#   MQ_GIT_EMAIL  – git commit author email (default: "mq-bot@users.noreply.github.com")

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

STATE_BRANCH = "merge-queue-state"
STATE_FILE = "queue.json"
MAX_RETRIES = 5

EMPTY_STATE: dict = {"queue": [], "current_batch": None}


# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------

def _run(cmd: list[str], cwd: str, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    result = subprocess.run(
        cmd,
        cwd=cwd,
        check=False,  # handled manually below so output is always flushed before raising
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if capture else subprocess.STDOUT,
        text=True,
    )
    if not capture:
        # Route all git output to Python's stderr so it appears in the Actions
        # log but never contaminates Python's stdout (which carries JSON output).
        sys.stderr.write(result.stdout or "")
        sys.stderr.flush()
    if check and result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode, cmd,
            result.stdout, result.stderr if capture else None,
        )
    return result


def _git(args: list[str], cwd: str, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    return _run(["git"] + args, cwd=cwd, check=check, capture=capture)


def _configure_git(cwd: str) -> None:
    user = os.environ.get("MQ_GIT_USER", "Merge Queue Bot")
    email = os.environ.get("MQ_GIT_EMAIL", "mq-bot@users.noreply.github.com")
    _git(["config", "user.name", user], cwd=cwd)
    _git(["config", "user.email", email], cwd=cwd)


# ---------------------------------------------------------------------------
# State read / write with optimistic locking + retry
# ---------------------------------------------------------------------------

def _state_dir(cwd: str) -> str:
    """Return a dedicated worktree path for the state branch."""
    return os.path.join(cwd, ".mq-state-worktree")


def _ensure_worktree(cwd: str) -> str:
    """
    Ensure a git worktree for merge-queue-state exists and is up to date.
    Returns the worktree path.
    """
    wt = _state_dir(cwd)
    # fetch the state branch
    _git(["fetch", "origin", STATE_BRANCH], cwd=cwd)

    if not os.path.isdir(wt):
        _git(["worktree", "add", "--no-checkout", wt, f"origin/{STATE_BRANCH}"], cwd=cwd)
    # hard-reset to remote
    _git(["checkout", STATE_BRANCH], cwd=wt, check=False)
    _git(["reset", "--hard", f"origin/{STATE_BRANCH}"], cwd=wt)
    _configure_git(wt)
    return wt


def _read_state(wt: str) -> dict:
    path = Path(wt) / STATE_FILE
    if not path.exists():
        return EMPTY_STATE.copy()
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError:
        return EMPTY_STATE.copy()


def _write_state(wt: str, state: dict, message: str) -> None:
    path = Path(wt) / STATE_FILE
    path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n")
    _git(["add", STATE_FILE], cwd=wt)
    _git(["commit", "--allow-empty", "-m", message], cwd=wt)


def _push_state(wt: str) -> bool:
    """Push state branch. Returns True on success, False on rejection."""
    result = _git(["push", "origin", f"HEAD:{STATE_BRANCH}"], cwd=wt, check=False)
    return result.returncode == 0


def _with_retry(fn, cwd: str, max_retries: int = MAX_RETRIES):
    """
    Execute fn(wt, state) -> (new_state, message) with optimistic locking.
    If message is None the operation is a no-op; skip write and push.
    Retries on push conflict by re-fetching and re-applying.
    """
    for attempt in range(max_retries):
        wt = _ensure_worktree(cwd)
        state = _read_state(wt)
        result, message = fn(state)
        if message is None:
            # No state change — skip commit and push entirely
            return result
        _write_state(wt, result, message)
        if _push_state(wt):
            return result
        # Conflict: wait and retry
        delay = 2 ** attempt
        print(f"[mq] Push conflict on attempt {attempt + 1}, retrying in {delay}s...", file=sys.stderr)
        time.sleep(delay)
    print("[mq] ERROR: Failed to push state after max retries", file=sys.stderr)
    sys.exit(1)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_enqueue(args, cwd: str) -> None:
    def _do(state: dict):
        queue = state.get("queue", [])

        # Check if PR is already in the active batch — reject enqueue to avoid
        # inconsistent state (same PR in both current_batch and queue).
        batch = state.get("current_batch")
        if batch is not None and args.pr in batch.get("prs", []):
            return state, None  # no-op: PR is already in active batch

        existing = next((e for e in queue if e["pr"] == args.pr), None)

        if existing is not None:
            if existing["sha"] == args.sha:
                # Same commit — true no-op, don't even write state.
                return state, None
            else:
                # SHA changed: update in place (preserves queue position).
                existing["sha"] = args.sha
                existing["title"] = args.title
                existing["auto_merge"] = args.auto_merge
                existing["enqueued_at"] = datetime.now(timezone.utc).isoformat()
                new_state = dict(state)
                new_state["queue"] = queue
                return new_state, f"mq: re-enqueue PR #{args.pr} with new SHA {args.sha}"

        entry = {
            "pr": args.pr,
            "sha": args.sha,
            "title": args.title,
            "author": args.author,
            "auto_merge": args.auto_merge,
            "enqueued_at": datetime.now(timezone.utc).isoformat(),
        }
        queue.append(entry)
        new_state = dict(state)
        new_state["queue"] = queue
        return new_state, f"mq: enqueue PR #{args.pr}"

    final = _with_retry(_do, cwd)
    pos = next((i + 1 for i, e in enumerate(final["queue"]) if e["pr"] == args.pr), "?")
    queue_summary = [{"pr": e["pr"], "title": e["title"], "author": e["author"]} for e in final["queue"]]
    print(json.dumps({"position": pos, "queue_length": len(final["queue"]), "queue": queue_summary}))


def cmd_dequeue(args, cwd: str) -> None:
    removed = {"in_batch": False, "found": False, "batch_branch": "", "other_prs": []}

    def _do(state: dict):
        queue = [e for e in state.get("queue", []) if e["pr"] != args.pr]
        found = len(queue) < len(state.get("queue", []))
        removed["found"] = found

        batch = state.get("current_batch")
        in_batch = batch is not None and args.pr in batch.get("prs", [])
        removed["in_batch"] = in_batch

        # PR not in queue and not in batch — nothing to do, skip commit
        if not found and not in_batch:
            return state, None

        new_state = dict(state)
        new_state["queue"] = queue
        if in_batch:
            # Atomically clear the batch in the same commit so mq-finalize
            # cannot race between our queue removal and a separate clear-batch
            # call.  Also capture branch/other-prs for the caller's cleanup.
            removed["batch_branch"] = batch.get("branch", "")
            removed["other_prs"] = [p for p in batch.get("prs", []) if p != args.pr]
            new_state["current_batch"] = None
        return new_state, f"mq: dequeue PR #{args.pr}"

    _with_retry(_do, cwd)
    print(json.dumps(removed))


def cmd_remove_from_batch(args, cwd: str) -> None:
    """Remove a single PR from the current batch's prs/pr_details and from the queue.

    Unlike dequeue, this does NOT clear the entire batch — it only removes the
    specific PR, leaving all other PRs in the batch intact.
    Used by mq-process when a PR fails rebase during batch construction.
    """
    def _do(state: dict):
        # Remove from queue
        queue = [e for e in state.get("queue", []) if e["pr"] != args.pr]

        new_state = dict(state)
        new_state["queue"] = queue

        # Remove from batch prs/pr_details (but keep the batch alive)
        batch = state.get("current_batch")
        if batch is not None:
            batch = dict(batch)
            batch["prs"] = [p for p in batch.get("prs", []) if p != args.pr]
            batch["pr_details"] = [e for e in batch.get("pr_details", []) if e["pr"] != args.pr]
            # Remove from votes map if present
            if batch.get("votes") is not None:
                votes = dict(batch["votes"])
                votes.pop(str(args.pr), None)
                batch["votes"] = votes
            new_state["current_batch"] = batch

        return new_state, f"mq: remove-from-batch PR #{args.pr} (rebase conflict)"

    _with_retry(_do, cwd)


def cmd_start_batch(args, cwd: str) -> None:
    batch_info = {}

    def _do(state: dict):
        queue = state.get("queue", [])
        batch = state.get("current_batch")
        if batch is not None:
            # Already a batch running, return existing
            batch_info.update(batch)
            return state, "mq: start-batch no-op (batch already active)"

        if not queue:
            return state, "mq: start-batch no-op (queue empty)"

        take = min(args.max, len(queue))
        batch_prs = queue[:take]
        # Batch is auto-merge only if ALL PRs opted in
        batch_auto_merge = all(e.get("auto_merge", False) for e in batch_prs)
        new_batch = {
            "prs": [e["pr"] for e in batch_prs],
            "pr_details": batch_prs,
            "branch": args.branch or "",  # filled in later by update-batch-branch
            "base_sha": "",
            "auto_merge": batch_auto_merge,
            # votes only used when auto_merge=False; maps pr_num -> "pending"|"approved"
            "votes": {} if not batch_auto_merge else None,
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        batch_info.update(new_batch)
        new_state = dict(state)
        new_state["current_batch"] = new_batch
        new_state["queue"] = queue[take:]
        return new_state, f"mq: start-batch with PRs {[e['pr'] for e in batch_prs]}"

    _with_retry(_do, cwd)
    print(json.dumps(batch_info))


def cmd_update_batch_branch(args, cwd: str) -> None:
    def _do(state: dict):
        batch = state.get("current_batch")
        if batch is None:
            print("[mq] WARNING: update-batch-branch called with no active batch", file=sys.stderr)
            return state, "mq: update-batch-branch no-op"
        batch = dict(batch)
        batch["branch"] = args.branch
        batch["base_sha"] = args.base_sha or batch.get("base_sha", "")
        new_state = dict(state)
        new_state["current_batch"] = batch
        return new_state, f"mq: update batch branch to {args.branch}"

    _with_retry(_do, cwd)


def cmd_restore_batch(args, cwd: str) -> None:
    restored = {"prs": []}

    def _do(state: dict):
        batch = state.get("current_batch")
        if batch is None:
            return state, "mq: restore-batch no-op (no active batch)"

        queue = state.get("queue", [])
        batch_details = list(batch.get("pr_details", []))
        batch_prs = [entry["pr"] for entry in batch_details]
        restored["prs"] = batch_prs

        # Reinsert the active batch at the head of the queue, preserving the
        # batch order while avoiding duplicates if any entries are already back
        # in the queue due to a concurrent recovery path.
        remaining_queue = [entry for entry in queue if entry["pr"] not in batch_prs]
        new_state = dict(state)
        new_state["queue"] = batch_details + remaining_queue
        new_state["current_batch"] = None
        return new_state, f"mq: restore-batch for PRs {batch_prs}"

    _with_retry(_do, cwd)
    print(json.dumps(restored))


def cmd_set_merging(args, cwd: str) -> None:
    def _do(state: dict):
        batch = state.get("current_batch")
        if batch is None:
            return state, None  # no-op
        batch = dict(batch)
        batch["merging"] = True
        new_state = dict(state)
        new_state["current_batch"] = batch
        return new_state, "mq: set merging lock"

    _with_retry(_do, cwd)


def cmd_clear_batch(args, cwd: str) -> None:
    def _do(state: dict):
        new_state = dict(state)
        new_state["current_batch"] = None
        return new_state, "mq: clear-batch"

    _with_retry(_do, cwd)


def cmd_succeed_batch(args, cwd: str) -> None:
    succeeded = []

    def _do(state: dict):
        batch = state.get("current_batch")
        if batch is None:
            return state, "mq: succeed-batch no-op (no active batch)"
        batch_prs = set(batch.get("prs", []))
        succeeded.extend(batch_prs)
        queue = [e for e in state.get("queue", []) if e["pr"] not in batch_prs]
        new_state = dict(state)
        new_state["queue"] = queue
        new_state["current_batch"] = None
        return new_state, f"mq: succeed-batch for PRs {sorted(batch_prs)}"

    _with_retry(_do, cwd)
    print(json.dumps({"succeeded_prs": sorted(succeeded)}))


def cmd_fail_batch(args, cwd: str) -> None:
    removed_pr = {}

    def _do(state: dict):
        batch = state.get("current_batch")
        if batch is None:
            return state, "mq: fail-batch no-op (no active batch)"

        queue = state.get("queue", [])
        batch_details = list(batch.get("pr_details", []))
        # Remove the head PR (first in batch) — suspected CI failure culprit.
        head_pr = batch["prs"][0] if batch["prs"] else None
        removed_pr["pr"] = head_pr

        if head_pr is not None:
            # Find author from batch pr_details (not queue — PR was moved out
            # of queue into current_batch by start-batch).
            detail = next((e for e in batch_details if e["pr"] == head_pr), None)
            if detail:
                removed_pr["author"] = detail.get("author", "")
                removed_pr["title"] = detail.get("title", "")

        # Re-insert remaining batch PRs (excluding head) at the front of the
        # queue so they are retried in the next batch.
        remaining_batch = [e for e in batch_details if e["pr"] != head_pr]
        # Avoid duplicates if any PR was already re-added to queue concurrently.
        remaining_prs = {e["pr"] for e in remaining_batch}
        filtered_queue = [e for e in queue if e["pr"] not in remaining_prs]

        new_state = dict(state)
        new_state["queue"] = remaining_batch + filtered_queue
        new_state["current_batch"] = None
        return new_state, f"mq: fail-batch, removed head PR #{head_pr}, re-queued {[e['pr'] for e in remaining_batch]}"

    _with_retry(_do, cwd)
    print(json.dumps(removed_pr))


def cmd_add_vote(args, cwd: str) -> None:
    """Record a PR author's /approve-merge vote for the current batch."""
    result = {"ok": False, "reason": ""}

    def _do(state: dict):
        batch = state.get("current_batch")
        if batch is None:
            result["reason"] = "no active batch"
            return state, "mq: add-vote no-op (no active batch)"
        if args.pr not in batch.get("prs", []):
            result["reason"] = f"PR #{args.pr} not in active batch"
            return state, f"mq: add-vote no-op (PR #{args.pr} not in batch)"

        # Per-PR auto_merge check (not batch-level): auto-merge PRs don't need votes
        pr_detail = next((e for e in batch.get("pr_details", []) if e["pr"] == args.pr), None)
        if pr_detail and pr_detail.get("auto_merge", False):
            result["reason"] = f"PR #{args.pr} is configured for auto-merge, no vote needed"
            return state, f"mq: add-vote no-op (PR #{args.pr} is auto-merge)"

        # Only the PR's own author may cast the vote
        if pr_detail and pr_detail.get("author") != args.voter:
            result["reason"] = f"voter {args.voter} is not the author of PR #{args.pr}"
            return state, f"mq: add-vote rejected (wrong voter)"

        batch = dict(batch)
        votes = dict(batch.get("votes") or {})
        votes[str(args.pr)] = "approved"
        batch["votes"] = votes
        result["ok"] = True
        new_state = dict(state)
        new_state["current_batch"] = batch
        return new_state, f"mq: add-vote PR #{args.pr} by {args.voter}"

    _with_retry(_do, cwd)
    print(json.dumps(result))


def cmd_check_votes(args, cwd: str) -> None:

    """Exit 0 if all PRs in the batch have been approved, 1 otherwise.
    Prints JSON with 'all_approved', 'votes', and 'pending' list."""
    _git(["fetch", "origin", STATE_BRANCH], cwd=cwd)
    wt = _ensure_worktree(cwd)
    state = _read_state(wt)
    batch = state.get("current_batch")
    if batch is None:
        print(json.dumps({"all_approved": False, "reason": "no active batch"}))
        sys.exit(1)
    prs = batch.get("prs", [])
    votes = batch.get("votes") or {}
    pr_details_lookup = {e["pr"]: e for e in batch.get("pr_details", [])}
    # Only manual (non-auto-merge) PRs need to cast votes
    manual_prs = [pr for pr in prs if not pr_details_lookup.get(pr, {}).get("auto_merge", False)]
    if not manual_prs:
        print(json.dumps({"all_approved": True, "reason": "all PRs in batch are auto-merge"}))
        sys.exit(0)
    pending = [pr for pr in manual_prs if votes.get(str(pr)) != "approved"]
    all_approved = len(pending) == 0
    print(json.dumps({"all_approved": all_approved, "votes": votes, "pending": pending}))
    sys.exit(0 if all_approved else 1)


def cmd_get_state(args, cwd: str) -> None:
    result = _git(["fetch", "origin", STATE_BRANCH], cwd=cwd, check=False)
    if result.returncode != 0:
        # State branch not initialised yet – queue is empty.
        print(json.dumps(EMPTY_STATE.copy(), indent=2, ensure_ascii=False))
        return
    wt = _ensure_worktree(cwd)
    state = _read_state(wt)
    print(json.dumps(state, indent=2, ensure_ascii=False))


def cmd_has_batch(args, cwd: str) -> None:
    result = _git(["fetch", "origin", STATE_BRANCH], cwd=cwd, check=False)
    if result.returncode != 0:
        sys.exit(1)  # no batch if branch doesn't exist
    wt = _ensure_worktree(cwd)
    state = _read_state(wt)
    if state.get("current_batch") is not None:
        sys.exit(0)
    else:
        sys.exit(1)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main():
    cwd = os.environ.get("MQ_REPO_DIR", os.getcwd())

    parser = argparse.ArgumentParser(description="Merge Queue state manager")
    sub = parser.add_subparsers(dest="command", required=True)

    # enqueue
    p = sub.add_parser("enqueue")
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--sha", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--author", required=True)
    p.add_argument("--auto-merge", action="store_true", default=False)

    # dequeue
    p = sub.add_parser("dequeue")
    p.add_argument("--pr", type=int, required=True)

    # remove-from-batch
    p = sub.add_parser("remove-from-batch")
    p.add_argument("--pr", type=int, required=True)

    # start-batch
    p = sub.add_parser("start-batch")
    p.add_argument("--max", type=int, default=5)
    p.add_argument("--branch", default="")

    # update-batch-branch
    p = sub.add_parser("update-batch-branch")
    p.add_argument("--branch", required=True)
    p.add_argument("--base-sha", default="")

    # restore-batch
    sub.add_parser("restore-batch")

    # set-merging
    sub.add_parser("set-merging")

    # clear-batch
    sub.add_parser("clear-batch")

    # succeed-batch
    sub.add_parser("succeed-batch")

    # fail-batch
    sub.add_parser("fail-batch")

    # add-vote
    p = sub.add_parser("add-vote")
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--voter", required=True)

    # check-votes
    sub.add_parser("check-votes")

    # get-state
    sub.add_parser("get-state")

    # has-batch
    sub.add_parser("has-batch")

    args = parser.parse_args()

    dispatch = {
        "enqueue": cmd_enqueue,
        "dequeue": cmd_dequeue,
        "remove-from-batch": cmd_remove_from_batch,
        "start-batch": cmd_start_batch,
        "update-batch-branch": cmd_update_batch_branch,
        "restore-batch": cmd_restore_batch,
        "set-merging": cmd_set_merging,
        "clear-batch": cmd_clear_batch,
        "succeed-batch": cmd_succeed_batch,
        "fail-batch": cmd_fail_batch,
        "add-vote": cmd_add_vote,
        "check-votes": cmd_check_votes,
        "get-state": cmd_get_state,
        "has-batch": cmd_has_batch,
    }

    dispatch[args.command](args, cwd)


if __name__ == "__main__":
    main()
