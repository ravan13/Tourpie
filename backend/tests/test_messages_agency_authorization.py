"""Step 6E authorization tests for the messages router agency operations.

Before Step 6E the router's ``_is_agency_user`` helper trusted only
``user.role`` and a non-empty ``user.agency_id``: it never looked the agency up
and never checked the canonical ``active`` status, so ``pending`` / ``rejected``
/ ``suspended`` / ``deleted`` / missing agencies kept reading and sending
messages. Step 6E routes every agency-side operation through the shared
``require_approved_agency`` dependency (via the local ``_require_agency_id``
helper):

  * the caller must hold the ``agency`` role and own an existing agency whose
    canonical status is ``active``;
  * conversation ownership is verified through the authoritative
    ``conversations.agency_id`` relationship and messages through their parent
    conversation;
  * any client-supplied agency id / participant claim is ignored.

Admins are (and remain) denied on every messages route — no admin access is
granted. Customers keep access to their own conversations and messages only.

Phase 6 (conversation authorization and notification guards) adds the
active-agency invariant on top of Step 6E:

  * ``create_conversation`` may only open a conversation with a canonically
    ``active`` agency; a non-active agency is indistinguishable from a missing
    one (HTTP 404) so its status is never revealed;
  * a customer message only notifies the agency's users while that agency is
    active, so a suspended / pending / rejected / deleted agency is never
    notified — while message persistence and the customer's own history stay
    untouched.

A real in-memory SQLite database is used (no hosted/production connection) and
the router handlers are invoked directly in-process.

Run with:
    backend/.venv/Scripts/python.exe tests/test_messages_agency_authorization.py
"""

import datetime
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, deps, models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import messages as msg  # noqa: E402

PASSWORD = "StrongPass1"
UTC = datetime.timezone.utc

NON_ACTIVE_STATUSES = (
    models.AgencyStatus.PENDING.value,
    models.AgencyStatus.REJECTED.value,
    models.AgencyStatus.SUSPENDED.value,
    models.AgencyStatus.DELETED.value,
)


def dependency_calls(dependant):
    calls = []
    for dep in dependant.dependencies:
        calls.append(dep.call)
        calls.extend(dependency_calls(dep))
    return calls


