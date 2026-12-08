#!/usr/bin/env python3
# Copyright © 2026 Josue Ivan Sanchez. All rights reserved.
"""Tests for gmail_fastpath.py — fake Gmail service, no network, no real Gmail.

Run:  python -m unittest test_gmail_fastpath -v
"""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gmail_fastpath as fp

# A realistic P5-style query (window w1 slice + base query). All test
# queries use this shape so the fake's strict token validation passes.
TEST_QUERY = ("category:promotions older_than:1y newer_than:2y "
              "-has:attachment -from:capitalone.com")


class FakeRequest:
    """Mimics a googleapiclient request object: .execute() runs it."""

    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


class FakeMessages:
    """In-memory mailbox. `trashed` holds IDs with the TRASH label, `inbox`
    holds IDs with the INBOX label.

    The fake is deliberately strict: it raises NotImplementedError on any
    query token or label it does not implement, so a test can never pass
    because the fake silently ignored part of the query (that is how the
    old fake passed while ignoring `in:trash`). The fake models
    pagination and the TRASH/INBOX labels only — it does not model Gmail's
    search index, so category/date/-from: tokens are validated but do not
    filter the pool.

    Label behaviour follows the Round 4 report's convergent evidence:
    trashing strips INBOX, and untrashing alone does NOT restore it —
    INBOX returns only if a batchModify explicitly adds it. The fake
    models both the script's explicit trash shape (add TRASH + remove
    INBOX) and the rollback shapes (remove TRASH, with or without
    add INBOX).
    """

    # Query tokens the fake understands. Anything else is an error, not
    # a silent no-op.
    _KNOWN_EXACT_TOKENS = frozenset({"in:trash", "in:inbox", "in:anywhere",
                                     "-has:attachment"})
    _KNOWN_TOKEN_PREFIXES = ("category:", "older_than:", "newer_than:",
                             "-from:")

    def __init__(self, all_ids, inbox_ids=None, fail_list_times=0,
                 fail_modify_times=0, deleted_ids=None,
                 fail_modify_404_times=0):
        self.all_ids = list(all_ids)
        # Which IDs carry the INBOX label. Defaults to all of them (the
        # usual case for promotions); pass an explicit set — including an
        # empty one — to model pre-archived mail.
        self.inbox = (set(inbox_ids) if inbox_ids is not None
                      else set(all_ids))
        self.trashed = set()
        # IDs permanently deleted (auto-purged past 30 days, "Delete
        # forever", "Empty Trash now"): they exist nowhere, not even in
        # an in:anywhere list, and any modify/batchModify touching one
        # raises 404 — as the real Gmail API does.
        self.deleted = set(deleted_ids) if deleted_ids is not None else set()
        self.list_calls = []
        self.modify_calls = []
        self.single_modify_calls = []
        self._fail_list = fail_list_times
        self._fail_modify = fail_modify_times
        self._fail_modify_404 = fail_modify_404_times

    @classmethod
    def _validate_query(cls, q):
        for token in q.split():
            if token in cls._KNOWN_EXACT_TOKENS:
                continue
            if token.startswith(cls._KNOWN_TOKEN_PREFIXES):
                continue
            raise NotImplementedError(
                f"FakeMessages does not implement query token: {token!r}")

    def list(self, userId, q, maxResults, pageToken=None):
        self._validate_query(q)
        self.list_calls.append((q, maxResults, pageToken))
        # The fake honours the in:trash / in:inbox / in:anywhere
        # prefixes: only the IDs carrying that label (or, for
        # in:anywhere, still existing anywhere) come back. Permanently
        # deleted IDs appear in no pool.
        tokens = q.split()
        if "in:trash" in tokens:
            pool = sorted(self.trashed - self.deleted)
        elif "in:inbox" in tokens:
            pool = sorted(self.inbox - self.deleted)
        elif "in:anywhere" in tokens:
            pool = sorted(set(self.all_ids) - self.deleted)
        else:
            pool = [i for i in self.all_ids if i not in self.deleted]
        start = int(pageToken) if pageToken else 0
        page = pool[start:start + maxResults]

        def _run():
            if self._fail_list > 0:
                self._fail_list -= 1
                raise _FakeHttpError(429, "rateLimitExceeded")
            out = {"messages": [{"id": i} for i in page]}
            nxt = start + maxResults
            if nxt < len(pool):
                out["nextPageToken"] = str(nxt)
            return out
        return FakeRequest(_run)

    def batchModify(self, userId, body):
        for label in (list(body.get("addLabelIds", []))
                      + list(body.get("removeLabelIds", []))):
            if label not in ("TRASH", "INBOX"):
                raise NotImplementedError(
                    f"FakeMessages does not implement label: {label!r}")
        self.modify_calls.append(dict(body))
        ids = list(body["ids"])

        def _run():
            if self._fail_modify > 0:
                self._fail_modify -= 1
                raise _FakeHttpError(429, "rateLimitExceeded")
            if self._fail_modify_404 > 0:
                self._fail_modify_404 -= 1
                raise _FakeHttpError(
                    404, "Requested entity was not found.")
            if any(i in self.deleted for i in ids):
                # Real Gmail: one dead ID in the batch 404s the call.
                raise _FakeHttpError(
                    404, "Requested entity was not found.")
            if "addLabelIds" in body and "TRASH" in body["addLabelIds"]:
                self.trashed.update(ids)
                # Trashing strips INBOX (convergent evidence; see the
                # class docstring). Untrashing alone does not restore it.
                self.inbox.difference_update(ids)
            if "removeLabelIds" in body and "TRASH" in body["removeLabelIds"]:
                self.trashed.difference_update(ids)
            if "addLabelIds" in body and "INBOX" in body["addLabelIds"]:
                self.inbox.update(ids)
            if "removeLabelIds" in body and "INBOX" in body["removeLabelIds"]:
                self.inbox.difference_update(ids)
            return {}  # batchModify returns empty (HTTP 204)
        return FakeRequest(_run)

    def modify(self, userId, id, body):
        """Single-message messages.modify (the rollback salvage path).
        Same label semantics as batchModify, one ID at a time; 404s on
        a permanently-deleted ID."""
        for label in (list(body.get("addLabelIds", []))
                      + list(body.get("removeLabelIds", []))):
            if label not in ("TRASH", "INBOX"):
                raise NotImplementedError(
                    f"FakeMessages does not implement label: {label!r}")
        self.single_modify_calls.append({"id": id, **dict(body)})

        def _run():
            if id in self.deleted:
                raise _FakeHttpError(
                    404, "Requested entity was not found.")
            if "removeLabelIds" in body and "TRASH" in body["removeLabelIds"]:
                self.trashed.discard(id)
            if "addLabelIds" in body and "INBOX" in body["addLabelIds"]:
                self.inbox.add(id)
            if "removeLabelIds" in body and "INBOX" in body["removeLabelIds"]:
                self.inbox.discard(id)
            if "addLabelIds" in body and "TRASH" in body["addLabelIds"]:
                self.trashed.add(id)
                self.inbox.discard(id)
            return {}
        return FakeRequest(_run)


