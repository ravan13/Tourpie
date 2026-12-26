"""Sprint 4.4 destination seed data (isolated, idempotent, caller-owned transaction).

Seeds the canonical destination catalog from the curated source that powers the
public travel-insights experience
(``frontend/src/lib/travelInsightsData.ts`` -> ``DESTINATIONS``).

Design rules enforced here:

* **Idempotent** - re-running creates no duplicate destinations, translations or
  aliases (every write is a create-if-missing keyed on the stable slug / the
  ``(destination_id, locale)`` / the normalized alias).
* **Non-destructive** - existing rows are never updated or deleted, so
  admin-managed content survives a re-run. There is no ownership marker on the
  destination tables that could distinguish a seeder value from a later edit, so
  the conservative rule is: *only create what is missing*.
* **Caller-owned transaction** - the seeder uses the ``Session`` it is given and
  never commits on its own (``commit=True`` is an explicit opt-in). A caller can
  therefore ``rollback()`` and undo everything.
* **No fabrication** - only English (``en``) translations are written; no
  ``ru`` / ``az`` / ``tr`` rows are invented. Only the single featured place
  named by the source ``city`` field becomes a child, and only the two aliases
  explicitly supported by the source set are created.

This module is intentionally *not* wired into application startup and never runs
Alembic migrations.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import quote

from sqlalchemy.orm import Session

from .models import (
    Destination,
    DestinationAlias,
    DestinationLocale,
    DestinationStatus,
    DestinationTranslation,
    DestinationType,
)

__all__ = ["SOURCE_DESTINATIONS", "SeedResult", "normalize_alias", "seed_destinations"]

_PUBLISHED = DestinationStatus.PUBLISHED
_HIDDEN = DestinationStatus.HIDDEN

_IMAGE_ENDPOINT = "https://coresg-normal.trae.ai/api/ide/v1/text_to_image"
# Mirrors the frontend ``BUILD_IMAGE`` helper: the default size is landscape_16_9
# and the prompt is ``encodeURIComponent``-encoded.
_IMAGE_SAFE = "-_.!~*'()"


def _slugify(value: str) -> str:
    """Stable slug: diacritics folded, lower-cased, non-alphanumerics -> ``-``."""
    folded = unicodedata.normalize("NFKD", value)
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", "-", folded.lower()).strip("-")


def normalize_alias(value: str) -> str:
    """Normalize an alias the way ``DestinationAlias.alias`` expects it.

    Lower-cased, diacritics folded and whitespace collapsed so a given text form
    maps to exactly one destination regardless of language.
    """
    folded = unicodedata.normalize("NFKD", value)
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    return " ".join(folded.strip().lower().split())


def _build_image(prompt: str) -> str:
    """Reproduce the frontend ``BUILD_IMAGE(prompt)`` URL for a hero prompt."""
    return f"{_IMAGE_ENDPOINT}?prompt={quote(prompt, safe=_IMAGE_SAFE)}&image_size=landscape_16_9"


def _json(value) -> str:
    return json.dumps(value)


# Curated source catalog. ``slug`` mirrors the source ``countrySlug``; ``city`` is
# the explicit featured place from the source entry; ``aliases`` holds only forms
# that are explicitly supported by the source data set.
SOURCE_DESTINATIONS = (
    {
        "slug": "italy",
        "country": "Italy",
        "status": _PUBLISHED,
        "city": "Lake Como",
        "tagline": "La Dolce Vita refined.",
        "hero_prompt": "Luxury cinematic Lake Como sunset view from Villa d'Este, turquoise lake water, alpine backdrop, premium travel editorial photography, warm golden hour, ultra realistic",
        "facts": [
            {"label": "Capital", "value": "Rome"},
            {"label": "Language", "value": "Italian"},
            {"label": "Currency", "value": "EUR (€)"},
            {"label": "Timezone", "value": "GMT+1"},
        ],
        "best_season": "Spring (Mar–May)",
        "visa_info": "Schengen Area · 90 days visa-free for many nations",
        "weather": "Mild spring and autumn · Summers 25–32°C on lakes",
        "avg_price": 1480,
        "popularity": 96,
        "rating": 4.9,
        "reviews": 3240,
        "highlights": [
            "Lakefront Luxury",
            "Renaissance Art",
            "Slow Food Trails",
            "Cinque Terre Hikes",
        ],
        "tips": [
            "Book a shoulder flight to avoid crowds",
            "Try agriturismi in Tuscany",
            "Reserve high-season ferries 6 weeks early",
        ],
    },
    {
        "slug": "japan",
        "country": "Japan",
        "status": _PUBLISHED,
        "city": "Kyoto",
        "tagline": "Tradition meets tomorrow.",
        "hero_prompt": "Cinematic Kyoto bamboo grove Arashiyama morning light, mist between tall bamboo, monk silhouette, premium travel editorial photography, ultra realistic",
        "facts": [
            {"label": "Capital", "value": "Tokyo"},
            {"label": "Language", "value": "Japanese"},
            {"label": "Currency", "value": "JPY (¥)"},
            {"label": "Timezone", "value": "GMT+9"},
        ],
        "best_season": "Spring (Mar–May)",
        "visa_info": "Visa-free for 62 nations · eVisa available for others",
        "weather": "Cherry blossom springs · Mild autumn foliage",
        "avg_price": 1890,
        "popularity": 94,
        "rating": 4.8,
        "reviews": 2780,
        "highlights": [
            "Kyoto Temples",
            "Osaka Street Food",
            "Hakone Onsen",
            "Mt Fuji Views",
        ],
        "tips": [
            "Buy a JR Pass before departure",
            "Carry cash — rural shops prefer it",
            "Book ryokan dinners in advance",
        ],
    },
    {
        "slug": "turkey",
        "country": "Turkey",
        "status": _PUBLISHED,
        "city": "Cappadocia",
        "tagline": "Where continents dream together.",
        "hero_prompt": "Cinematic Cappadocia sunrise with hundreds of hot air balloons over fairy chimneys, premium travel editorial photography, warm sunrise tones, ultra realistic",
        "facts": [
            {"label": "Capital", "value": "Ankara"},
            {"label": "Language", "value": "Turkish"},
            {"label": "Currency", "value": "TRY (₺)"},
            {"label": "Timezone", "value": "GMT+3"},
        ],
        "best_season": "Autumn (Sep–Nov)",
        "visa_info": "eVisa for most nationalities in under 5 minutes",
        "weather": "Hot Aegean summers · Crisp Cappadocian springs",
        "avg_price": 820,
        "popularity": 92,
        "rating": 4.7,
        "reviews": 4102,
        "highlights": [
            "Cappadocia Balloons",
            "Istanbul Bazaars",
            "Pamukkale Pools",
            "Lycian Way Hikes",
        ],
        "tips": [
            "Balloon flights are weather-dependent — add a buffer day",
            "Try lokma and baklava in Gaziantep",
            "Use Istanbulkart for cheap transit",
        ],
        # Explicitly supported by the source data set (also the model docstring example).
        "aliases": ("Türkiye",),
    },
    {
        "slug": "france",
        "country": "France",
        "status": _PUBLISHED,
        "city": "French Riviera",
        "tagline": "Elegance, coast to coast.",
        "hero_prompt": "Cinematic French Riviera Villefranche-sur-Mer cliffside bay, azure water, luxury yachts, coastal villas, premium travel editorial photography, golden hour, ultra realistic",
        "facts": [
            {"label": "Capital", "value": "Paris"},
            {"label": "Language", "value": "French"},
            {"label": "Currency", "value": "EUR (€)"},
            {"label": "Timezone", "value": "GMT+1"},
        ],
        "best_season": "Autumn (Sep–Nov)",
        "visa_info": "Schengen Area · Standard visitor visa rules",
        "weather": "Sunny Riviera summers · Parisian spring showers",
        "avg_price": 1640,
        "popularity": 93,
        "rating": 4.8,
        "reviews": 2990,
        "highlights": [
            "Provence Villages",
            "Monaco Glamour",
            "Bordeaux Vineyards",
            "Mont Saint-Michel",
        ],
        "tips": [
            "Skip the Paris taxi — use Metro or RER B",
            "Book Eiffel Tower summit tickets 2 months early",
            "Sunday markets are half the magic",
        ],
    },
    {
        "slug": "greece",
        "country": "Greece",
        "status": _PUBLISHED,
        "city": "Santorini",
        "tagline": "Postcards from the Aegean.",
        "hero_prompt": "Cinematic Santorini Oia sunset with whitewashed houses and blue domes, caldera view, premium travel editorial photography, ultra realistic",
        "facts": [
            {"label": "Capital", "value": "Athens"},
            {"label": "Language", "value": "Greek"},
            {"label": "Currency", "value": "EUR (€)"},
            {"label": "Timezone", "value": "GMT+2"},
        ],
        "best_season": "Spring (Mar–May)",
        "visa_info": "Schengen Area · Island ferry-friendly stays",
        "weather": "Dry, sunny summers · Mild winters in Athens",
        "avg_price": 1320,
        "popularity": 91,
        "rating": 4.8,
        "reviews": 3550,
        "highlights": [
            "Caldera Sunsets",
            "Delos Archaeological Site",
            "Crete Beaches",
            "Zakynthos Shipwreck",
        ],
        "tips": [
            "Pre-book ferries during July–August",
            "Oia sunsets are crowded — try Imerovigli instead",
            "Rent an ATV in smaller islands",
        ],
    },
    {
        "slug": "switzerland",
        "country": "Switzerland",
        "status": _PUBLISHED,
        "city": "Zermatt",
        "tagline": "Alpine precision, scenic perfection.",
        "hero_prompt": "Cinematic Zermatt Matterhorn reflection in Riffelsee lake at sunrise, premium travel editorial photography, ultra realistic",
        "facts": [
            {"label": "Capital", "value": "Bern"},
            {"label": "Language", "value": "DE / FR / IT / EN"},
            {"label": "Currency", "value": "CHF"},
            {"label": "Timezone", "value": "GMT+1"},
        ],
        "best_season": "Autumn (Sep–Nov)",
        "visa_info": "Schengen Area · Cross-border CTA with Liechtenstein",
        "weather": "Alpine winters · Summer hiking above 20°C",
        "avg_price": 2420,
        "popularity": 88,
        "rating": 4.9,
        "reviews": 1780,
        "highlights": [
            "Matterhorn Sunrise",
            "Lucerne Lake",
            "Jungfraujoch Top of Europe",
            "Lavaux Vineyards",
        ],
        "tips": [
            "Swiss Travel Pass saves on trains, boats & cableways",
            "Coins still matter for lockers and public phones",
            "Summer trails can close abruptly — check SLF daily",
        ],
    },
    {
        "slug": "uae",
        "country": "UAE",
        "status": _PUBLISHED,
        "city": "Dubai",
        "tagline": "Skyline meets sandline.",
        "hero_prompt": "Cinematic Dubai Marina skyline at blue hour with Burj Khalifa silhouette in background, palm jumeirah, premium travel editorial photography, ultra realistic",
        "facts": [
            {"label": "Capital", "value": "Abu Dhabi"},
            {"label": "Language", "value": "Arabic (EN widely spoken)"},
            {"label": "Currency", "value": "AED (د.إ)"},
            {"label": "Timezone", "value": "GMT+4"},
        ],
        "best_season": "Winter (Dec–Feb)",
        "visa_info": "Free visa-on-arrival for 100+ nationalities",
        "weather": "Perfect winters · Avoid June–August heat",
        "avg_price": 1760,
        "popularity": 90,
        "rating": 4.7,
        "reviews": 3890,
        "highlights": [
            "Burj Khalifa Sunsets",
            "Sheikh Zayed Grand Mosque",
            "Empty Quarter Dunes",
            "Louvre Abu Dhabi",
        ],
        "tips": [
            "Nol card covers metro, buses and water buses",
            "Reserve desert safaris with a reputable operator",
            "Ramadan timings significantly alter daytime dining",
        ],
        # The source data set uses both "UAE" and its expanded form.
        "aliases": ("United Arab Emirates",),
    },
    {
        "slug": "maldives",
        "country": "Maldives",
        "status": _PUBLISHED,
        "city": "Baa Atoll",
        "tagline": "Paradise distilled.",
        "hero_prompt": "Cinematic Maldives overwater bungalows with glass floor, turquoise lagoon, reef shark silhouette below, premium travel editorial photography, ultra realistic",
        "facts": [
            {"label": "Capital", "value": "Malé"},
            {"label": "Language", "value": "Dhivehi (EN widely spoken)"},
            {"label": "Currency", "value": "MVR / USD accepted"},
            {"label": "Timezone", "value": "GMT+5"},
        ],
        "best_season": "Winter (Dec–Feb)",
        "visa_info": "Free 30-day visa on arrival for all nationalities",
        "weather": "Dry Nov–Apr · Monsoon season May–Oct",
        "avg_price": 3280,
        "popularity": 87,
        "rating": 4.9,
        "reviews": 2140,
        "highlights": [
            "Bioluminescent Beaches",
            "Hanifaru Bay Manta Rays",
            "Underwater Restaurants",
            "Seaplane Transfers",
        ],
        "tips": [
            "Seaplanes stop at sunset — arrive during daylight",
            "All-inclusive packages save on meals and transfers",
            "Respect reef-safe sunscreen policies",
        ],
    },
    {
        "slug": "azerbaijan",
        "country": "Azerbaijan",
        "status": _PUBLISHED,
        "city": "Baku",
        "tagline": "Land of Fire's modern soul.",
        "hero_prompt": "Cinematic Baku Flame Towers illuminated at dusk with Caspian Sea and old city silhouette, premium travel editorial photography, ultra realistic",
        "facts": [
            {"label": "Capital", "value": "Baku"},
            {"label": "Language", "value": "Azerbaijani (EN/RU widely spoken)"},
            {"label": "Currency", "value": "AZN (₼)"},
            {"label": "Timezone", "value": "GMT+4"},
        ],
        "best_season": "Spring (Mar–May)",
        "visa_info": "eVisa in 3 working days / visa-on-arrival at airports",
        "weather": "Sunny 20–28°C spring/autumn · Winter 5–10°C",
        "avg_price": 760,
        "popularity": 82,
        "rating": 4.6,
        "reviews": 980,
        "highlights": [
            "Old City Walls",
            "Gobustan Petroglyphs",
            "Ateshgah Fire Temple",
            "Shaki Caravanserai",
        ],
        "tips": [
            "BakuCard covers transport + 60+ attractions",
            "Shaki is a 6-hour drive — fly to Ganja for a combo trip",
            "Try qutab and shah plov at local chaikhanas",
        ],
    },
    {
        "slug": "georgia",
        "country": "Georgia",
        "status": _PUBLISHED,
        "city": "Svaneti",
        "tagline": "Where the Caucasus sings.",
        "hero_prompt": "Cinematic Svaneti mountain village Mestia at sunrise with ancient stone watchtowers and snow-capped Caucasus, premium travel editorial photography, ultra realistic",
        "facts": [
            {"label": "Capital", "value": "Tbilisi"},
            {"label": "Language", "value": "Georgian (EN/RU widely spoken)"},
            {"label": "Currency", "value": "GEL (₾)"},
            {"label": "Timezone", "value": "GMT+4"},
        ],
        "best_season": "Spring (Mar–May)",
        "visa_info": "Visa-free for 98 nationalities up to 365 days",
        "weather": "Sunny Tbilisi springs · Skiable winters in Gudauri",
        "avg_price": 640,
        "popularity": 85,
        "rating": 4.7,
        "reviews": 1320,
        "highlights": [
            "Kakheti Wine Region",
            "Kazbegi Gergeti Trinity",
            "Martvili Canyon",
            "Uplistsikhe Cave Town",
        ],
        "tips": [
            "Marshrutkas are cheap — book seats online in summer",
            "Try chacha, khinkali and mtsvadi on the same day only if brave",
            "Svaneti passes open mid-June, close late September",
        ],
    },
    {
        "slug": "portugal",
        "country": "Portugal",
        "status": _PUBLISHED,
        "city": "Algarve",
        "tagline": "Atlantic sun and saudade.",
        "hero_prompt": "Cinematic Algarve Benagil Cave drone view at sunset with limestone arches and turquoise water, premium travel editorial photography, ultra realistic",
        "facts": [
            {"label": "Capital", "value": "Lisbon"},
            {"label": "Language", "value": "Portuguese"},
            {"label": "Currency", "value": "EUR (€)"},
            {"label": "Timezone", "value": "GMT+0"},
        ],
        "best_season": "Autumn (Sep–Nov)",
        "visa_info": "Schengen Area · Easy visitor stays",
        "weather": "300+ sunny days · Summer 25–32°C",
        "avg_price": 1120,
        "popularity": 89,
        "rating": 4.8,
        "reviews": 2410,
        "highlights": [
            "Lagos Caves",
            "Sintra Palaces",
            "Porto Wine Cellars",
            "Madeira Levadas",
        ],
        "tips": [
            "Lisbon tram 28 pickpockets are legendary — watch bags",
            "Rent a car for Algarve cliffside villages",
            "Book Benagil cave kayak tours at low tide",
        ],
    },
    {
        "slug": "iceland",
        "country": "Iceland",
        "status": _PUBLISHED,
        "city": "Reykjavik",
        "tagline": "Land of fire, ice and unforgettable light.",
        "hero_prompt": "Cinematic Iceland Skógafoss waterfall with northern lights aurora borealis in green sky, premium travel editorial photography, ultra realistic",
        "facts": [
            {"label": "Capital", "value": "Reykjavík"},
            {"label": "Language", "value": "Icelandic (EN fluent)"},
            {"label": "Currency", "value": "ISK (kr)"},
            {"label": "Timezone", "value": "GMT+0"},
        ],
        "best_season": "Autumn (Sep–Nov)",
        "visa_info": "Schengen Area · Keflavik airport arrivals friendly",
        "weather": "Unpredictable — pack layers and waterproofs year-round",
        "avg_price": 2680,
        "popularity": 86,
        "rating": 4.9,
        "reviews": 1580,
        "highlights": [
            "Ring Road Itinerary",
            "Jökulsárlón Glacier Lagoon",
            "Reynisfjara Black Beach",
            "Landmannalaugar Highlands",
        ],
        "tips": [
            "Rent a 4x4 for F-roads in summer",
            "Aurora chase only on clear, KP-index 3+ nights",
            "Pre-book Blue Lagoon — it sells out",
        ],
    },
    {
        "slug": "morocco",
        "country": "Morocco",
        "status": _HIDDEN,
        "city": "Marrakech",
        "tagline": "Colors, spices, mountains, dunes.",
        "hero_prompt": "Cinematic Marrakech medina Jemaa el-Fnaa at dusk with orange lanterns and smoke from food stalls, premium travel editorial photography, ultra realistic",
        "facts": [
            {"label": "Capital", "value": "Rabat"},
            {"label": "Language", "value": "Arabic / Berber / FR"},
            {"label": "Currency", "value": "MAD (د.م.)"},
            {"label": "Timezone", "value": "GMT+1"},
        ],
        "best_season": "Autumn (Sep–Nov)",
        "visa_info": "Visa-free for 70+ nationalities · 90 days",
        "weather": "Spring 18–28°C · Avoid desert July–August heat",
        "avg_price": 920,
        "popularity": 84,
        "rating": 4.6,
        "reviews": 1840,
        "highlights": [
            "Merzouga Sahara Dunes",
            "Chefchaouen Blue City",
            "Fes Medina Tannery",
            "Ouzoud Waterfalls",
        ],
        "tips": [
            "Exchange MAD inside the country for better rates",
            "Negotiate politely — first price is rarely the final one",
            "A private desert camp beats a group one every time",
        ],
    },
    {
        "slug": "montenegro",
        "country": "Montenegro",
        "status": _HIDDEN,
        "city": "Kotor",
        "tagline": "The Adriatic's quietest crown jewel.",
        "hero_prompt": "Cinematic Kotor Bay sunrise with medieval walled town, church steeples and mountain reflections, premium travel editorial photography, ultra realistic",
        "facts": [
            {"label": "Capital", "value": "Podgorica"},
            {"label": "Language", "value": "Montenegrin (EN spoken)"},
            {"label": "Currency", "value": "EUR (€)"},
            {"label": "Timezone", "value": "GMT+1"},
        ],
        "best_season": "Autumn (Sep–Nov)",
        "visa_info": "Schengen-friendly · Simplified stays 30–90 days",
        "weather": "25–30°C summer · Winter ski in Kolašin",
        "avg_price": 980,
        "popularity": 80,
        "rating": 4.7,
        "reviews": 720,
        "highlights": [
            "Kotor Fortress Hike",
            "Perast Our Lady of the Rocks",
            "Durmitor Black Lake",
            "Sveti Stefan Island",
        ],
        "tips": [
            "Kotor Old Town parking is a nightmare — stay a 10-min walk away",
            "Rent a boat for Our Lady of the Rocks instead of the crowded ferry",
            "Try pršut and rakija on the coast",
        ],
    },
    {
        "slug": "vietnam",
        "country": "Vietnam",
        "status": _HIDDEN,
        "city": "Hạ Long",
        "tagline": "Emerald waters, rice terraces, soulful streets.",
        "hero_prompt": "Cinematic Halong Bay limestone karsts at dawn with junk boat sail, emerald water, premium travel editorial photography, ultra realistic",
        "facts": [
            {"label": "Capital", "value": "Hanoi"},
            {"label": "Language", "value": "Vietnamese"},
            {"label": "Currency", "value": "VND (₫)"},
            {"label": "Timezone", "value": "GMT+7"},
        ],
        "best_season": "Autumn (Sep–Nov)",
        "visa_info": "eVisa 90 days · Visa-free short stays for many nations",
        "weather": "Hanoi cool winters · Saigon tropical year-round",
        "avg_price": 860,
        "popularity": 83,
        "rating": 4.7,
        "reviews": 1660,
        "highlights": [
            "Sapa Rice Terraces",
            "Hội An Old Town",
            "Phong Nha-Ke Bang Caves",
            "Mekong Delta Floating Markets",
        ],
        "tips": [
            "Grab taxi apps to avoid meter scams",
            "Motorbike rental requires an IDP for insurance",
            "Book Hội An tailor-made clothes with 3+ fittings",
        ],
    },
)


@dataclass
class SeedResult:
    """Counts of rows created by a single :func:`seed_destinations` run."""

    countries_created: int = 0
    cities_created: int = 0
    translations_created: int = 0
    aliases_created: int = 0

    @property
    def destinations_created(self) -> int:
        return self.countries_created + self.cities_created


def _find_root(db: Session, slug: str) -> Destination | None:
    return (
        db.query(Destination)
        .filter(Destination.slug == slug, Destination.parent_id.is_(None))
        .first()
    )


def _find_child(db: Session, parent_id: int, slug: str) -> Destination | None:
    return (
        db.query(Destination)
        .filter(Destination.slug == slug, Destination.parent_id == parent_id)
        .first()
    )


def _ensure_translation(
    db: Session,
    destination: Destination,
    entry: dict | None,
    name: str,
    tagline: str | None,
) -> int:
    """Create the English translation if absent; never overwrite an existing one."""
    existing = (
        db.query(DestinationTranslation)
        .filter(
            DestinationTranslation.destination_id == destination.id,
            DestinationTranslation.locale == DestinationLocale.EN,
        )
        .first()
    )
    if existing is not None:
        return 0

    translation = DestinationTranslation(
        destination_id=destination.id,
        locale=DestinationLocale.EN,
        name=name,
        tagline=tagline,
    )
    if entry is not None:
        translation.best_season_text = entry["best_season"]
        translation.visa_info = entry["visa_info"]
        translation.weather = entry["weather"]
        translation.highlights = _json(entry["highlights"])
        translation.tips = _json(entry["tips"])
        translation.facts = _json(entry["facts"])
    db.add(translation)
    db.flush()
    return 1


def _ensure_alias(db: Session, destination: Destination, alias_text: str) -> bool:
    """Create a curated alias if absent; returns ``True`` when a row is created."""
    normalized = normalize_alias(alias_text)
    existing = (
        db.query(DestinationAlias).filter(DestinationAlias.alias == normalized).first()
    )
    if existing is not None:
        return False

    db.add(
        DestinationAlias(
            destination_id=destination.id,
            alias=normalized,
            locale=None,
        )
    )
    db.flush()
    return True


def seed_destinations(db: Session, *, commit: bool = False) -> SeedResult:
    """Idempotently seed the destination catalog from :data:`SOURCE_DESTINATIONS`.

    Uses the caller-provided ``Session`` and, by default, does **not** commit -
    the caller owns the transaction and may ``rollback()`` to undo the whole run.
    Existing rows are left untouched so admin-managed content is preserved. The
    seeder never deletes destination rows and never touches packages.
    """
    result = SeedResult()

    for order, entry in enumerate(SOURCE_DESTINATIONS):
        country = _find_root(db, entry["slug"])
        if country is None:
            country = Destination(
                slug=entry["slug"],
                destination_type=DestinationType.COUNTRY,
                status=entry["status"],
                hero_image_url=_build_image(entry["hero_prompt"]),
                hero_prompt=entry["hero_prompt"],
                avg_price=entry["avg_price"],
                popularity=entry["popularity"],
                rating=entry["rating"],
                reviews_count=entry["reviews"],
                sort_order=order,
            )
            db.add(country)
            db.flush()
            result.countries_created += 1

        result.translations_created += _ensure_translation(
            db, country, entry, entry["country"], entry["tagline"]
        )

        city_name = entry["city"]
        city_slug = _slugify(city_name)
        city = _find_child(db, country.id, city_slug)
        if city is None:
            city = Destination(
                slug=city_slug,
                destination_type=DestinationType.CITY,
                parent_id=country.id,
                status=entry["status"],
                sort_order=0,
            )
            db.add(city)
            db.flush()
            result.cities_created += 1
            result.translations_created += _ensure_translation(
                db, city, None, city_name, None
            )

        for alias_text in entry.get("aliases", ()):
            if _ensure_alias(db, country, alias_text):
                result.aliases_created += 1

    if commit:
        db.commit()
    return result
