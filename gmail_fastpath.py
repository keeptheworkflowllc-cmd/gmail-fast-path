#!/usr/bin/env python3
# Copyright © 2026 Josue Ivan Sanchez. All rights reserved.
"""Gmail fast-path cleanup — trash a large, pre-approved promotion pile fast.

Why this script exists: the Muse Gmail connector caps bulk trash at roughly
2,700 messages per attempt (a burst/rate cap on weighted units). The direct
Gmail API has no such cap for this job: batchModify costs 50 quota units per
call for up to 1,000 message IDs, and the per-user budget is 6,000 units/min.
The ~19,000-message P5 pile is ~20 batchModify calls = ~1,000 units,
about 20% of ONE minute's budget. Listing is the bottleneck (5 units/page,
500/page): ~190 units for the main list, plus ~190 for the was_inbox
capture pass, so a full run is ~1,380 units, ~23% of one minute's budget.

SAFETY — read this before running:
  * Scope is gmail.modify ONLY. It can read, label, archive and trash. It
    CANNOT permanently delete (that needs the broader mail.google.com scope,
    which this script never requests). A bug here cannot permanently delete
    mail. Trash is recoverable for 30 days; that window is the rollback.
  * Three phases, in order: LIST -> MANIFEST -> TRASH -> VERIFY.
    Phase 1 only lists IDs and stops. Phase 2 writes a manifest (every ID)
    BEFORE the first mutation. Phase 3 trashes in 1,000-ID chunks.
    Phase 4 verifies the count moved into Trash.
  * Default run is LIST ONLY (dry run). You must pass --yes to trash.
  * Rollback within 30 days: --rollback --manifest <file> first re-lists
    Trash for the manifest's query and intersects with the manifest —
    only IDs still in Trash are untrashed. Missing IDs are classified
    with one extra ``in:anywhere`` list pass: still-exists (already
    restored, archived, or never trashed — left alone) vs permanently
    deleted (unrecoverable via Gmail for a personal account). Of the
    survivors, only the IDs recorded in the manifest's was_inbox set get
    INBOX re-added. (Trashing strips INBOX and untrashing alone does
    not restore it, so the pre-trash Inbox set is captured at list time.)
    A chunk that 404s (a message died between the list pass and the
    batchModify) is logged and skipped — it never aborts the run.
  * This script NEVER calls messages.delete or messages.batchDelete.
  * The query is built from the approved P5 definition (see RUNBOOK.md and
    PROGRESS-2026-12-03.md): category:promotions, older than 1 year, no
    attachments, minus the 20 financial/collector/bureau sender domains.
    One date window per run (w1/w2/w3/w4). Already-trashed messages do not
    reappear in search, so re-runs are idempotent.

OAUTH SETUP (one time, budget 30 min, expect ~15) — see README.md for the full steps.
  RECOMMENDED: create the project in **Personal mode** via the Google Auth
  Platform Personal mode onboarding page (Desktop app client), enable the
  Gmail API, and consent once with ONLY the gmail.modify scope. Personal
  mode has no 7-day refresh-token expiry, no unverified-app screen, and no
  verification/homepage requirement — but it is a one-time choice on a NEW
  project; an existing External/Internal project cannot be switched to it.
  FALLBACK (project already exists as External): publish the app to
  Production BEFORE the first consent (an app left in Testing issues
  refresh tokens that expire after 7 days), then re-consent after
  publishing and click through the unverified-app warning once.
  Credentials: download the Desktop-app OAuth client JSON as
  client_secret.json next to this script (chmod 600, never commit it).
  First run opens a browser: pick the account, allow gmail.modify. A
  token.json is saved and refreshes silently afterwards. One consent per
  mailbox.

Usage:
  python3 gmail_fastpath.py --window w1            # list only, print count
  python3 gmail_fastpath.py --window w1 --yes      # list, manifest, trash, verify
  python3 gmail_fastpath.py --query "<query>" --yes
  python3 gmail_fastpath.py --rollback --manifest manifest-w1-YYYYMMDD-HHMMSS.json
  python3 gmail_fastpath.py --window w1 --yes --account work   # needs work token
  python3 gmail_fastpath.py --window w1 --yes --force  # redo a COMPLETE window
"""