class _FakeHttpError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status


class FakeService:
    def __init__(self, messages):
        self._messages = messages

    def users(self):
        return self

    def messages(self):
        return self._messages


class QueryTests(unittest.TestCase):
    def test_window_queries_include_base_window_and_all_exclusions(self):
        for w in ("w1", "w2", "w3", "w4"):
            q = fp.build_query(w)
            self.assertIn("category:promotions", q)
            self.assertIn("-has:attachment", q)
            self.assertIn(fp.WINDOWS[w], q)
            for d in fp.EXCLUDED_DOMAINS:
                self.assertIn(f"-from:{d}", q, f"{w} missing exclusion {d}")
        self.assertEqual(len(fp.EXCLUDED_DOMAINS), 20)

    def test_windows_are_disjoint_and_cover_1y_plus(self):
        self.assertEqual(fp.WINDOWS["w1"], "older_than:1y newer_than:2y")
        self.assertEqual(fp.WINDOWS["w4"], "older_than:5y")


class ListTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ckpt = Path(self.tmp.name) / "checkpoint.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_list_pages_at_500_and_resumes_from_checkpoint(self):
        ids = [f"m{i}" for i in range(1200)]
        svc = FakeService(FakeMessages(ids))
        got = fp.list_ids(svc, TEST_QUERY, self.ckpt)
        self.assertEqual(got, ids)
        main_calls = [c for c in svc._messages.list_calls
                      if c[0] == TEST_QUERY]
        inbox_calls = [c for c in svc._messages.list_calls
                       if c[0].startswith("in:inbox")]
        self.assertEqual(len(main_calls), 3)  # 500+500+200
        # The was_inbox capture pass lists the same query with in:inbox.
        self.assertEqual(len(inbox_calls), 3)
        saved = json.loads(self.ckpt.read_text(encoding="utf-8"))
        self.assertEqual(saved["was_inbox"], sorted(ids))

        # Resume: checkpoint has all IDs and no nextPageToken -> no new calls.
        calls_before = len(svc._messages.list_calls)
        got2 = fp.list_ids(svc, TEST_QUERY, self.ckpt)
        self.assertEqual(got2, ids)
        self.assertEqual(len(svc._messages.list_calls), calls_before)

    def test_list_complete_checkpoint_without_was_inbox_captures_it(self):
        """A checkpoint from before the Round 4 fix (list complete, no
        was_inbox recorded, nothing trashed yet): listing is not redone,
        but the was_inbox capture pass runs once and the checkpoint is
        updated with the result."""
        ids = [f"m{i}" for i in range(5)]
        inbox_ids = ["m1", "m3"]
        msgs = FakeMessages(ids, inbox_ids=inbox_ids)
        svc = FakeService(msgs)
        self.ckpt.write_text(json.dumps({
            "query": TEST_QUERY, "ids": ids, "nextPageToken": None,
            "state": fp.RunState.LIST_COMPLETE.value}), encoding="utf-8")
        got = fp.list_ids(svc, TEST_QUERY, self.ckpt)
        self.assertEqual(got, ids)
        # No main-list calls (the list was already complete); one
        # in:inbox capture pass.
        self.assertEqual([c[0] for c in msgs.list_calls],
                         [f"in:inbox {TEST_QUERY}"])
        saved = json.loads(self.ckpt.read_text(encoding="utf-8"))
        self.assertEqual(saved["was_inbox"], sorted(inbox_ids))


class TrashTests(unittest.TestCase):
    def test_trash_chunks_at_1000_and_explicitly_removes_inbox(self):
        ids = [f"m{i}" for i in range(2500)]
        msgs = FakeMessages(ids)
        svc = FakeService(msgs)
        with mock.patch.object(fp, "PACE_SECONDS", 0):
            fp.trash_ids(svc, ids)
        self.assertEqual(len(msgs.modify_calls), 3)
        self.assertEqual([len(c["ids"]) for c in msgs.modify_calls],
                         [1000, 1000, 500])
        for call in msgs.modify_calls:
            # Explicit shape (Round 4 report §3.2): add TRASH and remove
            # INBOX in the same call — do not rely on Gmail stripping
            # INBOX server-side.
            self.assertEqual(call["addLabelIds"], ["TRASH"])
            self.assertEqual(call["removeLabelIds"], ["INBOX"])
            self.assertNotIn("delete", json.dumps(call).lower())
        self.assertEqual(len(msgs.trashed), 2500)
        # Trashing stripped INBOX from every trashed message.
        self.assertEqual(msgs.inbox, set())

    def test_verify_counts_all_trash_pages(self):
        ids = [f"m{i}" for i in range(1200)]
        msgs = FakeMessages(ids)
        svc = FakeService(msgs)
        fp.trash_ids(svc, ids)
        # Verify uses the trash query; the fake honours in:trash (see
        # FakeTests), so it lists only the trashed IDs.
        self.assertTrue(fp.verify(svc, TEST_QUERY, 1200))

    def test_verify_warns_when_fewer_in_trash(self):
        msgs = FakeMessages([f"m{i}" for i in range(10)])
        svc = FakeService(msgs)
        # Nothing trashed: verify should return False.
        self.assertFalse(fp.verify(svc, TEST_QUERY, 10))

    def test_rollback_removes_trash_label(self):
        ids = [f"m{i}" for i in range(1500)]
        msgs = FakeMessages(ids)
        svc = FakeService(msgs)
        fp.trash_ids(svc, ids)
        self.assertEqual(len(msgs.trashed), 1500)
        with tempfile.TemporaryDirectory() as d:
            mp = Path(d) / "manifest.json"
            mp.write_text(json.dumps({"query": TEST_QUERY, "ids": ids}),
                          encoding="utf-8")
            fp.rollback(svc, mp)
        self.assertEqual(len(msgs.trashed), 0)
        self.assertEqual(len(msgs.modify_calls), 4)  # 2 trash + 2 rollback
        self.assertEqual(msgs.modify_calls[-1]["removeLabelIds"], ["TRASH"])
        # This manifest has no was_inbox key (pre–Round 4 shape), so
        # nothing gets INBOX re-added: the messages restore to All Mail.
        self.assertEqual(msgs.inbox, set())


