"""Searching for a card by set code and number, such as "30C 001"."""

import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.auth import get_current_user
from api.cards import router
from database import Base, get_db
from models import Card, Set, User


class CodeNumberSearchTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)
        user = User(username="a", hashed_password="x", role="admin")
        self.db.add_all([
            user,
            Set(id="30th_en", tcg_set_id="30th", name="30th", abbreviation="30C", lang="en"),
            Set(id="sv1_en", tcg_set_id="sv1", name="SV", abbreviation="SVI", lang="en"),
            Card(id="30th-001_en", tcg_card_id="30th-001", name="Pikachu", set_id="30th", number="001", lang="en"),
            Card(id="sv1-001_en", tcg_card_id="sv1-001", name="Sprigatito", set_id="sv1", number="001", lang="en"),
            Card(id="sv1-007_en", tcg_card_id="sv1-007", name="Unit 151 025", set_id="sv1", number="007", lang="en"),
        ])
        self.db.commit()
        app = FastAPI()
        app.include_router(router, prefix="/api/cards")
        app.dependency_overrides[get_db] = lambda: self.db
        app.dependency_overrides[get_current_user] = lambda: user
        self.client = TestClient(app)
        self.enterContext(patch("api.cards.pokemon_api.get_all_sets", return_value=[]))
        self.enterContext(patch("api.cards.pokemon_api.get_set_cards", return_value={"cards": []}))
        self.enterContext(patch("api.cards.enrich_card_metadata_ids_in_background"))

    def search(self, name):
        response = self.client.get("/api/cards/search", params={"name": name, "lang": "en"})
        self.assertEqual(response.status_code, 200)
        return [card["id"] for card in response.json()["data"]]

    def test_codes_may_start_with_a_digit(self):
        self.assertEqual(self.search("30C 001"), ["30th-001_en"])
        self.assertEqual(self.search("30c 1"), ["30th-001_en"])
        self.assertEqual(self.search("SVI 001"), ["sv1-001_en"])

    def test_an_unknown_code_is_searched_as_a_name(self):
        self.assertEqual(self.search("151 025"), ["sv1-007_en"])

    def test_a_known_set_without_that_card_finds_nothing(self):
        self.assertEqual(self.search("30C 999"), [])


if __name__ == "__main__":
    unittest.main()
