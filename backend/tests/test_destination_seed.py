"""Sprint 4.4 destination seeder tests.

Exercises :func:`app.destination_seed.seed_destinations` against a throwaway
in-memory SQLite database built from ``Base.metadata`` - no live database, no
Alembic migration (0009 / 0010 are never executed) and no external writes.

Coverage:
* every source destination is represented (countries + their single featured city);
* hidden entries stay ``HIDDEN`` and the rest are ``PUBLISHED``;
* country -> city parent/child relationships;
* English-only translations (no fabricated ``ru`` / ``az`` / ``tr`` rows);
* stable slugs and the curated aliases;
* idempotent repeated execution;
* unrelated records and admin-edited content are preserved;
* rollback discards everything because the seeder does not own the commit.

Run with:
    backend/.venv/Scripts/python.exe tests/test_destination_seed.py
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.destination_seed import (  # noqa: E402
    SOURCE_DESTINATIONS,
    SeedResult,
    _build_image,
    normalize_alias,
    seed_destinations,
)
from app.models import (  # noqa: E402
    Base,
    Destination,
    DestinationAlias,
    DestinationLocale,
    DestinationStatus,
    DestinationTranslation,
    DestinationType,
)

COUNTRY_COUNT = 15
CITY_COUNT = 15

EXPECTED_COUNTRY_SLUGS = {
    "italy",
    "japan",
    "turkey",
    "france",
    "greece",
    "switzerland",
    "uae",
    "maldives",
    "azerbaijan",
    "georgia",
    "portugal",
    "iceland",
    "morocco",
    "montenegro",
    "vietnam",
}
EXPECTED_HIDDEN_SLUGS = {"morocco", "montenegro", "vietnam"}

# country slug -> stable city slug, derived from the source ``city`` field.
EXPECTED_CITY_BY_COUNTRY = {
    "italy": "lake-como",
    "japan": "kyoto",
    "turkey": "cappadocia",
    "france": "french-riviera",
    "greece": "santorini",
    "switzerland": "zermatt",
    "uae": "dubai",
    "maldives": "baa-atoll",
    "azerbaijan": "baku",
    "georgia": "svaneti",
    "portugal": "algarve",
    "iceland": "reykjavik",
    "morocco": "marrakech",
    "montenegro": "kotor",
    "vietnam": "ha-long",
}

# normalized alias -> destination (country) slug it must resolve to.
EXPECTED_ALIASES = {
    "turkiye": "turkey",
    "united arab emirates": "uae",
}

SOURCE_BY_SLUG = {entry["slug"]: entry for entry in SOURCE_DESTINATIONS}


class DestinationSeedTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

        @event.listens_for(self.engine, "connect")
        def _enable_foreign_keys(dbapi_connection, _record):  # pragma: no cover
            dbapi_connection.execute("PRAGMA foreign_keys=ON")

        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(bind=self.engine)()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    # -- helpers -------------------------------------------------------------
    def seed(self, *, commit=False):
        return seed_destinations(self.session, commit=commit)

    def countries(self):
        return (
            self.session.query(Destination)
            .filter(Destination.parent_id.is_(None))
            .all()
        )

    def cities(self):
        return (
            self.session.query(Destination)
            .filter(Destination.destination_type == DestinationType.CITY)
            .all()
        )

    def translations(self):
        return self.session.query(DestinationTranslation).all()

    def aliases(self):
        return self.session.query(DestinationAlias).all()

    def country_by_slug(self, slug):
        return next(d for d in self.countries() if d.slug == slug)


class SourceCoverageTests(DestinationSeedTestCase):
    def test_all_source_countries_are_seeded(self):
        result = self.seed()
        self.assertEqual(result.countries_created, COUNTRY_COUNT)
        self.assertEqual(
            {d.slug for d in self.countries()},
            EXPECTED_COUNTRY_SLUGS,
        )
        self.assertEqual(len(SOURCE_DESTINATIONS), COUNTRY_COUNT)

    def test_all_countries_are_typed_country(self):
        self.seed()
        self.assertTrue(
            all(d.destination_type == DestinationType.COUNTRY for d in self.countries())
        )

    def test_city_children_created_with_correct_parent(self):
        result = self.seed()
        self.assertEqual(result.cities_created, CITY_COUNT)
        cities = self.cities()
        self.assertEqual(len(cities), CITY_COUNT)

        countries_by_id = {d.id: d for d in self.countries()}
        for city in cities:
            self.assertIsNotNone(city.parent_id)
            parent = countries_by_id[city.parent_id]
            self.assertEqual(
                city.slug, EXPECTED_CITY_BY_COUNTRY[parent.slug]
            )

    def test_hidden_and_published_status(self):
        self.seed()
        statuses = {d.slug: d.status for d in self.countries()}
        for slug, status in statuses.items():
            if slug in EXPECTED_HIDDEN_SLUGS:
                self.assertEqual(status, DestinationStatus.HIDDEN, slug)
            else:
                self.assertEqual(status, DestinationStatus.PUBLISHED, slug)

    def test_city_status_matches_source_country_status(self):
        self.seed()
        country_by_id = {d.id: d for d in self.countries()}
        for city in self.cities():
            self.assertEqual(city.status, country_by_id[city.parent_id].status)


class TranslationTests(DestinationSeedTestCase):
    def test_english_translations_created_for_every_destination(self):
        result = self.seed()
        self.assertEqual(result.translations_created, COUNTRY_COUNT + CITY_COUNT)
        self.assertEqual(len(self.translations()), COUNTRY_COUNT + CITY_COUNT)

        by_destination = {}
        for translation in self.translations():
            by_destination.setdefault(translation.destination_id, []).append(
                translation
            )
            self.assertEqual(translation.locale, DestinationLocale.EN)

        # Each destination has exactly one translation.
        for destination in self.countries() + self.cities():
            self.assertEqual(len(by_destination.get(destination.id, [])), 1)

    def test_no_non_english_translations_are_fabricated(self):
        self.seed()
        locales = {t.locale for t in self.translations()}
        self.assertEqual(locales, {DestinationLocale.EN})
        self.assertEqual(
            self.session.query(DestinationTranslation)
            .filter(DestinationTranslation.locale != DestinationLocale.EN)
            .count(),
            0,
        )

    def test_country_translation_content_matches_source(self):
        self.seed()
        for entry in SOURCE_DESTINATIONS:
            country = self.country_by_slug(entry["slug"])
            translation = (
                self.session.query(DestinationTranslation)
                .filter(DestinationTranslation.destination_id == country.id)
                .one()
            )
            self.assertEqual(translation.name, entry["country"])
            self.assertEqual(translation.tagline, entry["tagline"])
            self.assertEqual(translation.best_season_text, entry["best_season"])
            self.assertEqual(translation.visa_info, entry["visa_info"])
            self.assertEqual(translation.weather, entry["weather"])
            self.assertEqual(json.loads(translation.highlights), entry["highlights"])
            self.assertEqual(json.loads(translation.tips), entry["tips"])
            self.assertEqual(json.loads(translation.facts), entry["facts"])

    def test_city_translations_use_source_city_name(self):
        self.seed()
        for entry in SOURCE_DESTINATIONS:
            country = self.country_by_slug(entry["slug"])
            city = next(c for c in self.cities() if c.parent_id == country.id)
            translation = (
                self.session.query(DestinationTranslation)
                .filter(DestinationTranslation.destination_id == city.id)
                .one()
            )
            self.assertEqual(translation.name, entry["city"])


class SlugAndAliasTests(DestinationSeedTestCase):
    def test_stable_country_and_city_slugs(self):
        self.seed()
        self.assertEqual(
            {d.slug for d in self.countries()}, EXPECTED_COUNTRY_SLUGS
        )
        city_slugs = {(c.parent_id, c.slug) for c in self.cities()}
        country_by_slug = {d.slug: d.id for d in self.countries()}
        for country_slug, city_slug in EXPECTED_CITY_BY_COUNTRY.items():
            self.assertIn((country_by_slug[country_slug], city_slug), city_slugs)

    def test_curated_aliases_only(self):
        result = self.seed()
        self.assertEqual(result.aliases_created, len(EXPECTED_ALIASES))

        aliases = self.aliases()
        self.assertEqual({a.alias for a in aliases}, set(EXPECTED_ALIASES))
        for alias in aliases:
            self.assertEqual(alias.alias, normalize_alias(alias.alias))

        country_by_slug = {d.slug: d.id for d in self.countries()}
        alias_to_destination = {a.alias: a.destination_id for a in aliases}
        for alias, slug in EXPECTED_ALIASES.items():
            self.assertEqual(alias_to_destination[alias], country_by_slug[slug])

    def test_alias_helper_normalizes_diacritics_and_whitespace(self):
        self.assertEqual(normalize_alias("  Türkiye "), "turkiye")
        self.assertEqual(
            normalize_alias("United   Arab Emirates"), "united arab emirates"
        )


class PreservationTests(DestinationSeedTestCase):
    def test_hero_image_prompt_and_metrics_preserved(self):
        self.seed()
        for order, entry in enumerate(SOURCE_DESTINATIONS):
            country = self.country_by_slug(entry["slug"])
            self.assertEqual(country.hero_prompt, entry["hero_prompt"])
            self.assertEqual(
                country.hero_image_url, _build_image(entry["hero_prompt"])
            )
            self.assertEqual(country.avg_price, entry["avg_price"])
            self.assertEqual(country.popularity, entry["popularity"])
            self.assertEqual(country.rating, entry["rating"])
            self.assertEqual(country.reviews_count, entry["reviews"])
            self.assertEqual(country.sort_order, order)

    def test_rerun_is_idempotent(self):
        self.seed(commit=True)
        second = self.seed(commit=True)

        self.assertEqual(
            second, SeedResult(0, 0, 0, 0), "second run must create nothing new"
        )
        self.assertEqual(len(self.countries()), COUNTRY_COUNT)
        self.assertEqual(len(self.cities()), CITY_COUNT)
        self.assertEqual(len(self.translations()), COUNTRY_COUNT + CITY_COUNT)
        self.assertEqual(len(self.aliases()), len(EXPECTED_ALIASES))

    def test_unrelated_records_are_preserved(self):
        self.seed(commit=True)

        unrelated = Destination(
            slug="admin-testland",
            destination_type=DestinationType.COUNTRY,
            status=DestinationStatus.PUBLISHED,
            popularity=7,
        )
        self.session.add(unrelated)
        self.session.flush()
        self.session.add(
            DestinationTranslation(
                destination_id=unrelated.id,
                locale=DestinationLocale.EN,
                name="Admin Testland",
            )
        )
        self.session.commit()
        unrelated_id = unrelated.id

        self.seed(commit=True)

        preserved = (
            self.session.query(Destination)
            .filter(Destination.id == unrelated_id)
            .one()
        )
        self.assertEqual(preserved.slug, "admin-testland")
        self.assertEqual(preserved.popularity, 7)
        self.assertEqual(len(self.countries()), COUNTRY_COUNT + 1)

    def test_admin_edited_content_is_not_overwritten(self):
        self.seed(commit=True)

        italy = self.country_by_slug("italy")
        italy.hero_prompt = "ADMIN PROMPT"
        translation = (
            self.session.query(DestinationTranslation)
            .filter(DestinationTranslation.destination_id == italy.id)
            .one()
        )
        translation.tagline = "ADMIN TAGLINE"
        self.session.commit()
        italy_id = italy.id

        self.seed(commit=True)

        reloaded = (
            self.session.query(Destination).filter(Destination.id == italy_id).one()
        )
        reloaded_translation = (
            self.session.query(DestinationTranslation)
            .filter(DestinationTranslation.destination_id == italy_id)
            .one()
        )
        self.assertEqual(reloaded.hero_prompt, "ADMIN PROMPT")
        self.assertEqual(reloaded_translation.tagline, "ADMIN TAGLINE")
        self.assertEqual(
            self.session.query(Destination)
            .filter(Destination.slug == "italy")
            .count(),
            1,
        )


class TransactionTests(DestinationSeedTestCase):
    def test_rollback_discards_all_seeded_rows(self):
        self.seed()  # no commit: the caller owns the transaction

        self.session.rollback()

        self.assertEqual(self.session.query(Destination).count(), 0)
        self.assertEqual(self.session.query(DestinationTranslation).count(), 0)
        self.assertEqual(self.session.query(DestinationAlias).count(), 0)

    def test_seeder_does_not_commit_by_default(self):
        self.seed()
        self.assertTrue(self.session.in_transaction())
        self.assertEqual(
            self.session.query(Destination).count(), COUNTRY_COUNT + CITY_COUNT
        )

    def test_commit_flag_persists_rows(self):
        self.seed(commit=True)
        self.session.expire_all()
        self.assertEqual(
            self.session.query(Destination).count(), COUNTRY_COUNT + CITY_COUNT
        )


if __name__ == "__main__":
    unittest.main()