class RollbackInboxTests(unittest.TestCase):
    """Rollback restores INBOX only for IDs that had it (Round 4 report
    §3.2). The manifest's was_inbox set — captured by list_ids before
    any mutation — is what makes rollback a true undo instead of an
    All-Mail restore."""

    def _run_list_trash_rollback(self, ids, inbox_ids):
        """List + manifest + trash + rollback against a fake mailbox
        where only `inbox_ids` were in the Inbox. Returns
        (msgs, manifest_path, tmpdir) for assertions."""
        msgs = FakeMessages(ids, inbox_ids=inbox_ids)
        svc = FakeService(msgs)
        tmp = tempfile.TemporaryDirectory()
        tmpdir = Path(tmp.name)
        ckpt = tmpdir / "ckpt.json"
        with mock.patch.object(fp, "PACE_SECONDS", 0):
            listed = fp.list_ids(svc, TEST_QUERY, ckpt)
            self.assertEqual(listed, ids)
            saved = json.loads(ckpt.read_text(encoding="utf-8"))
            self.assertEqual(saved["was_inbox"], sorted(inbox_ids))
            mp = tmpdir / "manifest.json"
            fp.write_manifest(TEST_QUERY, ids, mp,
                              was_inbox=saved["was_inbox"])
            self.assertEqual(
                json.loads(mp.read_text(encoding="utf-8"))["was_inbox"],
                sorted(inbox_ids))
            fp.trash_ids(svc, ids)
            self.assertEqual(msgs.trashed, set(ids))
            # Trashing stripped INBOX from the ones that had it.
            self.assertEqual(msgs.inbox, set())
            fp.rollback(svc, mp)
        self.assertEqual(msgs.trashed, set())
        return msgs, mp, tmp

    def test_rollback_restores_inbox_only_for_ids_that_had_it(self):
        ids = [f"m{i}" for i in range(10)]
        inbox_ids = ["m1", "m3", "m4"]
        msgs, _, tmp = self._run_list_trash_rollback(ids, inbox_ids)
        try:
            # INBOX restored ONLY for the IDs that had it before trashing.
            self.assertEqual(msgs.inbox, set(inbox_ids))
            # The rollback calls split exactly on that set: the inbox
            # group got remove TRASH + add INBOX; the other group got
            # remove TRASH only.
            rollback_calls = [c for c in msgs.modify_calls
                              if "TRASH" in c.get("removeLabelIds", [])]
            self.assertEqual(len(rollback_calls), 2)
            inbox_call = [c for c in rollback_calls
                          if c.get("addLabelIds") == ["INBOX"]]
            plain_call = [c for c in rollback_calls
                          if "addLabelIds" not in c]
            self.assertEqual(len(inbox_call), 1)
            self.assertEqual(sorted(inbox_call[0]["ids"]),
                             sorted(inbox_ids))
            self.assertEqual(len(plain_call), 1)
            self.assertEqual(sorted(plain_call[0]["ids"]),
                             sorted(set(ids) - set(inbox_ids)))
        finally:
            tmp.cleanup()

    def test_rollback_never_adds_inbox_for_archived_ids(self):
        """IDs that were already archived before trashing must not be
        resurrected into the Inbox by rollback."""
        ids = ["m0", "m1", "m2"]
        msgs, _, tmp = self._run_list_trash_rollback(ids, [])
        try:
            self.assertEqual(msgs.inbox, set())
            rollback_calls = [c for c in msgs.modify_calls
                              if "TRASH" in c.get("removeLabelIds", [])]
            self.assertEqual(len(rollback_calls), 1)
            self.assertNotIn("addLabelIds", rollback_calls[0])
        finally:
            tmp.cleanup()

    def test_rollback_of_old_manifest_without_was_inbox_restores_to_all_mail(self):
        """A manifest written before the Round 4 fix has no was_inbox
        key. Rollback still works (removes TRASH) but restores to All
        Mail only — it must not guess and add INBOX."""
        ids = ["m0", "m1"]
        msgs = FakeMessages(ids, inbox_ids=["m0", "m1"])
        svc = FakeService(msgs)
        with tempfile.TemporaryDirectory() as d:
            mp = Path(d) / "manifest.json"
            mp.write_text(json.dumps({"query": TEST_QUERY, "ids": ids}),
                          encoding="utf-8")
            with mock.patch.object(fp, "PACE_SECONDS", 0):
                fp.trash_ids(svc, ids)
                self.assertEqual(msgs.inbox, set())
                fp.rollback(svc, mp)
            self.assertEqual(msgs.trashed, set())
            self.assertEqual(msgs.inbox, set())

    def test_was_inbox_capture_must_run_before_trashing(self):
        """The capture pass only sees the Inbox set while the messages
        are still there. After trashing, the same capture finds nothing
        — which is why list_ids captures it before any mutation and
        stores it in the checkpoint instead of re-capturing on resume."""
        ids = ["m0", "m1", "m2"]
        msgs = FakeMessages(ids, inbox_ids=["m0", "m2"])
        svc = FakeService(msgs)
        self.assertEqual(fp.capture_was_inbox(svc, TEST_QUERY, ids),
                         ["m0", "m2"])
        with mock.patch.object(fp, "PACE_SECONDS", 0):
            fp.trash_ids(svc, ids)
        self.assertEqual(fp.capture_was_inbox(svc, TEST_QUERY, ids), [])


