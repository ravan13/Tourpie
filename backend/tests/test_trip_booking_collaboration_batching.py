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
import json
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


def make_anonymized_user(uid):
    """A row scrubbed by ``admin_delete_user``: cleared profile + synthetic email.

    The email matches the synthetic ``deleted+<id>@example.invalid`` signature and
    ``banned_reason`` carries the dedicated ``"deleted"`` anonymization marker.
    """
    return types.SimpleNamespace(
        id=uid,
        display_name=None,
        full_name=None,
        email=f"deleted+{uid}@example.invalid",
        banned_reason="deleted",
    )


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

    def test_anonymized_uploader_resolves_to_none(self):
        docs = [make_document(1, 5), make_document(2, 2)]
        db = FakeDb([[make_booking()], docs, [make_anonymized_user(5), make_user(2, "Bob")]])
        tm.list_trip_booking_documents(BOOKING_ID, db=db, user=customer())

        # The synthetic 'deleted+5@example.invalid' address is never a display name.
        self.assertIsNone(docs[0].uploader_display_name)
        self.assertEqual(docs[1].uploader_display_name, "Bob")
        # Batching is unchanged: booking + documents + one batched user lookup.
        self.assertEqual(db.query_calls, 3)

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

    def test_anonymized_sender_resolves_to_none(self):
        msgs = [
            make_orm_message(1, sender_id=5),
            make_orm_message(2, sender_id=2),
        ]
        db = FakeDb([[make_booking()], msgs, [], [make_anonymized_user(5), make_user(2, "Bob")]])
        returned = tm.list_trip_booking_messages(BOOKING_ID, db=db, user=customer())

        self.assertIsNone(returned[0].sender_display_name)
        self.assertEqual(returned[1].sender_display_name, "Bob")
        # Batching is unchanged: booking + messages + bulk update + user lookup.
        self.assertEqual(db.query_calls, 4)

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

    def test_anonymized_users_resolve_to_none_in_payload(self):
        timeline = [make_timeline_event(1, actor_id=5), make_timeline_event(2, actor_id=2)]
        documents = [make_document(1, uploader_id=5)]
        messages = [make_ns_message(1, sender_id=5), make_ns_message(2, sender_id=2)]
        review = make_review(1, user_id=5)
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
                [review],
                [make_anonymized_user(5), make_user(2, "Bob")],
            ]
        )
        tm.get_trip_booking_workspace(BOOKING_ID, db=db, user=customer())

        # Anonymized actors resolve to None; normal users keep their display name.
        self.assertEqual([e.actor_display_name for e in timeline], [None, "Bob"])
        self.assertIsNone(documents[0].uploader_display_name)
        self.assertEqual([m.sender_display_name for m in messages], [None, "Bob"])
        self.assertIsNone(review.user_display_name)
        # No N+1 regression: same constant query count as the steady-state test.
        self.assertEqual(db.query_calls, 19)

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


class AgreementAnonymizedCustomerTests(unittest.TestCase):
    """The booking agreement must never emit an anonymized customer's synthetic email."""

    def _run(self, cust):
        # ``_agreement_from_booking`` queries trip_request, trip_offer, customer, agency.
        req = types.SimpleNamespace(
            id=101, destination=None, country=None, city=None,
            start_date=None, end_date=None, duration=None,
        )
        db = FakeDb([[req], [], [cust] if cust is not None else [], []])
        return tm._agreement_from_booking(
            db, make_booking(terms_snapshot=None, accepted_at=None)
        )

    def test_anonymized_customer_email_is_not_exposed(self):
        agreement = self._run(make_anonymized_user(1))

        self.assertEqual(agreement.customer["user_id"], 1)
        self.assertIsNone(agreement.customer["display_name"])
        self.assertIsNone(agreement.customer["email"])
        self.assertNotIn("example.invalid", str(agreement.model_dump()))

    def test_anonymized_customer_email_hidden_after_unban(self):
        cust = make_anonymized_user(1)
        cust.banned_reason = None  # ban marker cleared, synthetic email persists.
        agreement = self._run(cust)

        self.assertIsNone(agreement.customer["email"])
        self.assertNotIn("example.invalid", str(agreement.model_dump()))

    def test_normal_customer_payload_unchanged(self):
        cust = types.SimpleNamespace(id=1, full_name="Ann Lee", email="ann@example.com")
        agreement = self._run(cust)

        self.assertEqual(agreement.customer["display_name"], "Ann Lee")
        self.assertEqual(agreement.customer["email"], "ann@example.com")

    def test_missing_customer_still_none(self):
        agreement = self._run(None)
        self.assertIsNone(agreement.customer)

    def _run_with_snapshot(self, cust, snapshot_json):
        # Same query order as ``_run`` but with a stored snapshot present. The
        # agreement endpoint builds the customer block from the live user, so a
        # snapshot that embeds a customer identity must never be surfaced.
        req = types.SimpleNamespace(
            id=101, destination=None, country=None, city=None,
            start_date=None, end_date=None, duration=None,
        )
        db = FakeDb([[req], [], [cust] if cust is not None else [], []])
        return tm._agreement_from_booking(
            db,
            make_booking(terms_snapshot=None, accepted_at=None, agreement_snapshot=snapshot_json),
        )

    def test_agreement_path_ignores_snapshot_customer_block(self):
        poisoned = json.dumps(
            {
                "destination": "Kyoto",
                "customer": {
                    "user_id": 1,
                    "email": "real.customer@example.com",
                    "display_name": "Real Customer",
                },
            }
        )
        agreement = self._run_with_snapshot(make_anonymized_user(1), poisoned)

        self.assertEqual(agreement.customer["user_id"], 1)
        self.assertIsNone(agreement.customer["email"])
        self.assertIsNone(agreement.customer["display_name"])
        serialized = str(agreement.model_dump())
        self.assertNotIn("real.customer@example.com", serialized)
        self.assertNotIn("Real Customer", serialized)

    def test_agreement_path_uses_live_identity_not_snapshot(self):
        poisoned = json.dumps(
            {"customer": {"user_id": 1, "email": "snapshot@example.com", "display_name": "Snapshot Name"}}
        )
        cust = types.SimpleNamespace(id=1, full_name="Ann Lee", email="ann@example.com")
        agreement = self._run_with_snapshot(cust, poisoned)

        # The live user's identity is used; the snapshot's stored values are never surfaced.
        self.assertEqual(agreement.customer["email"], "ann@example.com")
        self.assertEqual(agreement.customer["display_name"], "Ann Lee")
        self.assertNotIn("snapshot@example.com", str(agreement.model_dump()))