class MessagesAuthorizationBase(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        self.Session = sessionmaker(
            bind=engine, autoflush=False, autocommit=False, expire_on_commit=False
        )
        self.db = self.Session()
        self.addCleanup(self.db.close)
        self._seq = 0

    def _next(self):
        self._seq += 1
        return self._seq

    # -- fixtures ---------------------------------------------------------
    def seed_user(self, email, role, agency_id=None):
        user = models.User(
            email=email,
            hashed_password=auth.get_password_hash(PASSWORD),
            full_name=email.split("@")[0],
            role=role,
            agency_id=agency_id,
            is_verified=True,
            is_email_verified=True,
        )
        self.db.add(user)
        self.db.commit()
        self.db.refresh(user)
        return user

    def seed_agency(self, status=models.AgencyStatus.ACTIVE.value, name="Agency"):
        seq = self._next()
        agency = models.Agency(
            name=f"{name} {seq}",
            contact_email=f"agency{seq}@example.com",
            status=status,
        )
        self.db.add(agency)
        self.db.commit()
        self.db.refresh(agency)
        return agency

    def seed_customer(self, role=models.UserRole.USER):
        return self.seed_user(f"customer{self._next()}@example.com", role)

    def seed_agency_user(self, agency_id):
        return self.seed_user(
            f"agency-user{self._next()}@example.com",
            models.UserRole.AGENCY,
            agency_id=agency_id,
        )

    def seed_conversation(self, user_id, agency_id, package_id=None):
        now = datetime.datetime.now(UTC)
        conv = models.Conversation(
            user_id=user_id,
            agency_id=agency_id,
            package_id=package_id,
            created_at=now,
            updated_at=now,
        )
        self.db.add(conv)
        self.db.commit()
        self.db.refresh(conv)
        return conv

    def seed_message(self, conversation_id, sender_role, sender_user_id, content, created_at=None):
        message = models.Message(
            conversation_id=conversation_id,
            sender_role=sender_role,
            sender_user_id=sender_user_id,
            content=content,
            created_at=created_at or datetime.datetime.now(UTC),
        )
        self.db.add(message)
        self.db.commit()
        self.db.refresh(message)
        return message

    def build_world(self, *, agency_status=models.AgencyStatus.ACTIVE.value):
        """A customer, a second customer, an agency (with owner) and a conversation."""
        customer = self.seed_customer()
        other_customer = self.seed_customer()
        agency = self.seed_agency(agency_status)
        owner = self.seed_agency_user(agency.id)
        conv = self.seed_conversation(customer.id, agency.id)
        return types.SimpleNamespace(
            customer=customer, other_customer=other_customer,
            agency=agency, owner=owner, conversation=conv,
        )

    # -- operation sets ---------------------------------------------------
    def agency_ops(self, user, conv):
        return [
            ("list", lambda: msg.list_conversations(user=user, db=self.db)),
            ("messages", lambda: msg.list_messages(conv.id, user=user, db=self.db)),
            ("send", lambda: msg.send_message(conv.id, schemas.MessageCreateRequest(content="hi"), user=user, db=self.db)),
        ]

    def assert_denied(self, checks, status_code, detail):
        for label, fn in checks:
            with self.assertRaises(HTTPException, msg=label) as ctx:
                fn()
            self.assertEqual(ctx.exception.status_code, status_code, label)
            self.assertEqual(ctx.exception.detail, detail, label)


class ActiveAgencyMessagingTests(MessagesAuthorizationBase):
    def test_active_agency_lists_only_its_own_conversations(self):
        mine = self.build_world()
        theirs = self.build_world()

        listed = msg.list_conversations(user=mine.owner, db=self.db)

        self.assertEqual([c.id for c in listed], [mine.conversation.id])
        self.assertNotIn(theirs.conversation.id, [c.id for c in listed])

    def test_active_agency_reads_messages_in_order(self):
        world = self.build_world()
        base = datetime.datetime(2024, 1, 1, tzinfo=UTC)
        self.seed_message(world.conversation.id, models.MessageSenderRole.USER, world.customer.id, "first", base)
        self.seed_message(world.conversation.id, models.MessageSenderRole.AGENCY, world.owner.id, "second", base + datetime.timedelta(minutes=1))
        self.seed_message(world.conversation.id, models.MessageSenderRole.USER, world.customer.id, "third", base + datetime.timedelta(minutes=2))

        rows = msg.list_messages(world.conversation.id, user=world.owner, db=self.db)

        self.assertEqual([m.content for m in rows], ["first", "second", "third"])

    def test_active_agency_sends_message_as_agency_and_notifies_customer(self):
        world = self.build_world()

        sent = msg.send_message(
            world.conversation.id, schemas.MessageCreateRequest(content="  hello  "),
            user=world.owner, db=self.db,
        )

        self.assertEqual(sent.content, "hello")
        self.assertEqual(sent.sender_role, models.MessageSenderRole.AGENCY)
        self.assertEqual(sent.sender_user_id, world.owner.id)

        notes = self.db.query(models.Notification).filter(
            models.Notification.user_id == world.customer.id
        ).all()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0].type, models.NotificationType.MESSAGE)
        self.assertIn(f"conversation={world.conversation.id}", notes[0].link_url)


class NonActiveAgencyDeniedTests(MessagesAuthorizationBase):
    def test_non_active_agencies_are_denied_every_operation(self):
        for status_value in NON_ACTIVE_STATUSES:
            with self.subTest(status=status_value):
                world = self.build_world(agency_status=status_value)
                self.assert_denied(self.agency_ops(world.owner, world.conversation), 403, "Agency is not active")


class AgencyOwnershipIsolationTests(MessagesAuthorizationBase):
    def test_agency_cannot_read_or_send_in_another_agencys_conversation(self):
        mine = self.build_world()
        theirs = self.build_world()

        self.assert_denied(
            [
                ("messages", lambda: msg.list_messages(theirs.conversation.id, user=mine.owner, db=self.db)),
                ("send", lambda: msg.send_message(theirs.conversation.id, schemas.MessageCreateRequest(content="x"), user=mine.owner, db=self.db)),
            ],
            404,
            "Conversation not found",
        )

    def test_agency_list_excludes_other_agencys_conversations(self):
        mine = self.build_world()
        theirs = self.build_world()

        listed = msg.list_conversations(user=mine.owner, db=self.db)
        self.assertEqual([c.agency_id for c in listed], [mine.agency.id])

    def test_agency_user_without_link_is_denied(self):
        world = self.build_world()
        orphan = self.seed_user("orphan@example.com", models.UserRole.AGENCY)

        self.assert_denied(self.agency_ops(orphan, world.conversation), 403, "Agency access required")

    def test_client_supplied_ids_cannot_bypass_ownership(self):
        mine = self.build_world()
        theirs = self.build_world()

        # The own conversation of another agency is reachable only by id: the
        # id is not an authorization claim and the agency is still denied.
        self.assert_denied(
            [("messages", lambda: msg.list_messages(theirs.conversation.id, user=mine.owner, db=self.db))],
            404,
            "Conversation not found",
        )
        # ``create_conversation`` always binds ``user_id`` to the caller.
        created = msg.create_conversation(
            schemas.ConversationCreateRequest(agency_id=mine.agency.id),
            user=mine.customer, db=self.db,
        )
        self.assertEqual(created.user_id, mine.customer.id)