class RollbackIntersectionTests(unittest.TestCase):
    """Rollback intersection fix (Round 5 report §1): only IDs still in
    Trash are untrashed; missing IDs are classified via in:anywhere and
    reported with four numbers; a 404 on one chunk does not stop later
    chunks; the was_inbox split is applied AFTER the intersection."""

    def _manifest(self, tmpdir, ids, was_inbox=None):
        mp = tmpdir / "manifest.json"
        manifest = {"query": TEST_QUERY, "ids": ids}
        if was_inbox is not None:
            manifest["was_inbox"] = was_inbox
        mp.write_text(json.dumps(manifest), encoding="utf-8")
        return mp

    def _mixed_mailbox(self):
        """10 IDs, all trashed, then the user intervenes:
        m5 restored to the Inbox, m6 restored then archived, m7
        permanently deleted, m8 restored then archived (it was in the
        Inbox before trashing), m9 permanently deleted (it was in the
        Inbox before trashing). Restorable: m0–m4 only."""
        ids = [f"m{i}" for i in range(10)]
        msgs = FakeMessages(ids, inbox_ids=["m0", "m1", "m8", "m9"])
        svc = FakeService(msgs)
        with mock.patch.object(fp, "PACE_SECONDS", 0):
            fp.trash_ids(svc, ids)
        self.assertEqual(msgs.trashed, set(ids))
        self.assertEqual(msgs.inbox, set())
        msgs.trashed.discard("m5")
        msgs.inbox.add("m5")
        msgs.trashed.discard("m6")
        msgs.trashed.discard("m7")
        msgs.deleted.add("m7")
        msgs.trashed.discard("m8")
        msgs.trashed.discard("m9")
        msgs.deleted.add("m9")
        return svc, msgs, ids

    def test_missing_ids_are_skipped_not_sent_to_batch_modify(self):
        svc, msgs, ids = self._mixed_mailbox()
        with tempfile.TemporaryDirectory() as d:
            mp = self._manifest(Path(d), ids,
                                was_inbox=["m0", "m1", "m8", "m9"])
            calls_before = len(msgs.modify_calls)
            with mock.patch.object(fp, "PACE_SECONDS", 0):
                report = fp.rollback(svc, mp)
            rollback_calls = msgs.modify_calls[calls_before:]
            sent = [i for c in rollback_calls for i in c["ids"]]
            self.assertEqual(sorted(sent), ["m0", "m1", "m2", "m3", "m4"])
            self.assertNotIn("m5", sent)
            self.assertNotIn("m6", sent)
            self.assertNotIn("m7", sent)
            self.assertNotIn("m8", sent)
            self.assertNotIn("m9", sent)
            # Classification: m5/m6/m8 still exist, m7/m9 are gone.
            self.assertEqual(report["restored_to_inbox"], 2)
            self.assertEqual(report["restored_to_all_mail"], 3)
            self.assertEqual(report["already_out_of_trash"], 3)
            self.assertEqual(report["permanently_deleted"], 2)
            self.assertEqual(report["failed_chunks"], [])
            self.assertEqual(report["already_out_of_trash_ids"],
                             ["m5", "m6", "m8"])
            self.assertEqual(report["permanently_deleted_ids"],
                             ["m7", "m9"])
            # The user's own moves are respected: m5 stays in the
            # Inbox, m6/m8 stay archived — nothing resurrected them.
            self.assertEqual(msgs.inbox, {"m0", "m1", "m5"})
            self.assertEqual(msgs.trashed, set())

    def test_rollback_report_prints_four_numbers(self):
        svc, msgs, ids = self._mixed_mailbox()
        with tempfile.TemporaryDirectory() as d:
            tmpdir = Path(d)
            mp = self._manifest(tmpdir, ids,
                                was_inbox=["m0", "m1", "m8", "m9"])
            out = io.StringIO()
            with mock.patch.object(fp, "PACE_SECONDS", 0), \
                    redirect_stdout(out):
                fp.rollback(svc, mp)
            text = out.getvalue()
            self.assertIn("restored to Inbox: 2", text)
            self.assertIn("restored to All Mail: 3", text)
            self.assertIn("already out of Trash (left alone): 3", text)
            self.assertIn("permanently deleted (unrecoverable): 2", text)
            self.assertIn("failed chunks: 0 (0 message(s) not restored)",
                          text)
            # Round 6 gating: 2 messages were permanently deleted, so
            # the verdict is INCOMPLETE even though no chunk failed —
            # an irreversible loss blocks "complete".
            self.assertIn("Rollback INCOMPLETE — 2 message(s) permanently "
                          "deleted (unrecoverable via Gmail).", text)
            self.assertNotIn("Rollback complete.", text)
            self.assertNotIn("could not be restored (re-run --rollback",
                             text)
            # The ID lists go to a report file, not the console.
            reports = list(tmpdir.glob("*-rollback-report-*.json"))
            self.assertEqual(len(reports), 1)
            saved = json.loads(reports[0].read_text(encoding="utf-8"))
            self.assertEqual(saved["permanently_deleted_ids"],
                             ["m7", "m9"])
            self.assertEqual(saved["already_out_of_trash_ids"],
                             ["m5", "m6", "m8"])

    def test_was_inbox_split_applied_after_intersection(self):
        """A was_inbox ID that is no longer in Trash must NOT get INBOX
        re-added — the split is applied to the intersection survivors,
        not to the raw manifest."""
        ids = [f"m{i}" for i in range(6)]
        msgs = FakeMessages(ids, inbox_ids=["m0", "m5"])
        svc = FakeService(msgs)
        with mock.patch.object(fp, "PACE_SECONDS", 0):
            # Only m0–m3 were ever trashed; m4 was never trashed, m5
            # was restored then archived by the user (out of Trash,
            # out of the Inbox).
            fp.trash_ids(svc, ["m0", "m1", "m2", "m3"])
        msgs.inbox.discard("m5")
        self.assertNotIn("m5", msgs.inbox)
        with tempfile.TemporaryDirectory() as d:
            mp = self._manifest(Path(d), ids, was_inbox=["m0", "m5"])
            with mock.patch.object(fp, "PACE_SECONDS", 0):
                fp.rollback(svc, mp)
            rollback_calls = [c for c in msgs.modify_calls
                              if "TRASH" in c.get("removeLabelIds", [])]
            inbox_calls = [c for c in rollback_calls
                           if c.get("addLabelIds") == ["INBOX"]]
            self.assertEqual(len(inbox_calls), 1)
            self.assertEqual(inbox_calls[0]["ids"], ["m0"])
            # m5 stays archived; m4 was never trashed and is untouched.
            self.assertNotIn("m5", msgs.inbox)
            self.assertEqual(msgs.inbox, {"m0"})
            self.assertEqual(msgs.trashed, set())

    def test_404_on_one_chunk_does_not_stop_later_chunks(self):
        ids = [f"m{i}" for i in range(2500)]
        msgs = FakeMessages(ids)
        svc = FakeService(msgs)
        with mock.patch.object(fp, "PACE_SECONDS", 0):
            fp.trash_ids(svc, ids)
        # The race window: the first rollback chunk 404s (a message
        # died between the Trash list pass and the batchModify).
        msgs._fail_modify_404 = 1
        with tempfile.TemporaryDirectory() as d:
            mp = self._manifest(Path(d), ids)
            out = io.StringIO()
            with mock.patch.object(fp, "PACE_SECONDS", 0), \
                    redirect_stdout(out):
                report = fp.rollback(svc, mp)
        text = out.getvalue()
        # Chunks 2 and 3 still ran: 1,500 of 2,500 restored.
        self.assertEqual(report["restored_to_all_mail"], 1500)
        self.assertEqual(report["restored_to_inbox"], 0)
        self.assertEqual(report["failed_messages"], 1000)
        self.assertEqual(len(report["failed_chunks"]), 1)
        self.assertEqual(sorted(report["failed_chunks"][0]["ids"]),
                         sorted(ids[:1000]))
        # The poisoned chunk stays trashed; everything else restored.
        self.assertEqual(msgs.trashed, set(ids[:1000]))
        # Never report a half-restored mailbox as complete.
        self.assertIn("Rollback INCOMPLETE", text)
        self.assertNotIn("Rollback complete.", text)
        self.assertIn("failed chunks: 1 (1000 message(s) not restored)",
                      text)

    def test_failed_precondition_on_chunk_is_also_non_fatal(self):
        """Google also reports FAILED_PRECONDITION when modifying a
        deleted message — it must be treated like a 404, not retried
        and not fatal."""
        class PreconditionMessages(FakeMessages):
            def batchModify(self, userId, body):
                req = super().batchModify(userId, body)
                # 1st call = trash (must succeed); 2nd call = the
                # rollback chunk, which fails with FAILED_PRECONDITION.
                if len(self.modify_calls) == 2:
                    def _boom():
                        raise _FakeHttpError(
                            400, "FAILED_PRECONDITION: Precondition "
                            "check failed.")
                    return FakeRequest(_boom)
                return req

        ids = [f"m{i}" for i in range(10)]
        msgs = PreconditionMessages(ids)
        svc = FakeService(msgs)
        with mock.patch.object(fp, "PACE_SECONDS", 0):
            fp.trash_ids(svc, ids)
        self.assertEqual(msgs.trashed, set(ids))
        with tempfile.TemporaryDirectory() as d:
            mp = self._manifest(Path(d), ids)
            out = io.StringIO()
            with mock.patch.object(fp, "PACE_SECONDS", 0), \
                    redirect_stdout(out):
                report = fp.rollback(svc, mp)
        # Only one rollback chunk existed and it failed: nothing was
        # restored, but the run reported instead of raising.
        self.assertEqual(report["restored_to_all_mail"], 0)
        self.assertEqual(report["failed_messages"], 10)
        self.assertIn("Rollback INCOMPLETE", out.getvalue())

    def test_salvage_retries_failed_chunk_one_by_one(self):
        """Opt-in salvage: a 404'd chunk is retried per message, so the
        survivors are recovered instead of left trashed."""
        ids = [f"m{i}" for i in range(2500)]
        msgs = FakeMessages(ids)
        svc = FakeService(msgs)
        with mock.patch.object(fp, "PACE_SECONDS", 0):
            fp.trash_ids(svc, ids)
        msgs._fail_modify_404 = 1
        with tempfile.TemporaryDirectory() as d:
            mp = self._manifest(Path(d), ids)
            out = io.StringIO()
            with mock.patch.object(fp, "PACE_SECONDS", 0), \
                    redirect_stdout(out):
                report = fp.rollback(svc, mp,
                                     salvage_failed_chunks=True)
        self.assertEqual(report["restored_to_all_mail"], 2500)
        self.assertEqual(report["failed_chunks"], [])
        self.assertEqual(len(msgs.single_modify_calls), 1000)
        self.assertEqual(msgs.trashed, set())
        self.assertIn("Rollback complete.", out.getvalue())

    def test_salvage_cap_limits_per_message_retries(self):
        ids = [f"m{i}" for i in range(2500)]
        msgs = FakeMessages(ids)
        svc = FakeService(msgs)
        with mock.patch.object(fp, "PACE_SECONDS", 0):
            fp.trash_ids(svc, ids)
        msgs._fail_modify_404 = 1
        with tempfile.TemporaryDirectory() as d:
            mp = self._manifest(Path(d), ids)
            with mock.patch.object(fp, "PACE_SECONDS", 0):
                report = fp.rollback(svc, mp,
                                     salvage_failed_chunks=True,
                                     salvage_cap=10)
        self.assertEqual(len(msgs.single_modify_calls), 10)
        self.assertEqual(report["restored_to_all_mail"], 1510)
        self.assertEqual(report["failed_messages"], 990)
        self.assertEqual(len(report["failed_chunks"]), 1)

    def test_untrash_alone_does_not_restore_inbox(self):
        """Fake check (Round 4 behaviour must still hold): removing
        TRASH without adding INBOX leaves the message in All Mail."""
        msgs = FakeMessages(["m0"], inbox_ids=["m0"])
        svc = FakeService(msgs)
        with mock.patch.object(fp, "PACE_SECONDS", 0):
            fp.trash_ids(svc, ["m0"])
        self.assertEqual(msgs.inbox, set())
        svc.users().messages().batchModify(
            userId="me", body={"ids": ["m0"],
                               "removeLabelIds": ["TRASH"]}).execute()
        self.assertEqual(msgs.trashed, set())
        self.assertEqual(msgs.inbox, set())


