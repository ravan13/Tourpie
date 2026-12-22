"""Verify package endpoints eager-load ``Package.agency`` (F8 P2).

``schemas.Package`` exposes a nested ``agency`` object, so serializing package
lists used to lazy-load ``Package.agency`` once per distinct agency (an N+1).
``get_packages`` and ``search_packages`` now also scope the public listing to
packages whose owning Agency is canonically ``active`` (an INNER JOIN), so a
package with ``agency_id = NULL`` (no owning agency row) is no longer returned
publicly. All three endpoints still apply ``joinedload(models.Package.agency)``
so serialization issues no extra query; ``list_my_agency_packages`` keeps its
LEFT OUTER JOIN because agency/admin management visibility is unchanged.

The tests use a disposable in-memory SQLite database and a
``before_cursor_execute`` statement counter — never a production or external
database.

Key technique: after each endpoint call the session is expunged (``expunge_all``)
before the returned ORM objects are touched. If the agency had *not* been eager
loaded, reading ``pkg.agency`` on a detached instance would raise
``DetachedInstanceError``; because the join preloads it, the attribute is
available and the statement counter stays at zero.

Run with:
    backend/.venv/Scripts/python.exe tests/test_package_agency_eager_loading.py
"""

import datetime
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import models, schemas  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import packages as packages_router  # noqa: E402


class _StatementCounter:
    """Counts SQL statements emitted through an engine."""

    def __init__(self, engine):
        self.statements = []
        self._engine = engine
        self._handler = self._record
        event.listen(engine, "before_cursor_execute", self._handler)

    def _record(self, conn, cursor, statement, parameters, context, executemany):
        self.statements.append(statement)

    def reset(self):
        self.statements.clear()

    def count(self):
        return len(self.statements)

    def matching(self, fragment):
        return [s for s in self.statements if fragment in s]

    def close(self):
        event.remove(self._engine, "before_cursor_execute", self._handler)


# 2 lifecycle scans + 1 main SELECT (the NULL back-fills moved to a migration).
FIXED_QUERIES = 3


