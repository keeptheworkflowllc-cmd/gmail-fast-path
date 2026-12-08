# Gmail fast-path cleanup

Trash the ~19,000-message P5 promotion pile in minutes instead of many
connector attempts. Uses the **direct Gmail API** (`batchModify`, 1,000 IDs
per call, 50 quota units per call) — not the Muse Gmail connector, so the
connector's ~2,700-per-attempt burst cap does not apply here.

## What it does

Three phases, in order: **LIST → MANIFEST → TRASH → VERIFY**.

1. **List** — pages `messages.list` (500/page), dedupes IDs, saves a
   resumable checkpoint after every page (atomic temp-file + rename
   write, with an explicit run state — see "Run states & resume" below).
   A dry run stops here.
2. **Manifest** — writes `manifest-<window>-<account>-<timestamp>.json`
   (query + every ID + the `was_inbox` set: the IDs that were in the
   Inbox before trashing) **before** the first mutation. That file is the
   undo list. Keep it for 30 days (Gmail's Trash rollback window).
3. **Trash** — `batchModify` with `addLabelIds: ["TRASH"]` and
   `removeLabelIds: ["INBOX"]`, 1,000 IDs per call, 0.5 s pacing. Trash,
   never permanent delete.
4. **Verify** — counts the query inside `in:trash`; the count should match
   what was listed.

Rollback (within 30 days of each chunk's trash date — see below): first
re-lists Trash for the manifest's query and intersects with the
manifest — only IDs still in Trash are untrashed. Missing IDs are
classified with one extra `in:anywhere` list pass (still exists vs
permanently deleted) and reported, never sent to `batchModify`. Of the
survivors, `addLabelIds: ["INBOX"]` is applied only to the IDs recorded
in the manifest's `was_inbox` set, so those return to the Inbox instead
of landing in All Mail. A chunk that 404s (a message died between the
Trash list pass and the `batchModify`) is logged and skipped — it never
aborts the run; `--rollback-salvage` retries such a chunk one message
at a time (capped at 1,000 messages per run).

## Run states & resume

Each window's run has an explicit state, stored in
`checkpoint-<window>-<account>.json`:

| State | Meaning |
|---|---|
| `LISTING` | Listing in progress; resume from the saved `pageToken`. |
| `LIST_COMPLETE` | Every page listed; trash not yet done (e.g. a dry run finished, or a `--yes` run was killed mid-trash). A re-run resumes without re-fetching pages. |
| `COMPLETE` | **Terminal.** The whole run (list + manifest + trash + verify) finished successfully. A later run for the same window/query exits immediately, reports **"already complete"**, and makes **zero Gmail API calls** — it does not re-list from page 1. |

A killed run is safe to resume: re-trashing an already-trashed batch is a
harmless no-op (`batchModify` re-adding `TRASH` changes nothing), and the
manifest is never rewritten on resume. To deliberately start a window over
after it reached `COMPLETE` (e.g. new mail arrived since), pass `--force`,
which deletes the old checkpoint first.

The checkpoint also records the `was_inbox` set (captured by a second list
pass — the same query with `in:inbox` added — at the end of listing, before
any mutation). A resume reuses the recorded set instead of re-capturing it:
once some messages are trashed they are no longer in the Inbox, so a
re-capture after a mid-trash kill would record the wrong set. Checkpoints
written before Round 4 have no `was_inbox`; listing from one captures it
fresh, which is still correct as long as nothing was trashed yet.

## Rollback & the 30-day deadline

- **Deadline is per chunk, not per run.** Gmail auto-deletes a message
  from Trash 30 days after *that message was trashed*, then it is gone
  permanently (no Workspace-admin restore for a personal account). A pile
  trashed over several days has staggered deadlines — diary **trash date
  + 30 days per chunk** (the manifest's `created_utc` is the trash date
  for its run) and finish any rollback before the earliest deadline.
- **INBOX round-trip: handled in code (Round 4), still to be confirmed on
  the first run.** Convergent third-party evidence (5-to-1) says trashing
  strips the `INBOX` label and untrashing does **not** restore it — the
  message lands in All Mail, invisible in the Inbox. Google's own docs
  are silent on the exact label side effects, so this is not official.
  The script now implements the fix: the manifest records a `was_inbox`
  set (captured before trashing, see "Run states & resume"), and
  `--rollback` removes `TRASH` only for the IDs still in Trash (see the
  intersection procedure below) and re-adds `INBOX` only
  for the IDs in that set — never blindly, or it would resurrect mail
  that was already archived before trashing. The first run still has to
  settle two sub-questions empirically (see step 7 of "First real run"
  below): whether `batchModify` add-TRASH-only strips `INBOX` (vs.
  `messages.trash`), and whether the `CATEGORY_PROMOTIONS` label survives
  trashing (it affects the verify count). The combined rollback shape
  (remove `TRASH` + add `INBOX` in one call) is inferred valid, not
  documented — test it on the first run before relying on it.
- **Old manifests have no `was_inbox`.** A manifest written before the
  Round 4 fix records only the IDs, so `--rollback` on it removes `TRASH`
  and restores messages to All Mail only, not to the Inbox. Same for a
  resumed pre–Round 4 checkpoint that was killed mid-trash: the
  `was_inbox` captured on resume may be incomplete for IDs already
  trashed, and those restore to All Mail only.
- Rollback procedure (implemented in code, Round 5): re-list Trash for
  the window (`in:trash <manifest query>`, 500/page), intersect with
  the manifest, and only untrash IDs present in **both** sets. Then
  classify the missing IDs with one extra `in:anywhere` list pass:
  still-exists (already restored, archived, or never trashed — left
  exactly as they are) vs permanently deleted. The `was_inbox` split
  is applied **after** the intersection, to the survivors only — a
  `was_inbox` ID that is no longer in Trash never gets `INBOX`
  re-added, so a message the user restored and then archived is not
  resurrected into the Inbox.
- **Rollback report (always printed, and written to
  `<manifest>-rollback-report-<timestamp>.json` next to the manifest,
  with the ID lists):** four numbers — restored to Inbox, restored to
  All Mail, already out of Trash (left alone), permanently deleted
  (unrecoverable) — plus any failed chunks. **Gating (Round 6):** it
  prints **"Rollback complete." only when no chunk failed AND no
  message was permanently deleted.** Otherwise it prints a single
  **"Rollback INCOMPLETE"** verdict followed by a reason naming which
  shortfall(s) occurred, e.g. `Rollback INCOMPLETE — 1000 message(s)
  in 1 chunk(s) could not be restored (re-run --rollback to retry);
  2 message(s) permanently deleted (unrecoverable via Gmail).` A
  permanently deleted message is an irreversible loss, so it blocks
  "complete" even when the run itself finished; a failed chunk is
  retryable by re-running `--rollback`. There is no third headline
  ("complete with losses" or similar). Messages already out of Trash
  do **not** block "complete" — they are out of Trash, the desired end
  state, and rollback left them alone. **Warning line:** when
  `already_out_of_trash > 0` the report also prints that those
  messages were left exactly as they are, and that if the original
  trash run was interrupted before it finished, some may never have
  been trashed at all — check that run's checkpoint state before
  assuming the manifest is a complete record of what was trashed.
  **Exit code:** `main()` returns **1** for an incomplete rollback
  (0 when complete), so scripts can gate on the verdict. Re-running
  `--rollback` retries the survivors in the failed chunks (the Trash
  re-list finds them again).
- **A chunk can still 404 even with the intersection.** The race window
  is small but real: a message purged between the Trash list pass and
  its `batchModify` (or one dead ID poisoning a batch — `batchModify`
  returns an empty body with no per-message results, so the culprit
  cannot be identified from the error) fails that chunk with 404 or
  `FAILED_PRECONDITION`. Neither is retryable. The chunk is recorded
  in the report, the run continues with the remaining chunks, and the
  IDs are **not** retried as a batch. Opt-in salvage:
  `--rollback-salvage` retries a failed chunk one message at a time
  via `messages.modify` (5 units each), capped at 1,000 messages per
  run, so a poisoned run cannot blow the quota budget.
- **Permanently deleted means unrecoverable via Gmail for a personal
  account.** A message past the 30-day Trash window, deleted forever,
  or caught by "Empty Trash now" cannot be restored — there is no
  admin-console restore (that is a Google Workspace feature, these are
  personal mailboxes) and no recovery tool for it. The report says so
  plainly; the only practical step is asking the sender for a re-send
  where that is possible.

## Safety

- Scope is `gmail.modify` **only**. It can read, label, archive and trash.
  It **cannot** permanently delete — that needs the `mail.google.com`
  scope, which this script never requests and never calls
  (`messages.delete` / `batchDelete` are not in the code at all).
- Default run is **list-only**. You must pass `--yes` to trash anything.
- One date window per run (`w1`–`w4`), with the 20 excluded
  financial/collector/bureau sender domains baked in (see
  `PROGRESS-2026-12-03.md`). Already-trashed messages don't reappear in
  search, so re-runs are idempotent.
- Quota: ~19,000 messages ≈ 38 list pages (190 units) + 20 batchModify
  calls (1,000 units) + the `was_inbox` capture pass (~38 more list pages,
  ~190 units) ≈ **1,380 units — ~23% of one minute's 6,000-unit
  per-user budget**. A rollback costs two more list passes of the same
  size (Trash intersection + `in:anywhere` classification, ~190 units
  each, ~380 total) plus one `batchModify` per chunk per group; errors
  429 / 5xx / 403 `userRateLimitExceeded` back off exponentially with
  jitter (up to 8 tries); other 4xx fail loudly — except a 404 /
  `FAILED_PRECONDITION` on a rollback chunk, which is recorded and
  skipped instead of aborting the run (see "Rollback & the 30-day
  deadline").

## OAuth setup (one time, budget 30 min, expect ~15) — the user's only step

**Round 4 correction (Dec 7): Personal mode is now in Google's official
docs** (Google Cloud help, "Get started with the Google Auth Platform",
support.google.com/cloud/answer/15544987, crawled Dec 7, 2026) — the
Round 3 "unverified shortcut, try if offered" wording is outdated. The
primary route for the **personal** mailbox is now Personal mode.

**Personal mode (primary route, for the personal mailbox):**
1. Sign in to the console as the **personal** account (the account that
   will authorize). Go to the Personal mode onboarding page:
   `console.cloud.google.com/auth/overview/personal`.
2. Select or create a Personal mode project. A new project (default name
   `personal-mode-app`) is created automatically when you continue.
3. Application type: choose **Desktop app**. (Web application is for
   server apps with authorized redirect URIs — wrong for a local Python
   script. Desktop app uses a loopback redirect; the script's
   `InstalledAppFlow.run_local_server(port=0)` matches it. No redirect
   URIs to configure.)
4. Leave the **"Use this client for an AI-powered agent"** checkbox
   **unchecked** — it is for agent/MCP clients, not this script.
5. Accept the Terms of Service → **Continue**.
6. In the **OAuth client created** dialog, click **Download JSON**
   immediately. The full client secret is **not visible or downloadable
   again after the dialog is closed** (official doc). Save as
   `client_secret.json` next to the script and lock it down
   immediately — Windows has no `chmod`, use `icacls` (Round 10,
   Y1):

   ```powershell
   icacls .\client_secret.json /inheritance:r
   icacls .\client_secret.json /grant:r "$env:USERNAME:(R)"
   icacls .\client_secret.json
   # PASS: bare listing shows only the user (R), no (I) inherited markers.
   ```

   Never commit or paste it. If lost, you must reset the secret or
   create a new client. Note: `(R)` is read-only — later rotation
   of `client_secret.json` needs a re-grant first (`/grant:r` with
   `(M)`), same as the KTTF token-file note.
7. Enable the Gmail API: the onboarding page may auto-enable APIs for
   tool-linked flows; arriving directly, expect to enable it manually via
   **APIs & Services → Library → Gmail API → Enable**. (Whether direct
   arrival auto-enables Gmail is not stated in the doc — check on the
   day; enabling it manually takes 30 seconds if needed.)

   **Verify the Gmail API is actually enabled (Round 10, Y3) —
   before the first run, not after it fails:**
   1. In the Cloud Console, go to **APIs & Services → Enabled APIs
      & services** → search **"Gmail API"**. **Pass:** it is listed
      with status **Enabled**. (Console path:
      `console.cloud.google.com/apis/dashboard` with the right
      project selected.)
   2. **Error signature if it is not enabled** (what the step-4 dry
      run would show): `PERMISSION_DENIED: Gmail API has not been
      used in project <id> before or it is disabled` — if the dry
      run returns this, go back and enable the API, then re-run the
      dry run. The dry run is the functional backstop, but the
      console check above is the verification that happens *before*
      the first run, which is what this gap asked for.
8. First run opens a browser: pick the personal account, allow **only**
   `gmail.modify`. A `token-personal.json` is saved and refreshes silently
   afterwards.

**What Personal mode guarantees (official doc):** only the Google Account
that created the app can sign in/authorize (any other account gets a
`client_user_mismatch` error, even project Owners/Editors); no OAuth app
verification; **not subject to the user cap or the 7-day test-user token
expiry**; **no unverified-app screen**. One-time choice: a Personal
project can never become External/Internal, and vice versa.

**Two-mailbox warning:** a Personal-mode project is tied to exactly one
Google account, so the **work mailbox cannot use the same project/client**
— it needs its own Personal-mode project created while signed in as the
work account (a separate `client_secret.json` — the script takes
`--credentials`, so this works), or the External + Production path below.

**Fallback: External + Production** (needed if a second mailbox can't get
its own Personal project, or as the work-mailbox route):
1. console.cloud.google.com → new project → Library → enable Gmail API.
2. Google Auth Platform → **Branding**: app name, user support email
   (your Gmail).
3. **Audience**: External. **Data Access**: add only
   `https://www.googleapis.com/auth/gmail.modify` — never
   `mail.google.com`.
4. **Audience → Publish app** (In production) **BEFORE the first
   consent**. Publish can be greyed out until the Branding page is
   complete; 2026 guides report the console may demand a homepage,
   privacy-policy link, and authorized domain — budget 10–20 min for
   this snag. Personal mode avoids it entirely.
5. **Clients → Create Client → Desktop app** → Download JSON as
   `client_secret.json`.
6. First consent: click through the unverified-app warning (**Advanced →
   Go to [app name]**) once per mailbox.
7. **If you consented while in Testing, re-consent after publishing.**
   Tokens minted in Testing keep their 7-day expiry even after you
   publish — delete `token-<account>.json` and re-authenticate. The 7-day
   rule applies because `gmail.modify` is beyond the openid/email/profile
   exemption.

**Verification / CASA:** personal-use apps with **fewer than 100 users**
do not need verification — users click through the unverified-app warning.
The 100-user cap applies to unverified apps. CASA is a step *inside*
verification for restricted scopes, not a standalone gate to publishing;
it becomes relevant only if the app ever goes public or past 100 users.
So for 1–2 users: **no verification, no CASA, no fee** — publish and click
through the warning.

**No-Cloud-project alternative:** the Gmail web UI can clear the pile
with no setup at all — search the P5 query, tick Select, **"Select all
conversations that match this search"**, Delete. Same 30-day Trash
safety. Downsides vs this script: no manifest/rollback list, no
checkpointing, and the exclusions must be typed into the search box by
hand. For a one-off, it is arguably the simplest choice.

## Install (laptop)

**Python version gate (Round 10, Y7) — before the install:**

```powershell
python --version
# PASS: 3.12.x (same pin as KTTF step 0 and MobileMCP step 0).
# If python is not on PATH, use the Windows launcher fallback:
py -3.12 --version
```

**Pinned install** (versions are the ones the VM test suite ran
against):

```powershell
pip install google-api-python-client==2.203.0 google-auth-oauthlib==1.5.0 google-auth-httplib2==0.4.4
```

(The three packages pull `google-auth==2.63.3`,
`httplib2==0.32.1`, `oauthlib==4.0.1`, `requests-oauthlib==2.0.0`,
`google-api-core==2.45.0` as dependencies — pinning the three
top-level packages is sufficient; the full freeze is in the VM
`.venv-test` if a future round needs it.) **Pass criterion:**
install exits 0 and `python -c "import googleapiclient;
print(googleapiclient.__version__)"` prints a version.

## Round 7 — Session 5 deploy plan: watch window, rollback, programme order (Dec 7, 2026; research §4)

Source: Round 7 deep-research report §4.4, §4.5, §4.7–§4.8, §6.
The full dependency matrix and session order live in the KTTF
`AUTH.md` ("Round 7 — Session 1 deploy plan", the central deploy
doc); this section is this build's own session plan. The 10-step
first-run procedure below ("First real run") is kept intact — this
section names the watch window and the rollback for the session and
adds the per-chunk deadline record; it does not rewrite the gates.

### ROLLBACK — read before starting (one line)

> Untrash from the chunk manifest — `python gmail_fastpath.py
> --rollback --manifest <manifest file>` (or `batchModify` with
> `removeLabelIds: ['TRASH']`, `addLabelIds: ['INBOX']` per ID, or
> `users.messages.untrash` per ID) — **never `delete` /
> `batchDelete`** (permanent, bypasses the 30-day safety net).

Rollback time: minutes per chunk (one `batchModify` per 1,000 IDs);
verify + reconcile 10–20 min. State left afterwards: mail restored
to the inbox; the manifest stays as the record of what was trashed
and untrashed. Rollback re-lists Trash for the manifest's query and
intersects with the manifest — only IDs still in Trash are
untrashed; `INBOX` is re-added only for IDs in the manifest's
`was_inbox` set. If the manifest is lost, reconstruct from Gmail
(`in:trash` + the chunk's exact query + date window, cross-checked
against the script log and any saved dry-run output) — 30–60 min —
and untrash the narrower certain subset first if the reconstruction
is uncertain. Over-untrashing from Trash is harmless (it just
returns mail to the inbox); under-untrashing leaves mail at risk of
the 30-day purge. **A 429 / rate-limit trip mid-chunk is a hard stop
for that attempt:** stop immediately, record exactly which chunks
completed (manifests are the record), no retry loop, no switching
endpoints — resume in a fresh attempt.

### Smoke → soak → promote (Session 5)

Same three gates as every build: **smoke** → **soak / watch window**
→ **promote**. **Any smoke failure is ROLLBACK, not "give it five
more minutes"** — criteria decided before the deploy, not during
the incident. **Working means:** the smallest chunk was trashed by
manifest, every ID in the manifest is findable in Trash, the inbox
count dropped by exactly that many, and the next chunk has a written
30-day deadline.

- **Smoke = gates 1–8 of the 10-step first-run table below, green
  on chunk 1.** The gates, in order: (1) OAuth ready — Cloud app in
  Production (or Personal mode, per "OAuth setup" above), consent
  completed, token fresh (not a 7-day Testing token); (2) list-only
  dry run — count returned, **zero** messages modified; (3)
  manifest written + backed up to a second location **before** any
  trash call (no backup = no run); (4) strict gating re-checked —
  zero IDs fail the gate (a failing ID is removed; the chunk
  shrinks, it does not proceed with a bad ID in it); (5) smallest
  chunk first — first chunk only, never the whole ~19k pile, one
  `batchModify` per 1,000 IDs at most; (6) trash confirmed in Gmail
  — every spot-checked ID (5 from the manifest) is in Trash, Trash
  count increased by the chunk size; (7) inbox count dropped by
  exactly the chunk size (a mismatch means some IDs did not move —
  stop and reconcile before the next chunk; do not force sticky IDs
  with `delete`); (8) no rate-limit trip in the script log. If
  consent fails at gate 1, stop — OAuth prep blocks only itself.
- **Watch window — next-day re-verification (gate 10), named.**
  Pause after chunk 1. The next day, re-open the manifest and
  re-verify gate 6 for the same chunk: chunk 1 still fully in Trash,
  no surprises. **Ends with SHIP** (continue chunk-by-chunk) only
  then; **triggers rollback** (the one-liner above) if chunk 1 is
  not fully in Trash, the inbox count is wrong, or the wrong IDs
  were trashed. Each later chunk repeats gates 3–9 with its own
  manifest and its own 30-day deadline.
- **Promote:** continue chunk-by-chunk (one window per run,
  `w1` → `w4`), each chunk with its own manifest and deadline.

### Per-chunk 30-day Trash clock (gate 9 — write it down per chunk)

The clock starts **only when a message is moved to Trash** — at the
`batchModify` call that adds the `TRASH` label, not before. **OAuth
prep and list-only dry runs start no clock** (`messages.list` is a
read-only GET; obtaining a token writes no mailbox state), which is
why Gmail runs last: no chunk's window is consumed while Sessions
1–4 are still being debugged. After 30 days a trashed message is
permanently deleted from Trash and cannot be restored by the user
(the extra 25-day admin restore window is a Workspace-admin tool,
not a personal-Gmail tool — do not plan on it). Record per chunk,
at gate 9:

| Chunk ID | Manifest path | Trash date | Hard rollback deadline (trash date + 30 days) |
|---|---|---|---|
| e.g. `w1-personal` | `manifest-w1-personal-<timestamp>.json` | (date of the trash run) | (trash date + 30 days) |

Clocks are per-chunk, not global: chunk 1 trashed on day X must be
verified/rolled back by X+30; chunk 2 trashed on day Y has until
Y+30. A delay between chunks shortens no later chunk's window — and
extends no earlier one's. Keep each manifest for 30 days from its
`created_utc`.

### Session split and order (programme-wide, Round 7 §6)

Five short sessions, ~4.5–7 hours total, after the Dec 8 deadlines
(GitLab → Leapros I-9 → Zer0Qing uninstall). **No reboot, no deploys
on Dec 8 at all.** Session 1 KTTF auth → Session 2 MobileMCP
no-reboot (Steps 0–8) → Session 3 reboot test alone (its own
session, nothing else in it) → Session 4 guardian shadow →
**Session 5 Gmail first run**. **Never merge the reboot test into
another session.** The only safe merge is Sessions 1+2, and only
after Session 1 is verified, not during it. Gmail OAuth prep may
run in parallel as step 0 — it is free (no clock, no shared files,
services, or credentials with the other three builds).

### Dependency matrix (condensed, Round 7 §4.5)

The only hard coupling in the whole programme is the shared
`server.py` between KTTF auth and guardian wiring (see KTTF
`AUTH.md` for the full matrix). For this build: nothing else blocks
Gmail, and Gmail blocks nothing else. A KTTF, guardian, or MobileMCP
failure **doesn't block** the Gmail first run, and a Gmail OAuth
failure **blocks only itself**. That independence is exactly why
Gmail runs last — the order protects the Trash clock, not because
Gmail depends on the other builds.

## Laptop gate — mandatory before the first real run (Round 7)

**Hard rule: do NOT run a real trash, rollback, or any Gmail-mutating
run until all four checks below pass.** The pre-fix `rollback()`
untrashed every manifest ID, including IDs that were never in Trash —
that is the exact failure the intersection was built to prevent.

Run this **on the laptop, in PowerShell, from the extracted folder**
containing `gmail_fastpath.py` and `test_gmail_fastpath.py`, before any
real Gmail run. All four checks must pass. If any fails, stop — see
"If the fix is absent" below.

**Step 0 — Get into the right folder.** `cd` to the folder you
extracted the zip into (not an older folder from a previous download).
Confirm the files are there:

```powershell
Get-ChildItem .\gmail_fastpath.py, .\test_gmail_fastpath.py
```

### (a) Grep markers proving the fix is present

```powershell
Select-String -Path .\gmail_fastpath.py -Pattern 'list_trash_ids_for_manifest','list_anywhere_ids','_is_not_found_error','rollback-salvage'
```

**Expected:** four hits, at approximately lines 450, 466, 479, and 749
respectively (line numbers are corroboration, not the gate — if the
markers are present at slightly different lines after a later edit,
that still passes; if a marker is absent, that fails).

Then confirm the intersection is actually *used* in `rollback()`, not
merely defined:

```powershell
Select-String -Path .\gmail_fastpath.py -Pattern 'def rollback' -Context 0,15
(Get-Content .\gmail_fastpath.py)[585..593]
```

**Expected:** `rollback()` calls `list_trash_ids_for_manifest` (and/or
`list_anywhere_ids`), intersects that set with the manifest IDs at
lines ~586–594, and only then splits the result into `was_inbox` /
not-inbox. Optional corroboration: `python gmail_fastpath.py --help`
should list `--rollback-salvage`, and
`python gmail_fastpath.py --version` should print
`gmail_fastpath.py 2026-12-07-r7 (rollback-intersection: yes; gating: round-6)`.

**What a missing fix looks like:** `Select-String` returns no output
(or only some markers) for the four patterns, and `rollback()`
iterates manifest IDs directly with no call to
`list_trash_ids_for_manifest`. That is the pre-Round-5 code. **Stop.**

### (b) Run the test suite on the laptop

```powershell
python -m unittest test_gmail_fastpath -v
```

(If `python` is not on PATH on the laptop, use the Windows launcher
fallback `py -3.12 -m unittest test_gmail_fastpath -v`.)

**Expected output:**

```
Ran 38 tests in <time>s

OK
```

with each of the 38 tests listed as `... ok` under `-v`. **Expect 38,
not 30.** **Do not use the Round 6 figure of 30 tests** — 30 was the
Round 5 count; Round 6 added 7 gating tests (30 → 37); Round 7 adds 1
`--version` test (37 → 38).

| Result | Meaning | Action |
|---|---|---|
| **38 tests, OK** | Current shipped copy (Round 5 fix + Round 6 gating + Round 7 version) | Pass — proceed to (c) |
| 37 tests, OK | Round 6 copy: fix + gating present, version flag missing | **Stop.** Re-download and re-extract (see below); do not run a real trash on a known-stale copy |
| 30 tests, OK | Round 5 copy: fix present, Round 6 gating missing | **Stop.** Re-download and re-extract; do not run a real trash on a known-stale copy |
| < 30 tests, or any `FAIL`/`ERROR` | Pre-fix copy, broken copy, or wrong folder / missing dependency | **Stop.** Re-download and re-extract; if it persists, escalate — do not hand-edit the laptop copy |
| > 38 tests | Laptop copy is newer than the VM, or a different test file | **Stop.** See "VM wins" below — VM is source of truth; reconcile before any run |
| `ModuleNotFoundError` / `python` not found | Wrong folder, or Python not installed / not on PATH | `cd` to the extracted folder and retry; if Python is missing, fix the install — do not run the script |

A passing suite is necessary but not sufficient on its own: the tests
prove the *test file's* expectations, so (a) and (c) must also pass — a
stale test file paired with a stale script could pass together while
both are old.

### (c) SHA-256 match against the published reference hash

```powershell
(Get-Content .\gmail_fastpath.py).Count
(Get-Item .\gmail_fastpath.py).Length
Get-FileHash .\gmail_fastpath.py -Algorithm SHA256 | Format-List
```

**Expected:** line count **844**. Compare the full 64-character hash,
case-insensitively, against the reference hash below — a partial match
is a mismatch.

**Reference hashes (VM copy, `2026-12-07-r7`, recorded 2026-12-08 —
this README is the record outside the zip; the same hashes are in
`CHECKSUMS.txt` inside the folder/zip):**

| File | SHA-256 |
|---|---|
| `gmail_fastpath.py` | `e0e3fdcd3028d43c5c32774ca8f591d7dd162379d81bf06799bab644256002e3` |
| `test_gmail_fastpath.py` | `846c0f88780303cd75f72d94777d3a4bcf0f7d9fd8cd6381586280c9fab5dc43` |

Regenerate these hashes after every edit — the hashes above must match
the final shipped files. A stale hash is worse than none, so the
re-upload step is "bump version, regenerate hashes, upload new
version" as one atomic action.

**Line-ending caveat:** size and hash are byte-exact. If the markers
are present and 38 tests pass but the hash mismatches, suspect a
CRLF/LF conversion during extraction or editing, not a missing fix —
re-extract into a fresh folder and re-check; do not hand-edit the file
to force a match. If the mismatch persists after a fresh extract,
escalate.

### (d) Zip-hash record + contents check (Round 10, Y8)

Run on the downloaded zip **before** extracting:

```powershell
Get-FileHash .\gmail-fastpath-r7.zip -Algorithm SHA256 | Format-List
# RECORD the 64-character hash in the session note (it is a record for later
# comparison of this same file, not a gate against a VM value — see below).
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = [System.IO.Compression.ZipFile]::OpenRead((Resolve-Path .\gmail-fastpath-r7.zip))
$zip.Entries | Select-Object -ExpandProperty FullName
$zip.Dispose()
# PASS: exactly gmail_fastpath.py, test_gmail_fastpath.py, README.md, CHECKSUMS.txt —
# and NOT client_secret.json or token-*.json.
```

**Pass criterion for the contents check:** the four expected
files, no secrets. The gate (a)–(c) on the extracted files
remains the actual pass/fail; the zip check catches a stale
`CHECKSUMS.txt`/README inside the zip before extraction.

**The rule (restated, because it is the point):** the zip hash is
a **record, not a gate**. Zip bytes depend on the tool and
timestamps, so a laptop-built zip will not byte-match a VM-built
zip even from identical files. Never compare a laptop zip hash
against a VM value; compare a laptop zip hash only against the
same file recorded earlier.

**Exact zip-build commands (allowlist — cannot accidentally
include secrets):**

```bash
# VM (bash):
cd ~/workspace/gmail-cleanup/fast-path
zip -r gmail-fastpath-r7.zip gmail_fastpath.py test_gmail_fastpath.py README.md CHECKSUMS.txt
```

```powershell
# Laptop (PowerShell, only if a zip must ever be rebuilt there):
Compress-Archive -Path .\gmail_fastpath.py, .\test_gmail_fastpath.py, .\README.md, .\CHECKSUMS.txt `
    -DestinationPath .\gmail-fastpath-r7.zip
# NEVER include client_secret.json or token-*.json in a zip.
```

### If the fix is absent on the laptop

1. **Hard rule: do NOT run a real trash, rollback, or any
   Gmail-mutating run until the fix is confirmed present.**
2. **Re-download the same Drive link.** The distribution is one Drive
   file updated via right-click → File information → Manage versions →
   Upload new version, which keeps the same file ID so the old share
   link automatically opens the new version. Do **not** upload a new
   separate file or use a different link — that creates a second copy.
3. **Extract into a fresh, empty folder — do not extract over the old
   folder.** Extraction does not delete files already on the laptop, so
   extracting over the old folder (or declining an overwrite prompt, or
   extracting to a different folder and then running the old folder's
   copy) can leave the stale file in place. Safest: rename the old
   folder (e.g. `gmail-fastpath-OLD-2026-12-07`), extract the fresh zip
   into a new empty folder, then re-run (a)–(c) from the new folder.
4. **Verify again, in full.** All four checks, not just the grep. A
   single passing grep after a re-extract is not enough.
5. **If the fix is still absent after a fresh download and fresh
   extract**, the zip on Drive is itself stale — stop and escalate to
   the coordinator. Do not fix it by hand-editing the laptop copy: that
   creates a laptop-only divergent copy (see "VM wins" below) and the
   next re-download would silently overwrite it.

Only after (a) markers present, (b) 38 tests OK, (c) hash matches, and
(d) zip contents check may the ≤50-message first real run below proceed.

### VM wins — which copy is the source of truth

**The VM copy is always the source of truth; laptop edits are never
authoritative.** If the laptop copy is newer/different (test count >
38, a newer version string, or a hash mismatch with the markers
present):

1. Stop. Do not run a real Gmail operation from it.
2. Preserve it: rename/copy the laptop file aside (e.g.
   `gmail_fastpath.py.laptop-2026-12-07`) — do not delete it, and do
   not upload it to Drive as a new version.
3. Report the difference to the coordinator (hash, version, test count,
   what changed if known).
4. The VM owner decides whether to adopt the change; if adopted, it is
   applied on the VM, version-bumped, re-hashed, and re-shipped via
   Manage versions as a new version of the same Drive file. The laptop
   then re-downloads and re-verifies under this gate.

Do not rely on Drive version history as the backup for a shipped
version — older Drive versions may be permanently removed after 30
days or once there are 100 newer versions. The VM folder is the backup.

## First real run (do this before touching the ~19k pile)

0. **Laptop gate (mandatory, above):** markers + 38 tests OK + SHA-256
   match + zip-hash record (d). **Do not run a real trash until all four pass.**
1. **Install deps on the laptop:**
   `pip install google-api-python-client==2.203.0 google-auth-oauthlib==1.5.0 google-auth-httplib2==0.4.4` (pinned versions + `python --version` 3.12.x gate — see 'Install' above).
   Confirm the folder contains `gmail_fastpath.py`, `test_gmail_fastpath.py`,
   `README.md`.
2. **Create the Personal-mode project + Desktop client** (OAuth setup
   above, steps 1–6) while signed in as the personal account. Download
   `client_secret.json` into the script folder and lock it down with
   `icacls` (commands in 'OAuth setup' step 6 — Windows has no
   `chmod`). Enable the Gmail API if not auto-enabled, then verify it
   is actually enabled (OAuth setup step 7, Y3) before the first run.
3. **Pick a tight first-run query (target 10–50 messages).** Do **not**
   use `--window w1`–`w4` (each holds ~3,000–6,000). Use `--query` built
   from the script's base plus a narrow date slice, e.g.
   `category:promotions -has:attachment after:2025/11/01 before:2025/11/08`
   plus the 20 `-from:<domain>` exclusions below, copied verbatim from
   `build_query` / `EXCLUDED_DOMAINS` in `gmail_fastpath.py` (Round 8,
   F14 — listed here so a transcription error can't trash an
   excluded-domain message on the first run; do not retype them from
   memory):
   `-from:capitalone.com -from:creditsesame.com -from:moneylion.com
   -from:webull.com -from:sofi.com -from:sofi.org -from:wallethub.com
   -from:viva-finance.com -from:upgrade.com -from:earnin.com
   -from:intuit.com -from:paypal.com -from:bankrate.com
   -from:progleasing.com -from:cash.app -from:perpay.com
   -from:chime.com -from:kikoff.com -from:trueaccord.com
   -from:experian.com`
   Note: `--query` runs use checkpoint tag `custom`
   (`checkpoint-custom-personal.json`); `--force` is needed to redo that
   exact query.
4. **Dry run, list-only (no `--yes`):**
   `python gmail_fastpath.py --query "<query>"`. Record the count.
   **Cross-check:** run the identical search in the Gmail web UI and
   compare counts. If they differ materially, stop — the query is wrong,
   not the script.
5. **Spot-check content AND capture baseline labels.** For ~5 listed IDs,
   call `messages.get(id, format="metadata")` and confirm they are
   promotions and none are from the 20 excluded domains. For the same IDs
   (ideally all ≤50 — cheap at this size), call
   `messages.get(id, format="minimal")` and record each `labelIds` array
   — specifically whether `INBOX` is present. This baseline is what makes
   the rollback test meaningful.

   **Exact runnable commands (Round 10, Y2).** These one-liners reuse
   the same token file and scope as the script (refresh is automatic
   on the API call). Run from the extracted folder, in PowerShell
   (single-quoted string so `$` and `"` pass through literally).
   Replace `<MESSAGE_ID>` with the ID and `token-personal.json` with
   `token-work.json` for the work mailbox:

   ```powershell
   # Label read (steps 5 baseline + 7c verify + 8a rollback check):
   # prints e.g. ['INBOX', 'CATEGORY_PROMOTIONS'] or ['TRASH']
   python -c 'import sys; from google.oauth2.credentials import Credentials; from googleapiclient.discovery import build; c = Credentials.from_authorized_user_file("token-personal.json", ["https://www.googleapis.com/auth/gmail.modify"]); s = build("gmail", "v1", credentials=c); m = s.users().messages().get(userId="me", id=sys.argv[1], format="minimal").execute(); print(m.get("labelIds"))' <MESSAGE_ID>

   # Content spot-check (step 5 — confirm promotion, not an excluded domain):
   # prints [('From', '...'), ('Subject', '...')]
   python -c 'import sys; from google.oauth2.credentials import Credentials; from googleapiclient.discovery import build; c = Credentials.from_authorized_user_file("token-personal.json", ["https://www.googleapis.com/auth/gmail.modify"]); s = build("gmail", "v1", credentials=c); m = s.users().messages().get(userId="me", id=sys.argv[1], format="metadata", metadataHeaders=["Subject", "From"]).execute(); print([(h["name"], h["value"]) for h in m.get("payload", {}).get("headers", [])])' <MESSAGE_ID>
   ```

6. **Trash the small batch:** re-run the same command with `--yes`. A
   manifest is written first — record its filename and `created_utc`
   (rollback deadline = that date + 30 days). Watch the verify output.
7. **Verify the trash (three checks, not one):**
   a. Script verify count (messages now matching `in:trash <query>`) ≈
      listed count. If it is ~0 while the trash visibly worked, suspect
      the category-label question — check `in:trash` alone in the web UI.
   b. Web UI: search `in:trash` + the query — the test messages are there.
   c. Web UI / API: search `in:inbox` + the query — the test messages are
      **not** there; and `messages.get(format="minimal")` on 2–3 IDs
      (Y2 one-liner in step 5) shows `labelIds` containing `TRASH` —
      and note whether `INBOX` is still present or gone. **This read
      settles whether `batchModify` add-TRASH-only strips INBOX.**
8. **Rollback test.** Limitation: the script's `--rollback` restores the
   **whole manifest** (there is no single-message flag), and after a
   `--yes` run the checkpoint is `COMPLETE`, so re-trashing the same set
   afterwards requires `--force`. Two options — do (a), the true
   end-to-end test:
   a. `python gmail_fastpath.py --rollback --manifest <manifest file>`
      (restores all ≤50). Then `messages.get(format="minimal")` on 2–3
      of them (Y2 one-liner in step 5): **pass = `labelIds` contains
      `INBOX` and not `TRASH`;
      fail = `INBOX` absent (message is in All Mail only).** If it fails,
      the rollback code is not the problem to fix first — re-check the
      manifest's `was_inbox` set and the combined remove-`TRASH` +
      add-`INBOX` call shape before scaling.

   **Checkpoint state after rollback (Round 10, Y4):** `rollback()`
   reads the manifest, re-lists Trash, classifies the missing IDs,
   untrashes the survivors, and writes a rollback report JSON next
   to the manifest. **It never touches the checkpoint.** So after a
   rollback: the checkpoint is **still `COMPLETE`**, the manifest
   is unchanged (it stays as the record), and a rollback report
   `<manifest>-rollback-report-<timestamp>.json` exists next to the
   manifest with the four numbers. Verify:

   ```powershell
   Get-Content checkpoint-custom-personal.json | ConvertFrom-Json | Select-Object state, query
   # PASS: state = COMPLETE (unchanged by the rollback — the rollback does not
   # touch the checkpoint). The manifest file is unchanged; the rollback report
   # JSON next to it holds the four numbers (restored to Inbox / to All Mail /
   # already out of Trash / permanently deleted).
   # Re-trashing the same set afterwards requires --force (step 10) — that is
   # the checkpoint doing its job, not a problem.
   ```

   (Checkpoint filename: `checkpoint-custom-personal.json` for a
   `--query` run — the checkpoint tag is `custom`; for a window run
   it is `checkpoint-<window>-<account>.json`.)

   b. Lighter alternative (tests Gmail's behavior, not the script's
      rollback code): in the web UI, open Trash, select one test message,
      **Move to → Inbox**, and confirm it reappears in the Inbox. Useful
      as a cross-check, not a substitute for (a).
9. **Decision gate — only proceed to the full pile if:** counts matched
   in steps 4/7, spot-checks were clean, the trash/verify behaved, and
   the rollback result is understood (either it returned mail to the
   Inbox, or you have consciously accepted All-Mail restore). Then run
   one window per run (`w1` → `w4`), keeping each manifest for 30 days
   from its `created_utc`.

   **Record the decision (Round 10, Y5).** Write a JSON file next
   to the manifest (machine-readable, matching the manifest/report
   JSON style), named `decision-gate-<YYYYMMDD>.json`:

   ```json
   {
     "date": "2026-12-14",
     "manifest": "manifest-custom-personal-20261214-120000.json",
     "chunk": "first-run ≤50, personal",
     "rollback_result": "inbox",
     "decision": "proceed to w1",
     "decider": "Un",
     "notes": "Rollback returned all 50 to the Inbox (step 8a pass). Counts matched in steps 4/7."
   }
   ```

   **Field rules:** `rollback_result` is `inbox` (rollback returned
   mail to the Inbox), `all-mail` (consciously accepted All-Mail
   restore — say why in `notes`), or `failed` (do not proceed).
   `decision` is `proceed to w1`, `stop`, or `re-run first-run`.
   **`decider` is the user (Un)** — the operator records the
   decision, the user makes it. If the gate is ever revisited for
   a larger chunk (F16), the new decision gets a new file; old
   files are never overwritten.
10. **Next-day re-verification (Round 10, Y6 — run the next day,
    before SHIP):**
    ```powershell
    # (a) Web UI: search in:trash + the first-run query — count must equal the manifest count.
    #     (Get the manifest count first:)
    Get-Content manifest-custom-personal-*.json | ConvertFrom-Json | Select-Object count, created_utc
    # (b) Web UI: search in:inbox + the first-run query — count must be ~0
    #     (all test messages still trashed).
    # (c) API spot check on 2-3 manifest IDs (Y2 one-liner) — labelIds must still contain TRASH.
    ```

    **Pass criterion:** chunk 1 still fully in Trash (web-UI
    `in:trash` count = manifest count), inbox count for the query
    ~0, spot-checked IDs still show `TRASH`. **Fail:** chunk 1 not
    fully in Trash, inbox count wrong, or wrong IDs trashed →
    roll back (step 8(a) command), do not SHIP.

    **The trap — do NOT re-verify by re-running the script with the
    same query:** the checkpoint is `COMPLETE`, so the script exits
    immediately as "already complete" with zero API calls, which
    proves nothing. And do **not** use `--force` for a re-verify —
    it deletes the checkpoint. The re-verify is web-UI searches
    plus the `messages.get` one-liner, not a script re-run.

    **After the first run, re-trash if needed:** if you rolled back
    the ≤50 test set and want it trashed again, re-run with
    `--force` (deletes the `COMPLETE` checkpoint and starts that
    query over).

**What a successful first run proves:** OAuth + Personal-mode consent
works; the scope is right; the query matches the intended mail;
`batchModify` trashing, manifest, checkpoint/resume, and verify all work;
the INBOX round-trip behavior **for this account and this code path**; the
rollback path works end to end.
**What it does NOT prove:** quota headroom at 19k (arithmetic says
~1,380 units total — but that is calculation, not a run); long-term
refresh-token survival (Personal mode removes the 7-day expiry, but only
time proves refresh works months later; note the ~6-month unused-token
expiry still applies); anything about the **work** mailbox (separate
consent/project required); or that the INBOX behavior generalizes to other
label combinations.

## Usage

```powershell
# 1. Dry run first — lists and counts, trashes nothing
python gmail_fastpath.py --window w1

# 2. Eyeball the count, then trash that window
python gmail_fastpath.py --window w1 --yes

# 3. Repeat for w2, w3, w4 (one window per run)
python gmail_fastpath.py --window w2 --yes

# Re-running a finished window exits immediately as "already complete"
python gmail_fastpath.py --window w1 --yes

# Start a finished window over from scratch (deletes its checkpoint)
python gmail_fastpath.py --window w1 --yes --force

# Custom query instead of a window (use with care)
python gmail_fastpath.py --query "category:promotions older_than:1y -has:attachment" --yes

# Work mailbox (needs its own OAuth consent first)
python gmail_fastpath.py --window w1 --yes --account work

# Rollback a run within 30 days
python gmail_fastpath.py --rollback --manifest manifest-w1-personal-20261207-120000.json

# Rollback with per-message salvage of any chunk that 404s (opt-in,
# capped at 1,000 messages per run)
python gmail_fastpath.py --rollback --manifest manifest-w1-personal-20261207-120000.json --rollback-salvage
```

## Files

- `gmail_fastpath.py` — the script (stdlib + google-api-python-client).
- `client_secret.json` — **you create this** (Desktop-app OAuth JSON).
- `token-<account>.json` — created on first run (refresh token). Lock
  it down with `icacls` immediately after the first run creates it
  (before the next run) — the script's own
  `os.chmod(token_file, 0o600)` does nothing useful on Windows (it
  only touches the read-only flag, not the ACL), so this step is
  load-bearing, not belt-and-braces:
  ```powershell
  icacls .\token-personal.json /inheritance:r
  icacls .\token-personal.json /grant:r "$env:USERNAME:(F)"
  icacls .\token-personal.json
  # PASS: bare listing shows only the user (F), no (I) inherited markers.
  ```
  (Use `token-work.json` for the work mailbox.)
- `checkpoint-<window>-<account>.json` — run state while listing, and the
  run record afterwards (`LISTING` / `LIST_COMPLETE` / `COMPLETE`).
  A `COMPLETE` checkpoint makes a later run exit as "already complete"
  with zero API calls; `--force` deletes it to start over.
- `manifest-<window>-<account>-<timestamp>.json` — the undo list, keep 30 days.
  Contains `query`, `created_utc`, `count`, `ids`, and `was_inbox` (the IDs
  that were in the Inbox before trashing — rollback re-adds `INBOX` only
  for those). Manifests written before Round 4 have no `was_inbox` key.
- `<manifest>-rollback-report-<timestamp>.json` — written by every
  `--rollback` run next to the manifest: the four report numbers
  (restored to Inbox / to All Mail / already out of Trash /
  permanently deleted), any failed chunks with their IDs, and the
  already-out-of-Trash and permanently-deleted ID lists.
- `test_gmail_fastpath.py` — tests with a fake Gmail service (no network,
  no real Gmail). Run: `python -m unittest test_gmail_fastpath -v`
  (expect `Ran 38 tests` — `OK` for the `2026-12-07-r7` copy).
- `CHECKSUMS.txt` — SHA-256 reference hashes for `gmail_fastpath.py`
  and `test_gmail_fastpath.py` (same hashes as in the "Laptop gate"
  section above; regenerate after every edit).

## Windows (from PROGRESS-2026-12-03.md)

| Window | Query slice | Was left |
|---|---|---|
| w1 | `older_than:1y newer_than:2y` | ~5,045 |
| w2 | `older_than:2y newer_than:3y` | ~4,804 |
| w3 | `older_than:3y newer_than:5y` | ~6,192 |
| w4 | `older_than:5y` | ~2,993 |

Base query for every window: `category:promotions -has:attachment` plus
`-from:<domain>` for all 20 excluded domains. Expected total across all
four windows: ~19,034 messages.

## What changed

### Round 8 — deployment flags, open items (Dec 7, 2026; research §5)

- **F14 — First-run query exclusions now listed in step 3 (fixed).**
  Step 3 above now lists all 20 `-from:<domain>` exclusions verbatim
  from `EXCLUDED_DOMAINS` in `gmail_fastpath.py`, so the operator no
  longer has to open the script to copy them exactly.
- **F15 — Two sub-questions remain empirical, not documented (open).**
  Whether `batchModify` add-TRASH-only strips `INBOX` (vs
  `messages.trash`), and whether `CATEGORY_PROMOTIONS` survives
  trashing. Step 7 of the first run is designed to settle them — the
  three-check verification there is the test, not a formality. (Round
  10, Y2: the exact `messages.get` one-liners for those checks are now
  in step 5, referenced from step 7(c) — the empirical questions
  themselves are still settled by the run, not by the docs.) If the
  answers differ from the script's assumptions, the verify/rollback
  logic needs a follow-up, not a mid-run patch.
- **F16 — Rollback restores the whole manifest (open, by design).**
  There is no single-message rollback flag; the rollback test in step
  8 is all-or-nothing by design. Acceptable for the ≤50 test set —
  record the decision at the gate (step 9) if it is ever revisited
  for a larger chunk. (Round 10, Y5: the decision-gate record format
  is now specified in step 9 — `decision-gate-<YYYYMMDD>.json`,
  decider is the user.)
- **F17 — Long-term token survival unproven (open).** Personal mode
  removes the 7-day expiry, but only time proves refresh works months
  later; the ~6-month unused-token expiry still applies. Quota
  headroom at 19k is arithmetic (~1,380 units, ~23% of one minute's
  6,000-unit budget), not a run — the first chunk is the first real
  evidence for either.

### Round 7 — 2026-12-07 (deep-research round 7, report §3)

- **Shipped-file verification: `__version__` + `--version` + reference
  hashes + laptop gate (report §3).** The Round 5 report described
  pre-fix code and the README changelog described post-fix code — a
  temporal artefact, not a real divergence: the VM file already
  contained the rollback intersection fix, but the laptop copy was
  unproven and no published reference hash existed. Now:
  `gmail_fastpath.py` carries `__version__ = "2026-12-07-r7"` (bump on
  every shipped change — it is the single source of truth; the README
  quotes it verbatim, never a different number) and a `--version` flag
  (argparse `action="version"`) printing
  `gmail_fastpath.py 2026-12-07-r7 (rollback-intersection: yes; gating:
  round-6)` — the feature flags are the point, not just the number. No
  `--self-test` flag was added (deferred by the report — it duplicates
  `unittest` and adds risk). SHA-256 reference hashes for
  `gmail_fastpath.py` and `test_gmail_fastpath.py` are published in the
  "Laptop gate" section above and in `CHECKSUMS.txt` (the README is the
  record outside the zip; regenerate the hashes after every edit). The
  laptop gate is now a mandatory pre-run gate in the first-run
  procedure: (a) four `Select-String` markers + intersection actually
  used in `rollback()` (lines ~586–594), (b) test suite on the laptop,
  (c) SHA-256 match — **do not run a real trash until all three
  pass**. "What to do if the fix is absent": re-download the same Drive
  link, extract into a fresh empty folder (never over the old folder),
  re-verify in full; if still absent, stop and escalate — do not
  hand-edit the laptop copy. Line-ending caveat: markers present +
  tests passing + hash mismatch = suspect CRLF/LF conversion;
  re-extract into a fresh folder. **Stale-count correction:** the
  Round 6 figure of "expect 30 tests" is stale — 30 was the Round 5
  count; Round 6 added 7 gating tests (30 → 37); Round 7 adds 1
  version test (37 → 38). The Round 6 report's original §4.4 text was
  **not** rewritten (historical record). **VM wins:** the VM copy is
  always the source of truth; laptop edits are never authoritative —
  if the laptop copy is newer/different, stop, preserve it aside, and
  report the difference. Tests: 37 → 38 (new `VersionTests`:
  `--version` prints the version string and both feature flags, exit
  code 0).

### Round 6 — 2026-12-07 (deep-research round 6, report §1)

- **"Rollback complete." gating corrected (report §1).** The old rule
  withheld "complete" for a retryable chunk failure while granting it
  for an irreversible loss — backwards. Now `rollback()` prints
  "Rollback complete." **only when `failed_chunks` is empty AND
  `permanently_deleted == 0`**; otherwise it prints a single
  "Rollback INCOMPLETE" verdict with a reason naming which shortfall(s)
  occurred (failed-chunk retry reason and/or permanently-deleted
  reason). `already_out_of_trash` does **not** block "complete" —
  those messages are out of Trash, the desired end state. No third
  headline ("complete with losses") was added. The report dict gains a
  `"complete"` boolean, and `main()` now returns **1** for an
  incomplete `--rollback` (0 when complete), matching the rsync /
  restic / Terraform convention of encoding partial success in the
  exit code. **Warning line (no fifth number):** when
  `already_out_of_trash > 0` the report prints that those messages
  were left exactly as they are, and that if the original trash run
  was interrupted before it finished, some may never have been trashed
  at all — check that run's checkpoint state before assuming the
  manifest is a complete record of what was trashed. No per-ID
  "never trashed" computation was added (the API cannot distinguish
  it). Trash shape, the COMPLETE run-state guard, atomic checkpoints,
  and the Round 5 intersection logic are untouched. Tests: 30 → 37
  (new `RollbackGatingTests`: permanently deleted only → INCOMPLETE,
  failed chunk only → INCOMPLETE with retry reason, both shortfalls →
  INCOMPLETE with both reasons, clean run → "complete" + exit 0,
  incomplete rollback → `main()` returns 1, warning line present when
  `already_out_of_trash > 0` and absent when 0; plus the
  four-number-report test updated to expect INCOMPLETE for its
  permanently deleted messages).

### Round 5 — 2026-12-07 (deep-research round 5, report §1)

- **Rollback intersection fix (report §1, MUST-FIX).** `rollback()` used
  to untrash every manifest ID with no check it was still in Trash, so
  one permanently-deleted ID could 404 a whole 1,000-ID chunk and abort
  the entire rollback mid-run (traceback, no report, half-restored
  mailbox) — and a `was_inbox` ID the user had restored and then
  archived would get `INBOX` re-added against their intent. Now:
  rollback re-lists Trash for the manifest's query
  (`list_trash_ids_for_manifest`, `in:trash <query>`, 500/page) and
  only untrashes the intersection; missing IDs are classified with one
  extra `in:anywhere` list pass (still-exists — left alone — vs
  permanently deleted); the `was_inbox` split is applied after the
  intersection, to survivors only, with the same semantics as before
  (old manifests with no `was_inbox` still restore to All Mail only).
  A chunk that 404s or reports `FAILED_PRECONDITION` (the race window
  between the Trash list and the `batchModify`) is recorded and skipped
  — the remaining chunks still run, and the run never aborts. Opt-in
  `--rollback-salvage` retries a failed chunk one message at a time
  (`messages.modify`, capped at 1,000 messages per run). The report
  always prints four numbers (restored to Inbox, restored to All Mail,
  already out of Trash, permanently deleted) plus failed chunks, and
  writes the same report with the ID lists to a JSON file next to the
  manifest; it prints "Rollback complete." only when no chunk failed,
  otherwise "Rollback INCOMPLETE". Permanently deleted messages are
  unrecoverable via Gmail for a personal account — no admin-console
  restore, no recovery tool. Trash keeps its explicit shape
  (`addLabelIds: ["TRASH"], removeLabelIds: ["INBOX"]`); the COMPLETE
  run-state guard and atomic checkpoints are untouched. Tests: 21 → 30
  (new `RollbackIntersectionTests`: missing IDs skipped, four-number
  report, `was_inbox` split after intersection, 404 chunk non-fatal,
  `FAILED_PRECONDITION` non-fatal, salvage, salvage cap, untrash-alone
  does not restore INBOX; plus a fake `in:anywhere` test).

### Round 4 — 2026-12-07 (deep-research round 4, report §3)

- **INBOX rollback fix (report §3.2).** Rollback as written was incomplete
  as a true undo: the manifest recorded no pre-trash label state, and
  convergent third-party evidence (5-to-1) says trashing strips `INBOX`
  and untrashing does **not** restore it. The manifest now records a
  `was_inbox` set, captured by a second cheap list pass (same query with
  `in:inbox` added, intersected with the listed IDs — 5 units/page) at
  the end of listing and stored in the checkpoint so a resume reuses it
  instead of re-capturing after some messages are already trashed.
  `--rollback` removes `TRASH` for every ID and re-adds `INBOX` only for
  the IDs in `was_inbox` (one `batchModify` call per chunk per group).
  Trash now also explicitly removes `INBOX` in the same call
  (`addLabelIds: ["TRASH"], removeLabelIds: ["INBOX"]`) instead of
  relying on Gmail to strip it server-side. Manifests written before this
  fix have no `was_inbox` — rollback on those restores to All Mail only.
  Tests: 15 → 21 (new `RollbackInboxTests`: restore-only-for-had-it,
  never-add-for-archived, old-manifest All-Mail default, capture-must-
  precede-trash; plus a fake `in:inbox` test and a
  LIST_COMPLETE-without-`was_inbox` capture test).
- **OAuth: Personal mode is now the primary route** (Round 4 re-check,
  Dec 7). It is now in Google's official docs
  (support.google.com/cloud/answer/15544987), so the Round 3 "unverified
  shortcut, try if offered" wording is replaced with the full 8-step
  Personal-mode procedure. A Personal-mode project is tied to exactly one
  account, so the work mailbox needs its own Personal project (separate
  `client_secret.json`, via `--credentials`) or the External + Production
  path. Full client-secret download warning added (not visible or
  downloadable again after the dialog closes).
- **First-run procedure replaced with the full 10-step procedure**
  (report §3.3): tight ≤50-message query, web-UI count cross-check,
  baseline `labelIds` capture, three-check trash verification, full-
  manifest rollback test with pass/fail criteria, decision gate, and what
  a successful first run does and does not prove.
- **Quota arithmetic corrected** (report §3.4): 20 batchModify calls
  (1,000 units), not ~19; total ≈1,190 units without the capture pass,
  ≈1,380 units (≈23% of one minute's budget) with it.

### Round 3 — 2026-12-07 (deep-research round 3, report §1, §5.1–5.2, §5.4)

- **OAuth: Personal mode demoted to unverified shortcut** (Round 3
  re-check, Dec 7). Personal mode appears only in a third-party blog,
  not in Google's own docs, so the primary route is now External app
  published to Production (verified: no verification/CASA needed for
  personal use under 100 users, click through the unverified-app
  warning). Personal mode stays documented as a try-if-offered bonus.
  Setup time corrected to budget 30 min / expect ~15 (was "~5–10 min").
  Re-consent after publishing is required — Testing tokens keep their
  7-day expiry. Web-UI alternative added (no Cloud project needed).
- **Explicit COMPLETE run state (report §5.1 bug a, §5.4).** New
  `RunState` enum (`LISTING` / `LIST_COMPLETE` / `COMPLETE`) stored in
  the checkpoint. `COMPLETE` is terminal: a resume exits immediately
  with zero API calls and reports "already complete" — checked before
  auth, so no token refresh happens either. `--force` starts a window
  over. A successful `--yes` run now keeps its checkpoint as the run
  record instead of deleting it.
- **Atomic checkpoint writes.** Checkpoints are written via temp file +
  `os.replace`, so a kill mid-write leaves the old or the new value,
  never garbage. Old checkpoints without a `state` field are still read
  (state inferred from IDs/pageToken).
- **Resume-matrix test** (report §5.1): kill mid-list, kill mid-trash,
  resume after a completed checkpoint — one test, plus an atomic-write
  test (kill during the checkpoint write).
- **Fake strictness** (report §5.2 bug b): the fake now raises
  `NotImplementedError` on any query token or label it does not
  implement, and a fake-self-test asserts `in:trash` returns exactly the
  trashed IDs. Also fixed the fake's `nextPageToken` to use the filtered
  pool's length.
- **INBOX round-trip documented as UNVERIFIED** (report §1.4): settle it
  on the ≤50-message first run; if `INBOX` is not restored on untrash,
  rollback needs a second `batchModify` adding `INBOX` (not yet
  implemented in `--rollback` — that is a follow-up, not assumed).
  **Superseded by the Round 4 fix above** — the fix is now implemented;
  the first run still has to confirm Gmail's behavior empirically.
  Rollback deadline is per chunk: trash date + 30 days.

### Earlier

- Resume-from-checkpoint and per-page checkpointing, manifest-before-
  mutation, `batchModify` chunking at 1,000 IDs, exponential backoff on
  429/5xx/rate-limit 403, verify phase counting all Trash pages.

## Copyright

Copyright © 2026 Josue Ivan Sanchez. All rights reserved.