class RollbackGatingTests(unittest.TestCase):
    """Round 6 gating (report §1): "Rollback complete." prints ONLY when
    failed_chunks is empty AND permanently_deleted == 0. already_out_of_
    trash does not block "complete"; main() returns non-zero for an
    incomplete rollback; a warning line names the ambiguity inside the
    already-out-of-Trash bucket."""

    def _trashed(self, ids, inbox_ids=None):
        msgs = FakeMessages(ids, inbox_ids=inbox_ids)
        svc = FakeService(msgs)
        with mock.patch.object(fp, "PACE_SECONDS", 0):
            fp.trash_ids(svc, ids)
        return svc, msgs

    def _manifest(self, tmpdir, ids, was_inbox=None):
        mp = tmpdir / "manifest.json"
        manifest = {"query": TEST_QUERY, "ids": ids}
        if was_inbox is not None:
            manifest["was_inbox"] = was_inbox
        mp.write_text(json.dumps(manifest), encoding="utf-8")
        return mp

    def _rollback_text(self, svc, mp):
        out = io.StringIO()
        with mock.patch.object(fp, "PACE_SECONDS", 0), redirect_stdout(out):
            report = fp.rollback(svc, mp)
        return report, out.getvalue()

    def test_permanently_deleted_only_is_incomplete(self):
        """No failed chunks, but 2 messages permanently deleted:
        INCOMPLETE with the unrecoverable reason, no retry reason."""
        ids = [f"m{i}" for i in range(10)]
        svc, msgs = self._trashed(ids)
        msgs.trashed.discard("m7")
        msgs.deleted.add("m7")
        msgs.trashed.discard("m9")
        msgs.deleted.add("m9")
        with tempfile.TemporaryDirectory() as d:
            mp = self._manifest(Path(d), ids)
            report, text = self._rollback_text(svc, mp)
        self.assertFalse(report["complete"])
        self.assertEqual(report["permanently_deleted"], 2)
        self.assertEqual(report["failed_chunks"], [])
        self.assertIn("Rollback INCOMPLETE — 2 message(s) permanently "
                      "deleted (unrecoverable via Gmail).", text)
        self.assertNotIn("Rollback complete.", text)
        self.assertNotIn("could not be restored (re-run --rollback",
                         text)

    def test_failed_chunk_only_is_incomplete_with_retry_reason(self):
        """No permanently deleted messages, but one chunk 404s:
        INCOMPLETE with the retry reason, no unrecoverable reason."""
        ids = [f"m{i}" for i in range(2500)]
        svc, msgs = self._trashed(ids)
        msgs._fail_modify_404 = 1
        with tempfile.TemporaryDirectory() as d:
            mp = self._manifest(Path(d), ids)
            report, text = self._rollback_text(svc, mp)
        self.assertFalse(report["complete"])
        self.assertEqual(report["permanently_deleted"], 0)
        self.assertEqual(report["failed_messages"], 1000)
        self.assertIn("Rollback INCOMPLETE — 1000 message(s) in 1 chunk(s) "
                      "could not be restored (re-run --rollback to retry).",
                      text)
        self.assertNotIn("permanently deleted (unrecoverable via Gmail)",
                         text)
        self.assertNotIn("Rollback complete.", text)

    def test_both_shortfalls_names_both_reasons(self):
        """A failed chunk AND permanently deleted messages: one
        INCOMPLETE verdict naming both shortfalls, no third headline."""
        ids = [f"m{i}" for i in range(10)]
        svc, msgs = self._trashed(ids)
        msgs.trashed.discard("m9")
        msgs.deleted.add("m9")
        # The rollback is a single chunk (10 IDs); make it 404.
        msgs._fail_modify_404 = 1
        with tempfile.TemporaryDirectory() as d:
            mp = self._manifest(Path(d), ids)
            report, text = self._rollback_text(svc, mp)
        self.assertFalse(report["complete"])
        self.assertEqual(report["permanently_deleted"], 1)
        # The failed chunk holds only the 9 restorable IDs (m9 was
        # already classified permanently deleted, never sent).
        self.assertEqual(report["failed_messages"], 9)
        self.assertIn("Rollback INCOMPLETE — 9 message(s) in 1 chunk(s) "
                      "could not be restored (re-run --rollback to retry); "
                      "1 message(s) permanently deleted "
                      "(unrecoverable via Gmail).", text)
        self.assertNotIn("Rollback complete.", text)
        self.assertNotIn("complete with losses", text)

    def test_clean_run_is_complete_and_main_returns_zero(self):
        """Everything restored, nothing permanently deleted, no failed
        chunks: "Rollback complete." and main() exits 0 — even with
        messages already out of Trash (desired end state, not a
        shortfall)."""
        ids = [f"m{i}" for i in range(10)]
        svc, msgs = self._trashed(ids, inbox_ids=["m0", "m1"])
        # m5 was restored by the user before rollback ran.
        msgs.trashed.discard("m5")
        msgs.inbox.add("m5")
        with tempfile.TemporaryDirectory() as d:
            tmpdir = Path(d)
            mp = self._manifest(tmpdir, ids, was_inbox=["m0", "m1"])
            report, text = self._rollback_text(svc, mp)
            self.assertTrue(report["complete"])
            self.assertEqual(report["already_out_of_trash"], 1)
            self.assertIn("Rollback complete.", text)
            self.assertNotIn("Rollback INCOMPLETE", text)
            # main() exit code for the same (now fully restored) state:
            # re-trash and roll back again via main().
            with mock.patch.object(fp, "PACE_SECONDS", 0):
                fp.trash_ids(svc, ids)
            with mock.patch.object(fp, "get_service",
                                  return_value=svc):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = fp.main(["--rollback", "--manifest", str(mp)])
            self.assertEqual(rc, 0)
            self.assertIn("Rollback complete.", out.getvalue())

    def test_incomplete_rollback_main_returns_nonzero(self):
        """main() returns 1 when the rollback is INCOMPLETE (here:
        permanently deleted messages), so scripts can gate on it."""
        ids = [f"m{i}" for i in range(10)]
        svc, msgs = self._trashed(ids)
        msgs.trashed.discard("m3")
        msgs.deleted.add("m3")
        with tempfile.TemporaryDirectory() as d:
            mp = self._manifest(Path(d), ids)
            with mock.patch.object(fp, "get_service",
                                  return_value=svc):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = fp.main(["--rollback", "--manifest", str(mp)])
        self.assertEqual(rc, 1)
        self.assertIn("Rollback INCOMPLETE", out.getvalue())
        self.assertNotIn("Rollback complete.", out.getvalue())

    def test_warning_line_present_when_already_out_of_trash(self):
        """already_out_of_trash > 0: the warning line prints, naming the
        ambiguity (restored/archived by the user vs never trashed)."""
        ids = [f"m{i}" for i in range(10)]
        svc, msgs = self._trashed(ids)
        msgs.trashed.discard("m5")
        msgs.inbox.add("m5")
        with tempfile.TemporaryDirectory() as d:
            mp = self._manifest(Path(d), ids)
            _, text = self._rollback_text(svc, mp)
        self.assertIn(
            "1 message(s) were already out of Trash and were left "
            "exactly as they are. If the original trash run finished, "
            "these were restored or archived by you; if that run was "
            "interrupted before it finished, some may never have been "
            "trashed at all — check that run's checkpoint state before "
            "assuming the manifest is a complete record of what was "
            "trashed.", text)

    def test_warning_line_absent_when_none_out_of_trash(self):
        """already_out_of_trash == 0: no warning line at all."""
        ids = [f"m{i}" for i in range(10)]
        svc, msgs = self._trashed(ids)
        with tempfile.TemporaryDirectory() as d:
            mp = self._manifest(Path(d), ids)
            _, text = self._rollback_text(svc, mp)
        self.assertNotIn("were already out of Trash and were left exactly "
                         "as they are", text)