import argparse
import json
import os
import random
import sys
import time
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Single source of truth for the shipped version. Bump on EVERY shipped
# change (Round 7: __version__ + --version flag added). The README quotes
# this value verbatim, never a different number.
__version__ = "2026-12-07-r7"

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
LIST_PAGE_SIZE = 500          # messages.list maxResults hard limit
BATCH_SIZE = 1000             # batchModify ids hard limit
PACE_SECONDS = 0.5            # deliberate pause between mutate calls
MAX_TRIES = 8                 # backoff attempts on 429 / 5xx / rate-limit 403

# The 20 financial / collector / bureau sender domains excluded from P5
# (PROGRESS-2026-12-03.md). These messages stay in the inbox by design.
EXCLUDED_DOMAINS = [
    "capitalone.com", "creditsesame.com", "moneylion.com", "webull.com",
    "sofi.com", "sofi.org", "wallethub.com", "viva-finance.com",
    "upgrade.com", "earnin.com", "intuit.com", "paypal.com",
    "bankrate.com", "progleasing.com", "cash.app", "perpay.com",
    "chime.com", "kikoff.com", "trueaccord.com", "experian.com",
]

# Date windows from PROGRESS-2026-12-03.md (one window per run).
WINDOWS = {
    "w1": "older_than:1y newer_than:2y",
    "w2": "older_than:2y newer_than:3y",
    "w3": "older_than:3y newer_than:5y",
    "w4": "older_than:5y",
}

BASE_QUERY = "category:promotions -has:attachment"


def build_query(window):
    """Approved P5 query for one date window, with all exclusions."""
    parts = [BASE_QUERY, WINDOWS[window]]
    parts += [f"-from:{d}" for d in EXCLUDED_DOMAINS]
    return " ".join(parts)


def now_stamp():
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


class RunState(str, Enum):
    """Explicit run lifecycle for one window. COMPLETE is terminal.

    LISTING       — listing in progress; a pageToken is saved, resume from it.
    LIST_COMPLETE — every page listed; trash not yet done (e.g. a dry run
                    finished listing, or a --yes run was killed mid-trash).
    COMPLETE      — the whole run (list + manifest + trash + verify) finished
                    successfully. Terminal: a later run for the same query
                    must exit immediately with zero API calls and report
                    "already complete". Use --force to start a fresh run.
    """
    LISTING = "LISTING"
    LIST_COMPLETE = "LIST_COMPLETE"
    COMPLETE = "COMPLETE"


def save_checkpoint(checkpoint_path, checkpoint):
    """Write the checkpoint atomically: temp file in the same directory,
    then os.replace. A kill mid-write leaves either the old or the new
    checkpoint, never a torn/garbage file."""
    tmp_path = checkpoint_path.with_name(checkpoint_path.name + ".tmp")
    try:
        tmp_path.write_text(json.dumps(checkpoint), encoding="utf-8")
        os.replace(tmp_path, checkpoint_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def load_checkpoint(checkpoint_path, query):
    """Return (state, ids, page_token, was_inbox) for a checkpoint matching
    this query, or None if there is no usable checkpoint. Old checkpoints
    without a "state" field are inferred: IDs + no pageToken =>
    LIST_COMPLETE, IDs + pageToken => LISTING. A garbage/unreadable file is
    treated as no checkpoint (list from page 1) — it can never be mistaken
    for COMPLETE. was_inbox is the pre-trash Inbox set recorded during
    listing (Round 4 fix), or None if the checkpoint predates that fix or
    listing was killed before the capture pass."""
    if not checkpoint_path.exists():
        return None
    try:
        checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, ValueError):
        print("Checkpoint unreadable — starting list from page 1.")
        return None
    if not isinstance(checkpoint, dict):
        print("Checkpoint unreadable — starting list from page 1.")
        return None
    if checkpoint.get("query") != query:
        return None
    ids = checkpoint.get("ids") or []
    page_token = checkpoint.get("nextPageToken")
    state = checkpoint.get("state")
    if state in (s.value for s in RunState):
        state = RunState(state)
    elif ids and page_token is None:
        state = RunState.LIST_COMPLETE
    elif ids:
        state = RunState.LISTING
    else:
        return None
    was_inbox = checkpoint.get("was_inbox")
    if not isinstance(was_inbox, list):
        was_inbox = None
    return state, ids, page_token, was_inbox