class CustomerIsolationTests(MessagesAuthorizationBase):
    def test_customer_can_access_own_conversation_and_messages(self):
        world = self.build_world()
        self.seed_message(world.conversation.id, models.MessageSenderRole.AGENCY, world.owner.id, "hey")

        listed = msg.list_conversations(user=world.customer, db=self.db)
        self.assertEqual([c.id for c in listed], [world.conversation.id])

        rows = msg.list_messages(world.conversation.id, user=world.customer, db=self.db)
        self.assertEqual([m.content for m in rows], ["hey"])

        sent = msg.send_message(
            world.conversation.id, schemas.MessageCreateRequest(content="reply"),
            user=world.customer, db=self.db,
        )
        self.assertEqual(sent.sender_role, models.MessageSenderRole.USER)

    def test_customer_cannot_access_another_customers_conversation(self):
        victim = self.build_world()
        intruder = victim.other_customer

        self.assert_denied(
            [
                ("messages", lambda: msg.list_messages(victim.conversation.id, user=intruder, db=self.db)),
                ("send", lambda: msg.send_message(victim.conversation.id, schemas.MessageCreateRequest(content="x"), user=intruder, db=self.db)),
            ],
            404,
            "Conversation not found",
        )
        listed = msg.list_conversations(user=intruder, db=self.db)
        self.assertEqual(listed, [])

    def test_customer_notified_when_agency_user_missing_is_safe(self):
        # A conversation whose agency has no user row still lets the customer send
        # (no agency recipient to notify) and does not raise.
        world = self.build_world()
        self.db.delete(world.owner)
        self.db.commit()

        sent = msg.send_message(
            world.conversation.id, schemas.MessageCreateRequest(content="ping"),
            user=world.customer, db=self.db,
        )
        self.assertEqual(sent.content, "ping")


class AdminCompatibilityTests(MessagesAuthorizationBase):
    def test_admin_has_no_granted_messaging_access(self):
        world = self.build_world()
        admin = self.seed_customer(models.UserRole.ADMIN)

        # Admin is not a regular user and not an agency user: listing is
        # explicitly forbidden, message access resolves to 404.
        with self.assertRaises(HTTPException) as ctx:
            msg.list_conversations(user=admin, db=self.db)
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail, "Forbidden")

        self.assert_denied(
            [
                ("messages", lambda: msg.list_messages(world.conversation.id, user=admin, db=self.db)),
                ("send", lambda: msg.send_message(world.conversation.id, schemas.MessageCreateRequest(content="x"), user=admin, db=self.db)),
            ],
            404,
            "Conversation not found",
        )

    def test_admin_cannot_create_conversation(self):
        world = self.build_world()
        admin = self.seed_customer(models.UserRole.ADMIN)

        with self.assertRaises(HTTPException) as ctx:
            msg.create_conversation(
                schemas.ConversationCreateRequest(agency_id=world.agency.id),
                user=admin, db=self.db,
            )
        self.assertEqual(ctx.exception.status_code, 403)


class CreateConversationTests(MessagesAuthorizationBase):
    def test_create_conversation_is_idempotent_per_user_agency_package(self):
        world = self.build_world()

        first = msg.create_conversation(
            schemas.ConversationCreateRequest(agency_id=world.agency.id),
            user=world.other_customer, db=self.db,
        )
        again = msg.create_conversation(
            schemas.ConversationCreateRequest(agency_id=world.agency.id),
            user=world.other_customer, db=self.db,
        )
        self.assertEqual(first.id, again.id)

    def test_create_conversation_rejects_agency_role(self):
        world = self.build_world()

        with self.assertRaises(HTTPException) as ctx:
            msg.create_conversation(
                schemas.ConversationCreateRequest(agency_id=world.agency.id),
                user=world.owner, db=self.db,
            )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_create_conversation_unknown_agency_is_404(self):
        world = self.build_world()

        with self.assertRaises(HTTPException) as ctx:
            msg.create_conversation(
                schemas.ConversationCreateRequest(agency_id=999999),
                user=world.customer, db=self.db,
            )
        self.assertEqual(ctx.exception.status_code, 404)