class BackoffTests(unittest.TestCase):
    def test_retries_on_429_then_succeeds(self):
        msgs = FakeMessages([f"m{i}" for i in range(5)], fail_list_times=2)
        svc = FakeService(msgs)
        with tempfile.TemporaryDirectory() as d:
            got = fp.list_ids(svc, TEST_QUERY, Path(d) / "ckpt.json")
        self.assertEqual(len(got), 5)
        # 2 failures + 1 success on the main list, then 1 in:inbox pass.
        self.assertEqual(len(msgs.list_calls), 4)

    def test_fails_loudly_on_non_retryable_400(self):
        class BadMessages(FakeMessages):
            def list(self, userId, q, maxResults, pageToken=None):
                def _run():
                    raise _FakeHttpError(400, "invalid query")
                return FakeRequest(_run)
        svc = FakeService(BadMessages([]))
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(_FakeHttpError):
                fp.list_ids(svc, TEST_QUERY, Path(d) / "ckpt.json")

    def test_is_retryable_classification(self):
        self.assertTrue(fp.is_retryable(_FakeHttpError(429, "x")))
        self.assertTrue(fp.is_retryable(_FakeHttpError(503, "x")))
        self.assertTrue(fp.is_retryable(
            _FakeHttpError(403, "userRateLimitExceeded")))
        self.assertFalse(fp.is_retryable(_FakeHttpError(403, "forbidden")))
        self.assertFalse(fp.is_retryable(_FakeHttpError(400, "bad")))