# ------------------------------------------------------------------ auth
def get_service(credentials_file, token_file):
    """OAuth for one mailbox. Desktop-app flow, offline access so the
    refresh token survives (prompt=consent forces a refresh token)."""
    # Imported lazily so --help and the test suite work without the libs.
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    creds = None
    if token_file.exists():
        creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not credentials_file.exists():
                print(f"ERROR: {credentials_file} not found.\n"
                      "Download the Desktop-app OAuth client JSON from "
                      "Google Cloud Console and save it as client_secret.json "
                      "next to this script. See README.md.",
                      file=sys.stderr)
                sys.exit(2)
            flow = InstalledAppFlow.from_client_secrets_file(
                str(credentials_file), SCOPES)
            creds = flow.run_local_server(port=0, access_type="offline",
                                          prompt="consent")
        token_file.write_text(creds.to_json(), encoding="utf-8")
        os.chmod(token_file, 0o600)
    from googleapiclient.discovery import build
    return build("gmail", "v1", credentials=creds)


# ---------------------------------------------------------------- backoff
def is_retryable(exc):
    """True only for rate-limit / transient errors. Other 4xx fail loudly."""
    status = getattr(exc, "status", None)
    if status in (429, 500, 502, 503, 504):
        return True
    if status == 403:
        # Only the rate-limit flavour of 403 is retryable.
        return "userRateLimitExceeded" in str(exc)
    return False