class CreateConversationActiveAgencyTests(MessagesAuthorizationBase):
    """Phase 6: only an ``active`` agency may receive a new conversation."""

    def _create(self, world, user):
        return msg.create_conversation(
            schemas.ConversationCreateRequest(agency_id=world.agency.id),
            user=user, db=self.db,
        )

    def _assert_rejected(self, world):
        with self.assertRaises(HTTPException) as ctx:
            self._create(world, world.other_customer)
        # Non-active agencies are indistinguishable from missing ones so the
        # caller cannot probe the agency's status.
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.detail, "Agency not found")

    def test_customer_creates_conversation_with_active_agency(self):
        world = self.build_world()

        created = self._create(world, world.other_customer)

        self.assertIsNotNone(created.id)
        self.assertEqual(created.agency_id, world.agency.id)
        self.assertEqual(created.user_id, world.other_customer.id)

    def test_customer_cannot_create_conversation_with_pending_agency(self):
        self._assert_rejected(self.build_world(agency_status=models.AgencyStatus.PENDING.value))

    def test_customer_cannot_create_conversation_with_rejected_agency(self):
        self._assert_rejected(self.build_world(agency_status=models.AgencyStatus.REJECTED.value))

    def test_customer_cannot_create_conversation_with_suspended_agency(self):
        self._assert_rejected(self.build_world(agency_status=models.AgencyStatus.SUSPENDED.value))

    def test_customer_cannot_create_conversation_with_deleted_agency(self):
        self._assert_rejected(self.build_world(agency_status=models.AgencyStatus.DELETED.value))


class AgencyNotificationGuardTests(MessagesAuthorizationBase):
    """Phase 6: an agency is only notified while it is ``active``."""

    def _notifications_for(self, user_id):
        return (
            self.db.query(models.Notification)
            .filter(models.Notification.user_id == user_id)
            .all()
        )

    def test_message_to_active_agency_notifies_agency_user(self):
        world = self.build_world()

        msg.send_message(
            world.conversation.id, schemas.MessageCreateRequest(content="  hi  "),
            user=world.customer, db=self.db,
        )

        notes = self._notifications_for(world.owner.id)
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0].type, models.NotificationType.MESSAGE)
        self.assertEqual(notes[0].body, "hi")
        self.assertIn(f"conversation={world.conversation.id}", notes[0].link_url)

    def test_customer_message_does_not_notify_non_active_agency(self):
        for status_value in NON_ACTIVE_STATUSES:
            with self.subTest(status=status_value):
                world = self.build_world(agency_status=status_value)

                sent = msg.send_message(
                    world.conversation.id, schemas.MessageCreateRequest(content="hi"),
                    user=world.customer, db=self.db,
                )

                self.assertEqual(sent.sender_role, models.MessageSenderRole.USER)
                self.assertEqual(self._notifications_for(world.owner.id), [])
                persisted = (
                    self.db.query(models.Message)
                    .filter(models.Message.conversation_id == world.conversation.id)
                    .all()
                )
                self.assertEqual([m.content for m in persisted], ["hi"])


class CustomerHistoryPreservationTests(MessagesAuthorizationBase):
    """Phase 6: suspending an agency never removes the customer's history."""

    def test_customer_keeps_history_after_agency_suspended(self):
        world = self.build_world()
        self.seed_message(
            world.conversation.id, models.MessageSenderRole.AGENCY, world.owner.id, "hello"
        )

        world.agency.status = models.AgencyStatus.SUSPENDED.value
        self.db.commit()

        listed = msg.list_conversations(user=world.customer, db=self.db)
        self.assertEqual([c.id for c in listed], [world.conversation.id])

        rows = msg.list_messages(world.conversation.id, user=world.customer, db=self.db)
        self.assertEqual([m.content for m in rows], ["hello"])

        sent = msg.send_message(
            world.conversation.id, schemas.MessageCreateRequest(content="still here"),
            user=world.customer, db=self.db,
        )
        self.assertEqual(sent.sender_role, models.MessageSenderRole.USER)


class NonActiveAgencyEndpointDeniedTests(MessagesAuthorizationBase):
    """Phase 6: non-active agency users cannot read or reply via the router."""

    def test_non_active_agency_user_cannot_read_or_reply(self):
        for status_value in NON_ACTIVE_STATUSES:
            with self.subTest(status=status_value):
                world = self.build_world(agency_status=status_value)
                self.assert_denied(
                    [
                        ("messages", lambda: msg.list_messages(world.conversation.id, user=world.owner, db=self.db)),
                        ("send", lambda: msg.send_message(world.conversation.id, schemas.MessageCreateRequest(content="x"), user=world.owner, db=self.db)),
                    ],
                    403,
                    "Agency is not active",
                )


class RouteAuthenticationTests(MessagesAuthorizationBase):
    def test_all_routes_require_authentication(self):
        for route in msg.router.routes:
            with self.subTest(path=f"{route.path} {sorted(route.methods)}"):
                self.assertIn(deps.get_current_user, dependency_calls(route.dependant))


if __name__ == "__main__":
    unittest.main(verbosity=2)
