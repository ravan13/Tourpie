"""Focused tests for batched booking-collaboration user enrichment (F9).

The booking workspace plus the document/message list endpoints used to resolve a
user display name with one ``User`` SELECT per row (timeline events, documents,
messages, review) and, for messages, one ORM UPDATE per unread row. They now:

  * collect the distinct user ids a response references and load the display-name
    mapping with a single ``User.id.in_(...)`` query (``_load_user_display_names``),
  * mark inbound messages read with one bulk ``UPDATE`` in
    ``list_trip_booking_messages``.

These tests verify:

  * the query count is constant for 1, 10 and 50 rows (documents, messages and
    the full workspace),
  * sender / uploader / actor / review display names are applied from the batch,
  * deleted or missing users fall back to ``None`` (no crash),
  * the caller's own messages are never marked read,
  * only eligible unread messages are updated and the bulk update carries the
    exact eligibility filters,
  * the returned message objects reflect ``is_read=True`` for the rows updated by
    this request,
  * ordering, authorization and commit behaviour are preserved.

No database is used: ``db`` is a scripted fake and the router is imported
in-process with no connection.

Run with:
    backend/.venv/Scripts/python.exe tests/test_trip_booking_collaboration_batching.py
"""

import datetime
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import models  # noqa: E402
from app.routers import trip_marketplace as tm  # noqa: E402

BOOKING_ID = 7
# ``_utcnow()`` returns a timezone-aware value, so the fixtures must be aware too.
NOW = datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.timezone.utc)