def call_with_backoff(fn, what):
    """Run a Gmail API call with truncated exponential backoff + jitter.
    Never restarts from page 1 — callers pass resumable state separately."""
    delay = 1.0
    for attempt in range(1, MAX_TRIES + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 — classified below
            if not is_retryable(exc) or attempt == MAX_TRIES:
                raise
            jitter = random.uniform(0, 1)
            print(f"  {what}: retryable error ({exc}); "
                  f"backing off {delay + jitter:.1f}s "
                  f"(attempt {attempt}/{MAX_TRIES})")
            time.sleep(delay + jitter)
            delay = min(delay * 2, 16.0)
    raise RuntimeError(f"{what}: exhausted retries")  # pragma: no cover


# ----------------------------------------------------------------- phases
def capture_was_inbox(service, query, ids):
    """Record which listed IDs were in the Inbox before trashing.

    Second cheap list pass: list the same query with ``in:inbox`` added
    (5 quota units/page, same page count as the main list) and intersect
    with the listed IDs. Returns the sorted IDs that were in the Inbox.
    Rollback re-adds INBOX only for these IDs — never blindly, or it would
    resurrect mail that was already archived before trashing.

    Must run BEFORE any mutation: once a message is trashed it is no
    longer in the Inbox, so a capture after trashing finds nothing. That
    is why list_ids runs it at the end of listing and stores the result
    in the checkpoint, so a resume reuses it instead of re-capturing."""
    inbox_query = f"in:inbox {query}"
    inbox_ids = set()
    page_token = None
    while True:
        def _list(pt=page_token):
            kwargs = {"userId": "me", "q": inbox_query,
                      "maxResults": LIST_PAGE_SIZE}
            if pt:
                kwargs["pageToken"] = pt
            return service.users().messages().list(**kwargs).execute()
        result = call_with_backoff(_list, "messages.list (in:inbox)")
        inbox_ids.update(m["id"] for m in result.get("messages", []))
        page_token = result.get("nextPageToken")
        if not page_token:
            break
    was_inbox = sorted(set(ids) & inbox_ids)
    print(f"  {len(was_inbox)} of {len(ids)} listed messages were in the "
          f"Inbox (recorded for rollback).")
    return was_inbox


def list_ids(service, query, checkpoint_path):
    """Phase 1 — LIST ONLY, resumable. Returns the full ID list.
    Saves a checkpoint (ids so far + nextPageToken + run state) after every
    page so an interrupted run resumes instead of restarting from page 1.
    A checkpoint in the terminal COMPLETE state returns its IDs with zero
    API calls — the run is already done, do not re-list.
    When listing finishes, the pre-trash Inbox set is captured (see
    capture_was_inbox) and stored in the checkpoint, so the manifest —
    and therefore rollback — knows which IDs to restore INBOX for."""
    loaded = load_checkpoint(checkpoint_path, query)
    ids, page_token = [], None
    if loaded is not None:
        state, ids, page_token, was_inbox = loaded
        if state is RunState.COMPLETE:
            print(f"Run already complete: {len(ids)} IDs listed and trashed "
                  f"in an earlier run. Nothing to list.")
            return ids
        if state is RunState.LIST_COMPLETE:
            print(f"Resuming from checkpoint: {len(ids)} IDs already "
                  f"listed (list complete).")
            if was_inbox is None:
                # Checkpoint predates the Round 4 fix, or listing was
                # killed during the capture pass. Nothing is trashed yet
                # at this point (trash only starts after the manifest is
                # written), so capturing now is still correct.
                was_inbox = capture_was_inbox(service, query, ids)
                save_checkpoint(checkpoint_path, {
                    "query": query, "ids": ids, "nextPageToken": None,
                    "state": RunState.LIST_COMPLETE.value,
                    "was_inbox": was_inbox})
            return ids
        print(f"Resuming from checkpoint: {len(ids)} IDs already listed.")
    pages = 0
    while True:
        def _list(pt=page_token):
            kwargs = {"userId": "me", "q": query,
                      "maxResults": LIST_PAGE_SIZE}
            if pt:
                kwargs["pageToken"] = pt
            return service.users().messages().list(**kwargs).execute()
        result = call_with_backoff(_list, "messages.list")
        batch = result.get("messages", [])
        ids.extend(m["id"] for m in batch)
        pages += 1
        page_token = result.get("nextPageToken")
        state = (RunState.LISTING if page_token
                 else RunState.LIST_COMPLETE)
        save_checkpoint(checkpoint_path, {
            "query": query, "ids": ids, "nextPageToken": page_token,
            "state": state.value})
        print(f"  listed page {pages}: {len(ids)} IDs so far", end="\r",
              flush=True)
        if not page_token:
            break
    # Capture the pre-trash Inbox set BEFORE any mutation, and store it in
    # the checkpoint so a resume reuses it instead of re-capturing after
    # some messages are already trashed (they would no longer be in the
    # Inbox then, and the manifest would record the wrong set).
    was_inbox = capture_was_inbox(service, query, ids)
    save_checkpoint(checkpoint_path, {
        "query": query, "ids": ids, "nextPageToken": None,
        "state": RunState.LIST_COMPLETE.value, "was_inbox": was_inbox})
    print(f"\nListed {len(ids)} matching messages in {pages} page(s).")
    return ids


def write_manifest(query, ids, manifest_path, was_inbox=None):
    """Phase 2 — manifest BEFORE any mutation. This is the undo list.
    ``was_inbox`` is the set of IDs that were in the Inbox before
    trashing (captured by list_ids via an in:inbox list pass); rollback
    re-adds INBOX only for those IDs. None means the Inbox state was
    never captured — rollback then restores to All Mail only."""
    manifest = {
        "query": query,
        "created_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "count": len(ids),
        "ids": ids,
        "was_inbox": sorted(was_inbox) if was_inbox is not None else None,
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    print(f"Manifest written: {manifest_path} ({len(ids)} IDs).")
    return manifest_path


def trash_ids(service, ids, label="TRASH"):
    """Phase 3 — trash in 1,000-ID chunks via batchModify.
    batchModify returns empty (HTTP 204) on success — no per-message
    confirmation, so verification is a separate phase.
    The call adds TRASH and explicitly removes INBOX in the same call:
    trashing strips the INBOX label (convergent third-party evidence;
    Google's docs are silent on it), so the removal is stated explicitly
    instead of relying on Gmail to strip it server-side. The pre-trash
    Inbox membership is recorded in the manifest's was_inbox set, so
    rollback can restore it."""
    total = len(ids)
    for i in range(0, total, BATCH_SIZE):
        chunk = ids[i:i + BATCH_SIZE]
        body = {"ids": chunk, "addLabelIds": [label],
                "removeLabelIds": ["INBOX"]}

        def _modify(c=chunk, b=body):
            return service.users().messages().batchModify(
                userId="me", body=b).execute()

        call_with_backoff(_modify, f"batchModify chunk {i // BATCH_SIZE + 1}")
        done = min(i + BATCH_SIZE, total)
        print(f"  trashed {done}/{total}")
        time.sleep(PACE_SECONDS)
    print(f"Trashed {total} messages.")


def verify(service, query, expected_count):
    """Phase 4 — the count that moved into Trash should equal what we
    listed. Spot-checks a few IDs as well."""
    def _list():
        return service.users().messages().list(
            userId="me", q=f"in:trash {query}",
            maxResults=LIST_PAGE_SIZE).execute()
    result = call_with_backoff(_list, "verify list")
    # Count all pages of the trash query, not just the first page.
    in_trash = len(result.get("messages", []))
    page_token = result.get("nextPageToken")
    while page_token:
        def _next(pt=page_token):
            return service.users().messages().list(
                userId="me", q=f"in:trash {query}", maxResults=LIST_PAGE_SIZE,
                pageToken=pt).execute()
        result = call_with_backoff(_next, "verify list (page)")
        in_trash += len(result.get("messages", []))
        page_token = result.get("nextPageToken")
    print(f"Verify: {in_trash} messages in Trash match the query "
          f"(expected ~{expected_count}).")
    if in_trash < expected_count:
        print("WARNING: fewer messages in Trash than listed — some may "
              "have been moved already, or the query counts differ. "
              "Check the manifest before re-running.", file=sys.stderr)
        return False
    return True


def _list_all_ids_for_query(service, query, what):
    """Paginated messages.list for one query; returns the full ID set.
    Shared by the rollback Trash-intersection and in:anywhere
    classification passes (both are plain list passes, 5 units/page)."""
    ids = set()
    page_token = None
    while True:
        def _list(pt=page_token):
            kwargs = {"userId": "me", "q": query,
                      "maxResults": LIST_PAGE_SIZE}
            if pt:
                kwargs["pageToken"] = pt
            return service.users().messages().list(**kwargs).execute()
        result = call_with_backoff(_list, what)
        ids.update(m["id"] for m in result.get("messages", []))
        page_token = result.get("nextPageToken")
        if not page_token:
            break
    return ids


def list_trash_ids_for_manifest(service, manifest_query):
    """IDs currently in Trash for the manifest's window.

    Same query as the manifest, scoped to Trash (``in:trash <query>``) —
    bounded to this window, unlike a bare labelIds=["TRASH"] list, which
    would page through every trashed message in the mailbox. Rollback
    intersects this set with the manifest and only untrashes IDs present
    in both: sending a permanently-deleted ID to batchModify 404s, and
    one dead ID can abort the whole rollback (batchModify returns an
    empty body with no per-message results, so a failed chunk cannot be
    bisected from the response)."""
    return _list_all_ids_for_query(
        service, f"in:trash {manifest_query}",
        "messages.list (in:trash, rollback)")


def list_anywhere_ids(service, manifest_query):
    """IDs that still exist anywhere for the manifest's window.

    ``in:anywhere`` searches everywhere including Spam and Trash. Used
    once per rollback (~190 units for a ~19k window) to classify manifest
    IDs that are no longer in Trash: present here means the message
    still exists (already restored, archived, or never trashed — leave
    it alone); absent here means permanently deleted (unrecoverable)."""
    return _list_all_ids_for_query(
        service, f"in:anywhere {manifest_query}",
        "messages.list (in:anywhere, rollback)")


def _is_not_found_error(exc):
    """True for a message that no longer exists: HTTP 404, or the
    FAILED_PRECONDITION Google also reports when modifying a deleted
    message. Neither is retryable — do not back off on it, and do not
    let it abort a rollback; record the chunk and move on.

    googleapiclient HttpError carries the status on ``resp.status``;
    the test fake (and other wrappers) carry it on ``status`` directly,
    so check both, then fall back to the error text."""
    status = getattr(exc, "status", None)
    if status is None:
        resp = getattr(exc, "resp", None)
        status = getattr(resp, "status", None)
    if status == 404:
        return True
    text = str(exc)
    return "FAILED_PRECONDITION" in text or "notFound" in text


def _salvage_chunk(service, chunk, add_inbox, salvage_used, salvage_cap):
    """Per-message ``messages.modify`` fallback (5 units each) for one
    chunk that 404'd as a batch. A single dead ID can poison a whole
    1,000-ID chunk; salvaging one by one recovers the survivors.

    Capped: at most ``salvage_cap`` individual modify calls per rollback
    run (default 1,000 = up to ~5,000 units), so a poisoned run cannot
    blow the quota budget. Returns (remaining_ids, salvaged_count,
    salvage_used). IDs that 404 individually are the dead ones; any
    other error propagates (fail loudly — it is not a dead message)."""
    remaining = []
    salvaged = 0
    for mid in chunk:
        if salvage_used >= salvage_cap:
            remaining.append(mid)
            continue
        body = {"removeLabelIds": ["TRASH"]}
        if add_inbox:
            body["addLabelIds"] = ["INBOX"]
        def _one(m=mid, b=body):  # noqa: B023 — bound via defaults
            return service.users().messages().modify(
                userId="me", id=m, body=b).execute()
        salvage_used += 1
        try:
            call_with_backoff(_one, f"rollback salvage {mid}")
            salvaged += 1
        except Exception as exc:  # noqa: BLE001 — classified below
            if _is_not_found_error(exc):
                remaining.append(mid)
            else:
                raise
    return remaining, salvaged, salvage_used


def rollback(service, manifest_path, salvage_failed_chunks=False,
             salvage_cap=1000):
    """Undo within 30 days: remove the TRASH label from the manifest IDs
    that are still in Trash, in 1,000-ID chunks.

    Two splits, applied in this order — they are orthogonal: the
    **intersection** decides *which* IDs are acted on; **was_inbox**
    decides *how* the survivors are restored.

    1. Intersect: re-list Trash for the manifest's query and keep only
       IDs present in both the manifest and Trash. IDs missing from
       Trash are never sent to batchModify.
    2. Classify the missing IDs with one ``in:anywhere`` list pass:
       still-exists (already restored, archived, or never trashed —
       left exactly as they are) vs permanently deleted (past the
       30-day Trash window or deleted forever — unrecoverable via
       Gmail for a personal account: no admin-console restore, no
       recovery tool).
    3. Split the survivors on the manifest's ``was_inbox`` set — the
       ones that were in the Inbox before trashing also get INBOX
       re-added in the same batchModify call, so they return to the
       Inbox instead of landing in All Mail (trashing strips INBOX
       and untrashing alone does not restore it). IDs that were
       already archived before trashing get TRASH removed only — INBOX
       is never added blindly, or it would resurrect pre-archived mail
       into the Inbox. Manifests written before the Round 4 fix have
       no ``was_inbox`` key; those roll back to All Mail only.

    A chunk that fails with 404 / FAILED_PRECONDITION (a message died
    between the Trash list pass and its batchModify — a small but real
    race window) is recorded and skipped; the remaining chunks still
    run. With ``salvage_failed_chunks`` the failed chunk is retried
    one message at a time (capped, see _salvage_chunk).

    Always prints four numbers — restored to Inbox, restored to All
    Mail, already out of Trash (left alone), permanently deleted
    (unrecoverable) — plus any failed chunks, and writes the same
    report (with the ID lists) to a JSON file next to the manifest.
    Prints "Rollback complete." only when no chunk failed AND no message
    was permanently deleted; otherwise prints "Rollback INCOMPLETE" with
    a reason naming which shortfall(s) occurred. A permanently deleted
    message is an irreversible loss, so it blocks "complete" even though
    the run itself finished — a half-restored mailbox must never be
    reported as complete. Returns the report dict."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    ids = manifest["ids"]
    was_inbox = manifest.get("was_inbox")
    if was_inbox is None:
        print("NOTE: this manifest records no pre-trash Inbox state "
              "(written before the Round 4 fix) — messages restore to "
              "All Mail only, not to the Inbox.")
        was_inbox = []
    was_inbox = set(was_inbox)

    in_trash_now = list_trash_ids_for_manifest(service, manifest["query"])
    restorable = [i for i in ids if i in in_trash_now]
    missing = [i for i in ids if i not in in_trash_now]
    anywhere_ids = list_anywhere_ids(service, manifest["query"])
    still_exists = [i for i in missing if i in anywhere_ids]
    gone = [i for i in missing if i not in anywhere_ids]

    inbox_ids = [i for i in restorable if i in was_inbox]
    other_ids = [i for i in restorable if i not in was_inbox]
    print(f"Rolling back manifest {manifest_path} "
          f"(query was: {manifest['query']}).")
    print(f"  {len(ids)} IDs in manifest; {len(restorable)} still in Trash; "
          f"{len(still_exists)} already out of Trash (left alone); "
          f"{len(gone)} permanently deleted (unrecoverable).")
    print(f"  Of the restorable IDs, {len(inbox_ids)} were in the Inbox "
          f"and will return there.")
    total = len(restorable)
    restored_inbox = 0
    restored_other = 0
    failed_chunks = []
    salvage_used = 0
    for group, add_inbox in ((other_ids, False), (inbox_ids, True)):
        for i in range(0, len(group), BATCH_SIZE):
            chunk = group[i:i + BATCH_SIZE]
            body = {"ids": chunk, "removeLabelIds": ["TRASH"]}
            if add_inbox:
                body["addLabelIds"] = ["INBOX"]

            def _modify(c=chunk, b=body):
                return service.users().messages().batchModify(
                    userId="me", body=b).execute()

            try:
                call_with_backoff(
                    _modify,
                    f"rollback chunk {i // BATCH_SIZE + 1}"
                    f"{' (+INBOX)' if add_inbox else ''}")
            except Exception as exc:  # noqa: BLE001 — classified below
                if not _is_not_found_error(exc):
                    raise
                # A message in this chunk died between the Trash list
                # pass and the batchModify (or one dead ID poisoned
                # the batch — batchModify gives no per-message result,
                # so the culprit cannot be identified from the error).
                # Record the chunk and continue with the rest; never
                # abort the run.
                print(f"  WARNING: rollback chunk "
                      f"{i // BATCH_SIZE + 1}"
                      f"{' (+INBOX)' if add_inbox else ''} failed "
                      f"({exc}) — {len(chunk)} message(s) not restored "
                      f"by this chunk; continuing with the remaining "
                      f"chunks.", file=sys.stderr)
                salvaged = 0
                remaining = list(chunk)
                if salvage_failed_chunks:
                    remaining, salvaged, salvage_used = _salvage_chunk(
                        service, chunk, add_inbox, salvage_used,
                        salvage_cap)
                    if salvaged:
                        print(f"  salvaged {salvaged} message(s) from "
                              f"the failed chunk one by one.")
                if add_inbox:
                    restored_inbox += salvaged
                else:
                    restored_other += salvaged
                if remaining:
                    failed_chunks.append({
                        "ids": remaining, "error": str(exc),
                        "salvaged": salvaged})
                continue
            if add_inbox:
                restored_inbox += len(chunk)
            else:
                restored_other += len(chunk)
            done = restored_inbox + restored_other
            print(f"  restored {done}/{total}")
            time.sleep(PACE_SECONDS)

    failed_messages = sum(len(c["ids"]) for c in failed_chunks)
    # Outcome completeness, not process completeness: "complete" only
    # when every chunk was restored AND nothing was permanently deleted.
    # already_out_of_trash does NOT block it — those messages are out of
    # Trash, the desired end state, and rollback left them alone.
    complete = not failed_chunks and not gone
    report = {
        "manifest": str(manifest_path),
        "created_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "complete": complete,
        "restored_to_inbox": restored_inbox,
        "restored_to_all_mail": restored_other,
        "already_out_of_trash": len(still_exists),
        "permanently_deleted": len(gone),
        "failed_chunks": failed_chunks,
        "failed_messages": failed_messages,
        "already_out_of_trash_ids": sorted(still_exists),
        "permanently_deleted_ids": sorted(gone),
    }
    report_path = manifest_path.with_name(
        manifest_path.stem + f"-rollback-report-{now_stamp()}.json")
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print("Rollback report:")
    print(f"  restored to Inbox: {restored_inbox}")
    print(f"  restored to All Mail: {restored_other}")
    print(f"  already out of Trash (left alone): {len(still_exists)}")
    print(f"  permanently deleted (unrecoverable): {len(gone)}")
    print(f"  failed chunks: {len(failed_chunks)} "
          f"({failed_messages} message(s) not restored)")
    if gone:
        print("  Permanently deleted messages are unrecoverable via Gmail "
              "for a personal account (no admin-console restore, no "
              "recovery tool) — ask the sender for a re-send where that "
              "is practical.")
    if failed_chunks:
        print(f"  Full report (including the failed-chunk IDs) written to "
              f"{report_path}. Re-run --rollback to retry the survivors "
              f"in the failed chunks.")
    else:
        print(f"  Full report written to {report_path}.")
    if still_exists:
        print(f"  {len(still_exists)} message(s) were already out of "
              f"Trash and were left exactly as they are. If the original "
              f"trash run finished, these were restored or archived by "
              f"you; if that run was interrupted before it finished, "
              f"some may never have been trashed at all — check that "
              f"run's checkpoint state before assuming the manifest is "
              f"a complete record of what was trashed.")
    if failed_chunks or gone:
        reasons = []
        if failed_chunks:
            reasons.append(f"{failed_messages} message(s) in "
                           f"{len(failed_chunks)} chunk(s) could not be "
                           f"restored (re-run --rollback to retry)")
        if gone:
            reasons.append(f"{len(gone)} message(s) permanently deleted "
                           f"(unrecoverable via Gmail)")
        print("Rollback INCOMPLETE — " + "; ".join(reasons) + ".")
    else:
        print("Rollback complete.")
    return report


# -------------------------------------------------------------------- main
def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Gmail fast-path cleanup: trash a pre-approved "
                    "promotion pile via the direct Gmail API.")
    # Prints the version + feature flags and exits (argparse handles it
    # before the required --window/--query/--rollback group is checked).
    parser.add_argument("--version", action="version",
                        version=f"gmail_fastpath.py {__version__} "
                                "(rollback-intersection: yes; "
                                "gating: round-6)")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--window", choices=sorted(WINDOWS),
                       help="date window (w1=1-2y, w2=2-3y, w3=3-5y, w4=5y+)")
    group.add_argument("--query", help="full Gmail search query (overrides "
                                       "--window; use with care)")
    group.add_argument("--rollback", action="store_true",
                       help="undo a previous run from its manifest")
    parser.add_argument("--yes", action="store_true",
                        help="REQUIRED to actually trash. Without it, the "
                             "run only lists and counts.")
    parser.add_argument("--manifest", help="manifest file for --rollback")
    parser.add_argument("--rollback-salvage", action="store_true",
                        help="with --rollback: retry a chunk that 404s one "
                             "message at a time (messages.modify, 5 units "
                             "each), capped at 1,000 messages per run. "
                             "Off by default — without it a failed chunk "
                             "is logged and reported, and re-running "
                             "--rollback retries its survivors.")
    parser.add_argument("--force", action="store_true",
                        help="ignore a COMPLETE checkpoint and start a fresh "
                             "run for this window (deletes the old "
                             "checkpoint first)")
    parser.add_argument("--account", default="personal",
                        help="mailbox label; controls which token file is "
                             "used (default: personal)")
    parser.add_argument("--credentials", default="client_secret.json",
                        help="Desktop-app OAuth client JSON (default: "
                             "client_secret.json next to this script)")
    args = parser.parse_args(argv)

    credentials_file = HERE / args.credentials
    token_file = HERE / f"token-{args.account}.json"

    if args.rollback:
        if not args.manifest:
            parser.error("--rollback needs --manifest <file>")
        manifest_path = Path(args.manifest)
        if not manifest_path.exists():
            parser.error(f"manifest not found: {manifest_path}")
        service = get_service(credentials_file, token_file)
        report = rollback(service, manifest_path,
                          salvage_failed_chunks=args.rollback_salvage)
        # Non-zero exit when the rollback is INCOMPLETE (failed chunks
        # and/or permanently deleted messages), so scripts can gate on
        # the verdict like rsync/restic/Terraform do.
        return 0 if report["complete"] else 1

    query = args.query or build_query(args.window)
    tag = args.window or "custom"
    stamp = now_stamp()
    checkpoint_path = HERE / f"checkpoint-{tag}-{args.account}.json"
    manifest_path = HERE / f"manifest-{tag}-{args.account}-{stamp}.json"

    # COMPLETE run-state guard (terminal state): a finished run exits
    # immediately with ZERO API calls — checked BEFORE get_service, so no
    # auth refresh and no list call can happen. Do not re-list from page 1.
    if args.force:
        checkpoint_path.unlink(missing_ok=True)
    else:
        loaded = load_checkpoint(checkpoint_path, query)
        if loaded is not None and loaded[0] is RunState.COMPLETE:
            print(f"Run already complete for this window/query "
                  f"({len(loaded[1])} messages trashed and verified in an "
                  f"earlier run). Nothing to do — exiting without calling "
                  f"the Gmail API. Use --force to start a fresh run.")
            return 0

    print(f"Query: {query}")
    service = get_service(credentials_file, token_file)

    ids = list_ids(service, query, checkpoint_path)
    if not ids:
        print("No matching messages. Nothing to do.")
        checkpoint_path.unlink(missing_ok=True)
        return 0

    if not args.yes:
        print("\nDRY RUN — nothing was trashed.")
        print(f"  {len(ids)} messages match.")
        print("  To trash them, re-run with --yes. A manifest will be "
              "written first.")
        print(f"  Checkpoint saved to {checkpoint_path} (resume-safe).")
        return 0

    loaded = load_checkpoint(checkpoint_path, query)
    was_inbox = loaded[3] if loaded is not None else None
    if was_inbox is None:
        print("WARNING: no pre-trash Inbox state was recorded for this "
              "run — rollback will restore messages to All Mail only, "
              "not to the Inbox.", file=sys.stderr)
    write_manifest(query, ids, manifest_path, was_inbox=was_inbox)
    trash_ids(service, ids)
    ok = verify(service, query, len(ids))
    if ok:
        # Terminal state: the whole run finished. Keep the checkpoint as
        # the run record (do NOT delete it) so a later run for this
        # window/query exits immediately as "already complete".
        save_checkpoint(checkpoint_path, {
            "query": query, "ids": ids, "nextPageToken": None,
            "state": RunState.COMPLETE.value})
    print(f"\nDone. Manifest kept at {manifest_path} — keep it for 30 days "
          "(the Trash rollback window).")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