class _Base(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(
            bind=self.engine, autoflush=False, autocommit=False, expire_on_commit=False
        )
        self.db = self.Session()
        self.counter = _StatementCounter(self.engine)

    def tearDown(self):
        self.counter.close()
        self.db.close()
        self.engine.dispose()

    # --- helpers ---------------------------------------------------------
    def _agency(self, name, email="agency@example.com"):
        agency = models.Agency(
            name=name,
            description=f"{name} description",
            contact_email=email,
            status="active",
        )
        self.db.add(agency)
        return agency

    def _package(
        self,
        title,
        agency=None,
        price=100.0,
        created_at=None,
        end_date=None,
        status="active",
        duration=3,
        images=None,
        highlights=None,
    ):
        pkg = models.Package(
            title=title,
            description="d",
            price=price,
            status=status,
            destination="Baku",
            duration_days=duration,
            capacity=2,
            agency=agency,
            end_date=end_date,
            images=images,
            highlights=highlights,
        )
        if created_at is not None:
            pkg.created_at = created_at
        self.db.add(pkg)
        return pkg

    def _review(self, package_id, amount):
        # Distinct reviewers: the unique index uq_reviews_user_package forbids
        # two reviews by the same user on the same package.
        for index in range(amount):
            self.db.add(
                models.Review(package_id=package_id, user_id=1000 + index, rating=5, comment="ok")
            )

    def _finalize(self):
        self.db.commit()
        # Clear the identity map so nothing is preloaded before the call.
        self.db.expunge_all()

    def _run(self, fn):
        self.counter.reset()
        # Force the lifecycle pass to run on every call so the fixed query count
        # stays valid under the C7 Stage 2 process-local throttle.
        packages_router._reset_lifecycle_throttle()
        items = fn()
        return items, self.counter.count()

    def _list_my_agency_packages(self, user, **overrides):
        """Call the endpoint directly.

        ``list_my_agency_packages`` declares three params with ``Query(...)``
        defaults (FastAPI annotations); those objects are unresolved when the
        function is invoked directly, so pass real values explicitly.
        """
        params = {
            "skip": 0,
            "limit": 100,
            "status_filter": None,
            "sortBy": "date",
            "sortOrder": "desc",
        }
        params.update(overrides)
        return packages_router.list_my_agency_packages(user=user, db=self.db, **params)

    def _detach_and_touch_agency(self, items):
        """Expunge, then read ``.agency`` on every item; returns queries used."""
        self.db.expunge_all()
        self.counter.reset()
        agencies = [item.agency for item in items]
        return agencies, self.counter.count()


class GetPackagesEagerLoadTests(_Base):
    def test_agency_is_serialized_without_extra_queries(self):
        alpha = self._agency("Alpha")
        with_agency = self._package("With", agency=alpha)
        without_agency = self._package("Without", agency=None)
        self._finalize()

        items, queries = self._run(
            lambda: packages_router.get_packages(skip=0, limit=100, db=self.db)
        )

        # ``Without`` has no owning agency row, so it is not publicly listed.
        self.assertEqual([item.title for item in items], ["With"])
        # Exactly one statement touches agencies: the main JOIN.
        self.assertEqual(queries, FIXED_QUERIES)
        self.assertEqual(len(self.counter.matching("agencies")), 1)

        agencies, serialization_queries = self._detach_and_touch_agency(items)
        self.assertEqual(serialization_queries, 0)
        self.assertEqual([a.name for a in agencies], ["Alpha"])
        self.assertIsNotNone(with_agency.id)
        self.assertIsNotNone(without_agency.id)

    def test_package_without_agency_is_not_publicly_visible(self):
        self._package("NoAgency", agency=None)
        self._finalize()

        items, queries = self._run(
            lambda: packages_router.get_packages(skip=0, limit=100, db=self.db)
        )

        self.assertEqual(items, [])
        self.assertEqual(queries, FIXED_QUERIES)

    def test_shared_agency_issues_single_agency_statement(self):
        shared = self._agency("Shared")
        for i in range(5):
            self._package(f"P{i}", agency=shared)
        self._finalize()

        items, queries = self._run(
            lambda: packages_router.get_packages(skip=0, limit=100, db=self.db)
        )

        self.assertEqual(len(items), 5)
        self.assertEqual(queries, FIXED_QUERIES)
        self.assertEqual(len(self.counter.matching("agencies")), 1)
        agencies, serialization_queries = self._detach_and_touch_agency(items)
        self.assertEqual(serialization_queries, 0)
        self.assertTrue(all(a.name == "Shared" for a in agencies))

    def test_distinct_agencies_issue_single_agency_statement(self):
        for i in range(5):
            self._package(f"P{i}", agency=self._agency(f"Agency{i}"))
        self._finalize()

        items, queries = self._run(
            lambda: packages_router.get_packages(skip=0, limit=100, db=self.db)
        )

        self.assertEqual(len(items), 5)
        # Not 6 + 5: the join covers every distinct agency at once.
        self.assertEqual(queries, FIXED_QUERIES)
        self.assertEqual(len(self.counter.matching("agencies")), 1)

    def test_query_count_constant_for_1_10_50(self):
        counts = {}
        for n in (1, 10, 50):
            self.db.query(models.Package).delete()
            self.db.query(models.Agency).delete()
            self.db.commit()
            for i in range(n):
                self._package(f"P{n}-{i}", agency=self._agency(f"A{n}-{i}"))
            self._finalize()
            _, queries = self._run(
                lambda: packages_router.get_packages(skip=0, limit=100, db=self.db)
            )
            counts[n] = queries
        self.assertEqual(counts, {1: FIXED_QUERIES, 10: FIXED_QUERIES, 50: FIXED_QUERIES})

    def test_pagination_still_works(self):
        base = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
        for i in range(4):
            self._package(f"P{i}", agency=self._agency(f"A{i}"), created_at=base + datetime.timedelta(days=i))
        self._finalize()

        page, _ = self._run(
            lambda: packages_router.get_packages(skip=1, limit=2, db=self.db)
        )

        # Ordered created_at DESC -> P3, P2, P1, P0; slice [1:3] -> P2, P1.
        self.assertEqual([p.title for p in page], ["P2", "P1"])

    def test_lifecycle_status_update_preserved(self):
        past = datetime.date.today() - datetime.timedelta(days=10)
        expired = self._package("Old", agency=self._agency("A"), end_date=past)
        self._finalize()

        items, _ = self._run(
            lambda: packages_router.get_packages(skip=0, limit=100, db=self.db)
        )

        self.assertEqual(items, [])
        self.db.expire_all()
        self.assertEqual(
            self.db.query(models.Package).filter(models.Package.id == expired.id).one().status,
            "expired",
        )

    def test_format_package_behaviour_preserved(self):
        self._package(
            "Imgs",
            agency=self._agency("A"),
            images='["a.jpg", "b.jpg"]',
            highlights="[]",
        )
        self._finalize()

        items, _ = self._run(
            lambda: packages_router.get_packages(skip=0, limit=100, db=self.db)
        )

        self.assertEqual(items[0].images, ["a.jpg", "b.jpg"])
        self.assertEqual(items[0].highlights, [])


class SearchPackagesEagerLoadTests(_Base):
    def test_search_serializes_agency_without_extra_queries(self):
        a1 = self._agency("Alpha")
        a2 = self._agency("Beta")
        self._package("One", agency=a1)
        self._package("Two", agency=a2)
        self._package("Three", agency=None)
        self._finalize()

        items, queries = self._run(
            lambda: packages_router.search_packages(sort_by="best_value", db=self.db)
        )

        # ``Three`` has no owning agency row, so it is not publicly searchable.
        self.assertEqual(sorted(p.title for p in items), ["One", "Two"])
        self.assertEqual(queries, FIXED_QUERIES)
        self.assertEqual(len(self.counter.matching("agencies")), 1)
        _, serialization_queries = self._detach_and_touch_agency(items)
        self.assertEqual(serialization_queries, 0)

    def test_search_popular_ordering_and_batched_counts(self):
        base = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
        p1 = self._package("P1", agency=self._agency("A1"), created_at=base)
        p2 = self._package("P2", agency=self._agency("A2"), created_at=base)
        p3 = self._package("P3", agency=self._agency("A3"), created_at=base)
        self.db.flush()
        self._review(p1.id, 3)
        self._review(p2.id, 0)
        self._review(p3.id, 1)
        self._finalize()

        items, queries = self._run(
            lambda: packages_router.search_packages(sort_by="popular", db=self.db)
        )

        self.assertEqual([p.title for p in items], ["P1", "P3", "P2"])
        # Fixed overhead + the single batched review-count query.
        self.assertEqual(queries, FIXED_QUERIES + 1)
        self.assertEqual(len(self.counter.matching("agencies")), 1)

    def test_search_popular_query_count_constant_for_1_10_50(self):
        counts = {}
        for n in (1, 10, 50):
            self.db.query(models.Review).delete()
            self.db.query(models.Package).delete()
            self.db.query(models.Agency).delete()
            self.db.commit()
            for i in range(n):
                self._package(f"P{n}-{i}", agency=self._agency(f"A{n}-{i}"))
            self._finalize()
            _, queries = self._run(
                lambda: packages_router.search_packages(sort_by="popular", db=self.db)
            )
            counts[n] = queries
        self.assertEqual(
            counts, {1: FIXED_QUERIES + 1, 10: FIXED_QUERIES + 1, 50: FIXED_QUERIES + 1}
        )


class ListMyAgencyPackagesEagerLoadTests(_Base):
    def test_admin_list_serializes_agency_without_extra_queries(self):
        for i in range(4):
            self._package(f"P{i}", agency=self._agency(f"Agency{i}"))
        self._finalize()
        admin = SimpleNamespace(role="admin", agency_id=None)

        items, queries = self._run(lambda: self._list_my_agency_packages(admin))

        self.assertEqual(len(items), 4)
        self.assertEqual(queries, FIXED_QUERIES)
        self.assertEqual(len(self.counter.matching("agencies")), 1)
        _, serialization_queries = self._detach_and_touch_agency(items)
        self.assertEqual(serialization_queries, 0)

    def test_agency_scope_returns_only_own_packages(self):
        mine = self._agency("Mine")
        other = self._agency("Other")
        self._package("Mine1", agency=mine)
        self._package("Mine2", agency=mine)
        self._package("Other1", agency=other)
        self._finalize()
        user = SimpleNamespace(role="agency", agency_id=mine.id)

        items, queries = self._run(lambda: self._list_my_agency_packages(user))

        self.assertEqual(sorted(p.title for p in items), ["Mine1", "Mine2"])
        # One extra statement resolves the caller's own ``active`` agency (the shared
        # ``require_approved_agency`` gate) before the package query.
        self.assertEqual(queries, FIXED_QUERIES + 1)
        # Two statements touch agencies: the active-agency lookup + the LEFT OUTER JOIN.
        self.assertEqual(len(self.counter.matching("agencies")), 2)

    def test_sort_and_pagination_unchanged(self):
        agency = self._agency("A")
        for i in range(4):
            self._package(f"P{i}", agency=agency, price=float(i))
        self._finalize()
        admin = SimpleNamespace(role="admin", agency_id=None)

        items, _ = self._run(
            lambda: self._list_my_agency_packages(
                admin, skip=1, limit=2, sortBy="price", sortOrder="asc"
            )
        )

        # price ASC -> P0, P1, P2, P3; slice [1:3] -> P1, P2.
        self.assertEqual([p.title for p in items], ["P1", "P2"])


class ResponseStructureTests(_Base):
    def test_serialized_response_structure_is_unchanged(self):
        agency = self._agency("Alpha")
        pkg = self._package("One", agency=agency)
        self._finalize()

        items, _ = self._run(
            lambda: packages_router.get_packages(skip=0, limit=100, db=self.db)
        )

        self.db.expunge_all()
        self.counter.reset()
        payload = schemas.Package.model_validate(items[0])
        self.assertEqual(self.counter.count(), 0)

        self.assertEqual(set(payload.model_dump().keys()), set(schemas.Package.model_fields))
        self.assertEqual(payload.agency_id, agency.id)
        self.assertIsNotNone(payload.agency)
        self.assertEqual(payload.agency.name, "Alpha")
        self.assertEqual(payload.id, pkg.id)


if __name__ == "__main__":
    unittest.main(verbosity=2)