class FakeTests(unittest.TestCase):
    """Tests of the fake itself. A fake that silently ignores part of the
    query lets the suite pass against an API shape that never existed
    (report §5.2, bug b) — so the fake's behaviour is asserted directly."""

    def test_fake_honours_in_trash(self):
        ids = [f"m{i}" for i in range(5)]
        msgs = FakeMessages(ids)
        svc = FakeService(msgs)
        fp.trash_ids(svc, ["m1", "m3"])
        result = svc.users().messages().list(
            userId="me", q=f"in:trash {TEST_QUERY}",
            maxResults=500).execute()
        self.assertEqual([m["id"] for m in result["messages"]],
                         ["m1", "m3"])
        # ...and a plain list still returns everything untrashed.
        result = svc.users().messages().list(
            userId="me", q=TEST_QUERY, maxResults=500).execute()
        self.assertEqual(len(result["messages"]), 5)

    def test_fake_honours_in_inbox(self):
        ids = [f"m{i}" for i in range(5)]
        msgs = FakeMessages(ids, inbox_ids=["m1", "m3"])
        svc = FakeService(msgs)
        result = svc.users().messages().list(
            userId="me", q=f"in:inbox {TEST_QUERY}",
            maxResults=500).execute()
        self.assertEqual([m["id"] for m in result["messages"]],
                         ["m1", "m3"])
        # Trashing strips INBOX: the same query now returns nothing.
        with mock.patch.object(fp, "PACE_SECONDS", 0):
            fp.trash_ids(svc, ["m1", "m3"])
        result = svc.users().messages().list(
            userId="me", q=f"in:inbox {TEST_QUERY}",
            maxResults=500).execute()
        self.assertEqual(result["messages"], [])

    def test_fake_honours_in_anywhere(self):
        """in:anywhere returns every still-existing ID (including
        trashed and archived ones) and never a permanently-deleted one
        — the classification pass rollback relies on."""
        ids = [f"m{i}" for i in range(5)]
        msgs = FakeMessages(ids, deleted_ids=["m3"])
        svc = FakeService(msgs)
        with mock.patch.object(fp, "PACE_SECONDS", 0):
            fp.trash_ids(svc, ["m0", "m1"])
        result = svc.users().messages().list(
            userId="me", q=f"in:anywhere {TEST_QUERY}",
            maxResults=500).execute()
        self.assertEqual([m["id"] for m in result["messages"]],
                         ["m0", "m1", "m2", "m4"])

    def test_fake_raises_on_unimplemented_query_operator(self):
        msgs = FakeMessages(["m0"])
        svc = FakeService(msgs)
        for bad_q in ("in:spam " + TEST_QUERY,
                      "label:foo " + TEST_QUERY,
                      "from:example.com " + TEST_QUERY,
                      "has:attachment " + TEST_QUERY):
            with self.assertRaises(NotImplementedError, msg=bad_q):
                svc.users().messages().list(
                    userId="me", q=bad_q, maxResults=500)

    def test_fake_raises_on_unimplemented_label(self):
        msgs = FakeMessages(["m0"])
        svc = FakeService(msgs)
        with self.assertRaises(NotImplementedError):
            svc.users().messages().batchModify(
                userId="me", body={"ids": ["m0"],
                                   "addLabelIds": ["STARRED"]}).execute()


class KillMidListMessages(FakeMessages):
    """Simulates a kill after page 1 was checkpointed: the 2nd list call
    fails with a non-retryable error."""

    def list(self, userId, q, maxResults, pageToken=None):
        req = super().list(userId, q, maxResults, pageToken=pageToken)
        if len(self.list_calls) == 2:
            def _boom():
                raise _FakeHttpError(400, "simulated kill mid-list")
            return FakeRequest(_boom)
        return req


class KillMidTrashMessages(FakeMessages):
    """Simulates a kill after batch 1 committed: the 2nd batchModify fails
    with a non-retryable error before committing."""

    def batchModify(self, userId, body):
        req = super().batchModify(userId, body)
        if len(self.modify_calls) == 2:
            def _boom():
                raise _FakeHttpError(400, "simulated kill mid-trash")
            return FakeRequest(_boom)
        return req