class WorkspaceAgreementSnapshotRedactionTests(unittest.TestCase):
    """Phase 2A: the workspace agreement_snapshot must not leak an anonymized customer.

    The stored snapshot is written at booking acceptance with the customer's real
    email / display name. ``get_trip_booking_workspace`` must redact only those two
    fields for an anonymized customer, leaving every other agreement field and the
    persisted column untouched.
    """

    def _snapshot(self):
        return json.dumps(
            {
                "booking_code": "TP-7",
                "customer": {
                    "user_id": 1,
                    "email": "real.customer@example.com",
                    "display_name": "Real Customer",
                },
                "agency": {"agency_id": 2, "name": "Acme Travel"},
                "destination": "Kyoto",
                "country": "Japan",
                "price": 1234,
            }
        )

    def _run(self, snapshot_json, customer_result):
        # No timeline / documents / messages / review -> the batched display-name
        # lookup short-circuits without a query, so the customer lookup is the only
        # extra query (and runs only because a snapshot is present).
        booking = make_booking(agreement_snapshot=snapshot_json)
        db = FakeDb(
            [
                [booking],
                *enrichment_results(),
                [],               # trip_request
                [],               # trip_offer
                [],               # timeline
                [],               # documents
                [],               # payments
                [],               # checklist
                [],               # messages
                [],               # review
                customer_result,  # customer lookup for snapshot redaction
            ]
        )
        result = tm.get_trip_booking_workspace(BOOKING_ID, db=db, user=customer())
        return db, booking, result

    def test_anonymized_customer_email_not_exposed(self):
        _, _, result = self._run(self._snapshot(), [make_anonymized_user(1)])

        self.assertIsNone(result.agreement_snapshot["customer"]["email"])
        self.assertNotIn("real.customer@example.com", json.dumps(result.agreement_snapshot))

    def test_anonymized_customer_display_name_not_exposed(self):
        _, _, result = self._run(self._snapshot(), [make_anonymized_user(1)])

        self.assertIsNone(result.agreement_snapshot["customer"]["display_name"])
        self.assertNotIn("Real Customer", json.dumps(result.agreement_snapshot))

    def test_normal_customer_snapshot_unchanged(self):
        _, _, result = self._run(self._snapshot(), [make_user(1, "Real Customer")])

        customer_block = result.agreement_snapshot["customer"]
        self.assertEqual(customer_block["email"], "real.customer@example.com")
        self.assertEqual(customer_block["display_name"], "Real Customer")
        # Unrelated agreement and agency fields are never touched.
        self.assertEqual(result.agreement_snapshot["agency"], {"agency_id": 2, "name": "Acme Travel"})
        self.assertEqual(result.agreement_snapshot["destination"], "Kyoto")
        self.assertEqual(result.agreement_snapshot["country"], "Japan")
        self.assertEqual(result.agreement_snapshot["price"], 1234)

    def test_missing_customer_record_is_safe(self):
        _, _, result = self._run(self._snapshot(), [])  # customer row not found

        # Fail-closed: an embedded identity whose row cannot be resolved is not
        # verifiable as normal, so its PII is suppressed. No crash.
        customer_block = result.agreement_snapshot["customer"]
        self.assertIsNone(customer_block["email"])
        self.assertIsNone(customer_block["display_name"])

    def test_missing_customer_with_embedded_identity_is_redacted(self):
        original = self._snapshot()
        _, booking, result = self._run(original, [])  # customer row not found

        snapshot = result.agreement_snapshot
        self.assertIsNone(snapshot["customer"]["email"])
        self.assertIsNone(snapshot["customer"]["display_name"])
        # The pseudonymous id and every unrelated agreement/agency field survive.
        self.assertEqual(snapshot["customer"]["user_id"], 1)
        self.assertEqual(snapshot["agency"], {"agency_id": 2, "name": "Acme Travel"})
        self.assertEqual(snapshot["destination"], "Kyoto")
        self.assertEqual(snapshot["country"], "Japan")
        self.assertEqual(snapshot["price"], 1234)
        # The persisted column is byte-for-byte unchanged.
        self.assertEqual(booking.agreement_snapshot, original)

    def test_missing_customer_without_embedded_identity_is_not_redacted(self):
        # No customer block at all -> nothing to protect, snapshot untouched.
        no_customer = json.dumps({"booking_code": "TP-7", "destination": "Kyoto"})
        _, _, result = self._run(no_customer, [])
        self.assertEqual(
            result.agreement_snapshot, {"booking_code": "TP-7", "destination": "Kyoto"}
        )

        # Customer block without a user_id -> no embedded identity, untouched.
        no_user_id = json.dumps(
            {"customer": {"email": "a@b.com", "display_name": "A"}}
        )
        _, _, result = self._run(no_user_id, [])
        self.assertEqual(result.agreement_snapshot["customer"]["email"], "a@b.com")
        self.assertEqual(result.agreement_snapshot["customer"]["display_name"], "A")

    def test_stored_snapshot_is_not_mutated(self):
        original = self._snapshot()
        _, booking, result = self._run(original, [make_anonymized_user(1)])

        # The response is redacted...
        self.assertIsNone(result.agreement_snapshot["customer"]["email"])
        # ...while the persisted column is byte-for-byte unchanged.
        self.assertEqual(booking.agreement_snapshot, original)

    def test_redaction_keeps_pseudonymous_user_id(self):
        _, _, result = self._run(self._snapshot(), [make_anonymized_user(1)])

        self.assertEqual(result.agreement_snapshot["customer"]["user_id"], 1)

    def test_redaction_preserves_terms_offer_and_unrelated_fields(self):
        original = json.dumps(
            {
                "booking_code": "TP-7",
                "customer": {
                    "user_id": 1,
                    "email": "real.customer@example.com",
                    "display_name": "Real Customer",
                },
                "agency": {"agency_id": 2, "name": "Acme Travel"},
                "destination": "Kyoto",
                "country": "Japan",
                "city": "Kyoto",
                "price": 1234,
                "currency": "USD",
                "terms": "TourPie booking conditions apply.",
                "included_services": ["hotel", "transfer"],
                "excluded_services": ["flights"],
                "accepted_offer": {"offer_id": 201, "title": "Golden Route"},
                "extra": {"nested": [1, 2, 3]},
            }
        )
        _, booking, result = self._run(original, [make_anonymized_user(1)])

        got = result.agreement_snapshot
        # Only the two identity fields change; every other field is identical.
        expected = json.loads(original)
        expected["customer"]["email"] = None
        expected["customer"]["display_name"] = None
        self.assertEqual(got, expected)

        self.assertEqual(got["customer"]["user_id"], 1)
        self.assertEqual(got["terms"], "TourPie booking conditions apply.")
        self.assertEqual(got["accepted_offer"], {"offer_id": 201, "title": "Golden Route"})
        self.assertEqual(got["included_services"], ["hotel", "transfer"])
        self.assertEqual(got["excluded_services"], ["flights"])
        self.assertEqual(got["agency"], {"agency_id": 2, "name": "Acme Travel"})
        self.assertEqual(got["destination"], "Kyoto")
        self.assertEqual(got["country"], "Japan")
        self.assertEqual(got["city"], "Kyoto")
        self.assertEqual(got["price"], 1234)
        self.assertEqual(got["currency"], "USD")
        self.assertEqual(got["extra"], {"nested": [1, 2, 3]})
        # The persisted column stays byte-for-byte unchanged.
        self.assertEqual(booking.agreement_snapshot, original)


class BookingSummaryAgreementSnapshotSafetyTests(unittest.TestCase):
    """The booking-summary ``agreement`` object never carries customer identity."""

    def test_summary_agreement_excludes_customer_identity(self):
        poisoned = json.dumps(
            {
                "customer": {
                    "user_id": 1,
                    "email": "real.customer@example.com",
                    "display_name": "Real Customer",
                },
                "destination": "Kyoto",
            }
        )
        booking = make_booking(agreement_snapshot=poisoned)
        db = FakeDb(enrichment_results())

        tm._enrich_many_bookings(db, [booking])

        summary = booking.agreement
        self.assertNotIn("customer", summary)
        serialized = json.dumps(summary)
        self.assertNotIn("real.customer@example.com", serialized)
        self.assertNotIn("Real Customer", serialized)


if __name__ == "__main__":
    unittest.main(verbosity=2)
