"""A set's card list must not blank details an earlier lookup filled in."""

import datetime
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base
from models import Card, Set
from services import card_metadata
from services.card_upsert import upsert_card
from services.pokemon_api import parse_card_for_db
from services.sync_service import _sync_set_card_catalogue

FULL = {
    "id": "base1-1", "localId": "1", "name": "Pikachu", "category": "Pokemon",
    "rarity": "Rare", "hp": 60, "types": ["Lightning"], "illustrator": "Arita",
    "stage": "Basic", "dexId": [25], "attacks": [{"name": "Zap"}], "retreat": 1,
    "set": {"id": "base1"},
}
BRIEF = {"id": "base1-1", "localId": "1", "name": "Pikachu (corrected)"}
DETAILS = (
    "rarity", "supertype", "types", "subtypes", "artist", "hp", "dex_ids",
    "attacks", "stage", "retreat", "playable_fingerprint", "cardmarket_products",
)


class CardUpdateCase(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        self.db = sessionmaker(bind=engine, autoflush=False)()
        self.addCleanup(self.db.close)
        self.set = Set(id="base1_en", tcg_set_id="base1", name="Base", total=1, lang="en")
        self.db.add(self.set)
        self.db.commit()

    def add_full(self, **changes):
        card = upsert_card(self.db, {**parse_card_for_db(FULL, lang="en"), **changes})
        self.db.commit()
        return card


class PartialUpdateTests(CardUpdateCase):
    def test_a_set_refresh_keeps_details_and_still_applies_what_it_has(self):
        card = self.add_full()
        before = {field: getattr(card, field) for field in DETAILS}
        self.assertNotIn(None, before.values())

        _sync_set_card_catalogue(
            self.db, [self.set], card_list_cache={("base1", "en"): [dict(BRIEF)]},
        )

        self.db.refresh(card)
        self.assertEqual({field: getattr(card, field) for field in DETAILS}, before)
        self.assertEqual(card.name, "Pikachu (corrected)")

    def test_a_full_lookup_can_still_clear_a_field(self):
        card = self.add_full()
        upsert_card(self.db, parse_card_for_db({**FULL, "illustrator": None}, lang="en"))
        self.assertIsNone(card.artist)

    def test_artwork_marker_clears_only_when_artwork_arrives(self):
        card = self.add_full(images_small="de.webp", image_source_lang="de")
        upsert_card(self.db, parse_card_for_db(BRIEF, lang="en"), partial=True)
        self.assertEqual((card.images_small, card.image_source_lang), ("de.webp", "de"))
        upsert_card(
            self.db, parse_card_for_db({**BRIEF, "image": "https://x/en"}, lang="en"), partial=True,
        )
        self.assertEqual((card.images_small, card.image_source_lang), ("https://x/en/low.webp", None))

    def test_a_native_row_replacing_a_borrowed_one_is_looked_up_next(self):
        card = self.add_full(data_source_lang="de")
        card.last_metadata_enrichment_attempt_at = datetime.datetime.utcnow()
        upsert_card(self.db, parse_card_for_db(BRIEF, lang="en"), partial=True)
        self.assertIsNone(card.data_source_lang)
        self.assertIsNone(card.last_metadata_enrichment_attempt_at)


class RefreshQueueTests(CardUpdateCase):
    def add(self, number, *, complete, days_ago):
        attempted = datetime.datetime.utcnow() - datetime.timedelta(days=days_ago)
        source = {**FULL, "id": f"base1-{number}", "localId": str(number)}
        card = self.add_full(**parse_card_for_db(source, lang="en"))
        card.price_market, card.last_metadata_enrichment_attempt_at = 5.0, attempted
        if not complete:
            card.rarity = None
        self.db.commit()
        return card

    def run_queue(self, limit):
        asked = []

        def get_card(card_id, lang="en"):
            asked.append(card_id)
            return {**FULL, "id": card_id, "rarity": "Corrected"}

        with patch.object(card_metadata.pokemon_api, "get_card", side_effect=get_card):
            return asked, card_metadata.enrich_missing_card_metadata(self.db, limit=limit)

    def test_incomplete_first_then_complete_after_a_month(self):
        self.add(1, complete=True, days_ago=60)
        self.add(2, complete=True, days_ago=10)
        self.add(3, complete=False, days_ago=8)
        self.add(4, complete=False, days_ago=1)
        asked, result = self.run_queue(limit=10)
        self.assertEqual(asked, ["base1-3", "base1-1"])
        self.assertEqual((result["attempted"], result["refreshed"]), (2, 1))

    def test_the_two_queues_share_one_limit(self):
        self.add(1, complete=True, days_ago=60)
        self.add(3, complete=False, days_ago=8)
        self.assertEqual(self.run_queue(limit=1)[0], ["base1-3"])

    def test_refreshing_a_complete_card_leaves_its_price_alone(self):
        card = self.add(1, complete=True, days_ago=60)
        self.run_queue(limit=1)
        self.db.refresh(card)
        self.assertEqual((card.rarity, card.price_market), ("Corrected", 5.0))


if __name__ == "__main__":
    unittest.main()