class ResumeMatrixTests(unittest.TestCase):
    """Crash-mid-run + resume matrix (report §5.1): kill mid-list, kill
    mid-trash, and resume after a completed checkpoint, run as one test."""

    def test_resume_matrix(self):
        with tempfile.TemporaryDirectory() as d:
            tmpdir = Path(d)

            # (1) Kill mid-list: page 1 checkpointed, killed before page 2.
            with self.subTest("kill mid-list"):
                ids = [f"m{i}" for i in range(1200)]
                ckpt = tmpdir / "ckpt-list.json"
                dying = FakeService(KillMidListMessages(ids))
                with self.assertRaises(_FakeHttpError):
                    fp.list_ids(dying, TEST_QUERY, ckpt)
                # Page 1 (500 IDs) is checkpointed with a nextPageToken.
                saved = json.loads(ckpt.read_text(encoding="utf-8"))
                self.assertEqual(len(saved["ids"]), 500)
                self.assertEqual(saved["nextPageToken"], "500")
                self.assertEqual(saved["state"],
                                 fp.RunState.LISTING.value)
                # Resume with a fresh service: pages are not re-fetched.
                resumed = FakeService(FakeMessages(ids))
                got = fp.list_ids(resumed, TEST_QUERY, ckpt)
                self.assertEqual(got, ids)
                self.assertEqual(len(got), len(set(got)),
                                 "an ID was listed twice")
                tokens = [c[2] for c in resumed._messages.list_calls
                          if c[0] == TEST_QUERY]
                self.assertEqual(tokens, ["500", "1000"],
                                 "resume re-fetched a page")
                # The resume also ran the was_inbox capture pass, and the
                # checkpoint now records the pre-trash Inbox set.
                inbox_calls = [c for c in resumed._messages.list_calls
                               if c[0].startswith("in:inbox")]
                self.assertEqual(len(inbox_calls), 3)
                self.assertEqual(
                    json.loads(ckpt.read_text(encoding="utf-8"))["was_inbox"],
                    sorted(ids))
                self.assertEqual(
                    json.loads(ckpt.read_text(encoding="utf-8"))["state"],
                    fp.RunState.LIST_COMPLETE.value)

            # (2) Kill mid-trash: batch 1 committed, killed before batch 2.
            with self.subTest("kill mid-trash"):
                ids = [f"m{i}" for i in range(2500)]
                msgs = KillMidTrashMessages(ids)
                svc = FakeService(msgs)
                manifest_path = tmpdir / "manifest.json"
                fp.write_manifest(TEST_QUERY, ids, manifest_path)
                manifest_before = manifest_path.read_bytes()
                with mock.patch.object(fp, "PACE_SECONDS", 0):
                    with self.assertRaises(_FakeHttpError):
                        fp.trash_ids(svc, ids)
                    self.assertEqual(len(msgs.trashed), 1000,
                                     "batch 1 should have committed")
                    # Resume: re-trash the whole manifest. The already-
                    # trashed batch is re-applied harmlessly (idempotent).
                    fp.trash_ids(svc, ids)
                self.assertEqual(len(msgs.trashed), 2500)
                self.assertEqual(msgs.trashed, set(ids))
                self.assertEqual(manifest_path.read_bytes(), manifest_before,
                                 "manifest changed across the resume")
                batch1 = [c for c in msgs.modify_calls
                          if c["ids"] == ids[:1000]]
                self.assertEqual(len(batch1), 2,
                                 "batch 1 was not re-trashed on resume")

            # (3) Resume after a completed checkpoint: the whole run
            # exits immediately with zero API calls, "already complete".
            with self.subTest("resume after completed checkpoint"):
                ids = [f"m{i}" for i in range(1200)]
                msgs = FakeMessages(ids)
                svc = FakeService(msgs)
                with (mock.patch.object(fp, "HERE", tmpdir),
                      mock.patch.object(fp, "get_service") as mock_gs,
                      mock.patch.object(fp, "PACE_SECONDS", 0)):
                    mock_gs.return_value = svc
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = fp.main(["--window", "w1", "--yes"])
                    self.assertEqual(rc, 0)
                    ckpt = tmpdir / "checkpoint-w1-personal.json"
                    self.assertEqual(
                        json.loads(ckpt.read_text(encoding="utf-8"))["state"],
                        fp.RunState.COMPLETE.value)
                    calls_before = (len(msgs.list_calls),
                                    len(msgs.modify_calls))
                    mock_gs.reset_mock()
                    out2 = io.StringIO()
                    with redirect_stdout(out2):
                        rc2 = fp.main(["--window", "w1", "--yes"])
                    self.assertEqual(rc2, 0)
                    self.assertIn("already complete", out2.getvalue())
                    mock_gs.assert_not_called()
                    self.assertEqual((len(msgs.list_calls),
                                      len(msgs.modify_calls)), calls_before,
                                     "resume-after-complete made API calls")

    def test_checkpoint_write_is_atomic(self):
        """Kill during the checkpoint write itself: the file holds either
        the old or the new value, never garbage (temp file + rename)."""
        with tempfile.TemporaryDirectory() as d:
            ckpt = Path(d) / "ckpt.json"
            v1 = {"query": TEST_QUERY, "ids": ["m0"], "nextPageToken": "500",
                  "state": fp.RunState.LISTING.value}
            fp.save_checkpoint(ckpt, v1)
            v1_bytes = ckpt.read_bytes()
            v2 = {"query": TEST_QUERY, "ids": ["m0", "m1"],
                  "nextPageToken": None,
                  "state": fp.RunState.LIST_COMPLETE.value}
            # Crash between the temp write and the rename.
            with mock.patch("os.replace",
                            side_effect=OSError("simulated crash")):
                with self.assertRaises(OSError):
                    fp.save_checkpoint(ckpt, v2)
            self.assertEqual(ckpt.read_bytes(), v1_bytes,
                             "failed write corrupted the checkpoint")
            self.assertEqual(json.loads(v1_bytes), v1)
            self.assertEqual(list(Path(d).iterdir()), [ckpt],
                             "stray temp file left behind")
            # A successful write replaces the value cleanly.
            fp.save_checkpoint(ckpt, v2)
            self.assertEqual(json.loads(ckpt.read_text(encoding="utf-8")),
                             v2)
            # A torn/garbage checkpoint is never mistaken for COMPLETE:
            # the list restarts from page 1.
            ckpt.write_text("{garbage", encoding="utf-8")
            ids = [f"m{i}" for i in range(5)]
            got = fp.list_ids(FakeService(FakeMessages(ids)), TEST_QUERY,
                              ckpt)
            self.assertEqual(got, ids)


class VersionTests(unittest.TestCase):
    def test_version_flag_prints_version_and_feature_flags(self):
        out = io.StringIO()
        with redirect_stdout(out):
            with self.assertRaises(SystemExit) as cm:
                fp.main(["--version"])
        self.assertEqual(cm.exception.code, 0)
        text = out.getvalue()
        self.assertIn(fp.__version__, text)
        self.assertIn("rollback-intersection: yes", text)
        self.assertIn("gating: round-6", text)


if __name__ == "__main__":
    unittest.main()