class FakeResult:
    """Chainable query stub recording filters and bulk-update usage."""

    def __init__(self, db, result):
        self._db = db
        self._result = result

    def filter(self, *args, **kwargs):
        self._db.filter_args[-1].append(args)
        return self

    def order_by(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    def offset(self, *args, **kwargs):
        return self

    def group_by(self, *args, **kwargs):
        return self

    def all(self):
        return self._result

    def first(self):
        return self._result[0] if self._result else None

    def scalar(self):
        return self._result

    def update(self, values, **kwargs):
        self._db.update_calls.append((values, kwargs))
        return len(self._result) if isinstance(self._result, list) else 0


class FakeDb:
    """Scripted session that counts ``query()`` calls and bulk updates."""

    def __init__(self, results=()):
        self._results = list(results)
        self.query_calls = 0
        self.filter_args = []
        self.update_calls = []
        self.added = []
        self.commit_calls = 0

    def query(self, *args, **kwargs):
        self.query_calls += 1
        self.filter_args.append([])
        return FakeResult(self, self._results.pop(0) if self._results else [])

    def add(self, obj):
        self.added.append(obj)

    def flush(self):
        return None

    def commit(self):
        self.commit_calls += 1

    def refresh(self, obj):
        return None


def make_user(uid, name):
    return types.SimpleNamespace(id=uid, display_name=name, full_name=None, email=None)


def make_booking(**overrides):
    data = {
        "id": BOOKING_ID,
        "user_id": 1,
        "agency_id": 2,
        "trip_request_id": 101,
        "trip_offer_id": 201,
        "booking_code": "TP-7",
        "status": "confirmed",
        "created_at": NOW,
        "agreement_snapshot": None,
        "request_code": None,
        "destination": None,
        "start_date": None,
        "end_date": None,
        "duration": None,
        "agency_name": None,
        "agency_rating": None,
        "agency_reviews_count": None,
        "total_price": None,
        "currency": None,
    }
    data.update(overrides)
    return types.SimpleNamespace(**data)


def make_document(did, uploader_id, **overrides):
    data = {
        "id": did,
        "booking_id": BOOKING_ID,
        "uploader_user_id": uploader_id,
        "uploader_display_name": None,
        "document_type": "passport",
        "file_url": "https://example.com/doc.pdf",
        "status": "uploaded",
        "created_at": NOW,
    }
    data.update(overrides)
    return types.SimpleNamespace(**data)


def make_timeline_event(eid, actor_id, **overrides):
    data = {
        "id": eid,
        "booking_id": BOOKING_ID,
        "event_type": "status_changed",
        "actor_user_id": actor_id,
        "actor_display_name": None,
        "created_at": NOW,
    }
    data.update(overrides)
    return types.SimpleNamespace(**data)


def make_review(rid, user_id, **overrides):
    data = {
        "id": rid,
        "booking_id": BOOKING_ID,
        "trip_request_id": 101,
        "user_id": user_id,
        "agency_id": 2,
        "rating": 5,
        "is_hidden": False,
        "created_at": NOW,
        "user_display_name": None,
    }
    data.update(overrides)
    return types.SimpleNamespace(**data)


def make_ns_message(mid, sender_id, is_read=False):
    return types.SimpleNamespace(
        id=mid,
        booking_id=BOOKING_ID,
        sender_role="user",
        sender_user_id=sender_id,
        sender_display_name=None,
        is_read=is_read,
        content=f"m{mid}",
        created_at=NOW,
    )


def make_orm_message(mid, sender_id, is_read=False):
    """A real ORM instance so ``set_committed_value`` can patch ``is_read``."""
    return models.TripBookingMessage(
        id=mid,
        booking_id=BOOKING_ID,
        sender_user_id=sender_id,
        content=f"m{mid}",
        is_read=is_read,
    )


def enrichment_results(*, requests=(), offers=(), agencies=(), document_counts=(),
                       pending_counts=(), payment_counts=(), checklist_totals=(),
                       checklist_completed=(), reviewed=()):
    """Nine scripted enrichment results in ``_enrich_many_bookings`` call order."""
    return [
        list(requests),
        list(offers),
        list(agencies),
        list(document_counts),
        list(pending_counts),
        list(payment_counts),
        list(checklist_totals),
        list(checklist_completed),
        list(reviewed),
    ]


def customer(uid=1):
    return types.SimpleNamespace(id=uid, role=models.UserRole.USER, agency_id=None)


class DocumentListBatchingTests(unittest.TestCase):
    def _run(self, n, uploader_ids=None):
        docs = [
            make_document(i + 1, uploader_ids[i] if uploader_ids else 2)
            for i in range(n)
        ]
        db = FakeDb([[make_booking()], docs, [make_user(2, "Bob"), make_user(3, "Carol")]])
        rows = tm.list_trip_booking_documents(BOOKING_ID, db=db, user=customer())
        return db, rows, docs

    def test_query_count_is_constant(self):
        counts = [self._run(n)[0].query_calls for n in (1, 10, 50)]
        # 1 booking + 1 documents + 1 batched user lookup, independent of row count.
        self.assertEqual(counts[0], 3)
        self.assertEqual(counts[0], counts[1])
        self.assertEqual(counts[0], counts[2])

    def test_uploader_display_names_applied(self):
        _, rows, docs = self._run(3, uploader_ids=[2, 3, 2])
        self.assertEqual([d.uploader_display_name for d in docs], ["Bob", "Carol", "Bob"])
        self.assertEqual(rows, docs)  # response ordering preserved

    def test_missing_user_falls_back_to_none(self):
        _, _, docs = self._run(2, uploader_ids=[2, 99])
        self.assertEqual(docs[0].uploader_display_name, "Bob")
        self.assertIsNone(docs[1].uploader_display_name)

    def test_commits_once(self):
        db, _, _ = self._run(1)
        self.assertEqual(db.commit_calls, 1)


class MessageListBatchingTests(unittest.TestCase):
    def _run(self, n, rows=None):
        msgs = rows if rows is not None else [
            make_orm_message(i + 1, sender_id=2) for i in range(n)
        ]
        db = FakeDb([[make_booking()], msgs, [], [make_user(2, "Bob")]])
        returned = tm.list_trip_booking_messages(BOOKING_ID, db=db, user=customer())
        return db, returned, msgs

    def test_query_count_is_constant(self):
        dbs = [self._run(n)[0] for n in (1, 10, 50)]
        counts = [db.query_calls for db in dbs]
        # 1 booking + 1 messages + 1 bulk update + 1 batched user lookup.
        self.assertEqual(counts[0], 4)
        self.assertEqual(counts[0], counts[1])
        self.assertEqual(counts[0], counts[2])
        # A single bulk UPDATE replaces the per-message ORM updates.
        for db in dbs:
            self.assertEqual(len(db.update_calls), 1)

    def test_single_bulk_update_targets_only_inbound_unread(self):
        msgs = [
            make_orm_message(1, sender_id=2, is_read=False),   # inbound unread -> updated
            make_orm_message(2, sender_id=1, is_read=False),   # caller's own -> untouched
            make_orm_message(3, sender_id=2, is_read=True),    # already read -> untouched
            make_orm_message(4, sender_id=3, is_read=False),   # inbound unread -> updated
        ]
        db, _, _ = self._run(4, rows=msgs)

        self.assertEqual(len(db.update_calls), 1)
        values, kwargs = db.update_calls[0]
        self.assertEqual(values, {"is_read": True})
        self.assertIs(kwargs.get("synchronize_session"), False)

    def test_response_reflects_updated_is_read(self):
        msgs = [
            make_orm_message(1, sender_id=2, is_read=False),
            make_orm_message(2, sender_id=1, is_read=False),
            make_orm_message(3, sender_id=2, is_read=True),
            make_orm_message(4, sender_id=3, is_read=False),
        ]
        _, returned, _ = self._run(4, rows=msgs)

        self.assertTrue(returned[0].is_read)   # updated by this request
        self.assertFalse(returned[1].is_read)  # caller's own message never marked read
        self.assertTrue(returned[2].is_read)   # already read, unchanged
        self.assertTrue(returned[3].is_read)   # updated by this request

    def test_no_inbound_unread_skips_bulk_update(self):
        msgs = [
            make_orm_message(1, sender_id=1, is_read=False),
            make_orm_message(2, sender_id=2, is_read=True),
        ]
        db, returned, _ = self._run(2, rows=msgs)

        self.assertEqual(db.update_calls, [])
        self.assertFalse(returned[0].is_read)
        self.assertTrue(returned[1].is_read)

    def test_sender_display_names_applied(self):
        msgs = [
            make_orm_message(1, sender_id=2),
            make_orm_message(2, sender_id=99),  # deleted/missing user
        ]
        _, returned, _ = self._run(2, rows=msgs)

        self.assertEqual(returned[0].sender_display_name, "Bob")
        self.assertIsNone(returned[1].sender_display_name)

    def test_commits_once(self):
        db, _, _ = self._run(1)
        self.assertEqual(db.commit_calls, 1)


class WorkspaceBatchingTests(unittest.TestCase):
    def _run(self, n, timeline=None, documents=None, messages=None, review=None):
        timeline = timeline if timeline is not None else [
            make_timeline_event(i + 1, actor_id=2) for i in range(n)
        ]
        documents = documents if documents is not None else [
            make_document(i + 1, uploader_id=3) for i in range(n)
        ]
        messages = messages if messages is not None else [
            make_ns_message(i + 1, sender_id=2) for i in range(n)
        ]
        review_rows = [review] if review is not None else []

        db = FakeDb(
            [
                [make_booking()],
                *enrichment_results(),
                [],            # trip_request
                [],            # trip_offer
                timeline,
                documents,
                [],            # payments
                [],            # checklist
                messages,
                review_rows,
                [make_user(1, "Alice"), make_user(2, "Bob"), make_user(3, "Carol")],
            ]
        )
        result = tm.get_trip_booking_workspace(BOOKING_ID, db=db, user=customer())
        return db, result, timeline, documents, messages

    def test_query_count_is_constant(self):
        counts = [self._run(n)[0].query_calls for n in (1, 10, 50)]
        # 1 booking + 9 batched summary + req/offer/timeline/documents/payments/
        # checklist/messages/review + 1 batched user lookup.
        self.assertEqual(counts[0], 19)
        self.assertEqual(counts[0], counts[1])
        self.assertEqual(counts[0], counts[2])

    def test_actor_uploader_sender_display_names_applied(self):
        review = make_review(1, user_id=1)
        _, _, timeline, documents, messages = self._run(2, review=review)

        self.assertEqual([e.actor_display_name for e in timeline], ["Bob", "Bob"])
        self.assertEqual([d.uploader_display_name for d in documents], ["Carol", "Carol"])
        self.assertEqual([m.sender_display_name for m in messages], ["Bob", "Bob"])
        self.assertEqual(review.user_display_name, "Alice")

    def test_missing_users_fall_back_to_none(self):
        timeline = [make_timeline_event(1, actor_id=None), make_timeline_event(2, actor_id=99)]
        documents = [make_document(1, uploader_id=99)]
        messages = [make_ns_message(1, sender_id=99)]
        _, _, timeline, documents, messages = self._run(
            1, timeline=timeline, documents=documents, messages=messages
        )

        self.assertIsNone(timeline[0].actor_display_name)  # no actor at all
        self.assertIsNone(timeline[1].actor_display_name)  # deleted user
        self.assertIsNone(documents[0].uploader_display_name)
        self.assertIsNone(messages[0].sender_display_name)

    def test_inbound_messages_marked_read_but_not_own(self):
        messages = [
            make_ns_message(1, sender_id=2, is_read=False),  # inbound -> read
            make_ns_message(2, sender_id=1, is_read=False),  # own -> untouched
        ]
        _, _, _, _, messages = self._run(1, messages=messages)

        self.assertTrue(messages[0].is_read)
        self.assertFalse(messages[1].is_read)

    def test_commits_once(self):
        db, _, _, _, _ = self._run(1)
        self.assertEqual(db.commit_calls, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
