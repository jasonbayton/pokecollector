"""A photo is of a physical card, so app-only printings are never offered."""

import unittest
from unittest.mock import AsyncMock, Mock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from api.recognize import _local_catalogue_candidates, _search_and_rank_candidates
from database import Base
from models import Card, Set


def client_returning(cards, status=200):
    response = Mock(status_code=status)
    response.json = Mock(return_value=cards)
    client = AsyncMock()
    client.get = AsyncMock(return_value=response)
    context = AsyncMock()
    context.__aenter__ = AsyncMock(return_value=client)
    context.__aexit__ = AsyncMock(return_value=False)
    return Mock(return_value=context)


def brief(card_id, series="sv"):
    set_id, number = card_id.rsplit("-", 1)
    return {
        "id": card_id, "localId": number, "name": "Magnezone",
        "image": f"https://assets.tcgdex.net/en/{series}/{set_id}/{number}",
    }


class DigitalCandidateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)
        for set_id, digital in (("B1a", True), ("sv1", False)):
            self.db.add(Set(
                id=f"{set_id}_en", tcg_set_id=set_id, abbreviation=set_id, name=set_id,
                lang="en", is_digital=digital,
            ))
            self.db.add(Card(
                id=f"{set_id}-026_en", tcg_card_id=f"{set_id}-026", name="Magnezone",
                set_id=set_id, number="026", lang="en", is_digital=digital, is_custom=False,
            ))
        self.db.commit()
        self.enterContext(patch("api.recognize._fill_candidate_details", new=AsyncMock()))

    async def search(self, cards, **info):
        with patch("api.recognize.httpx.AsyncClient", client_returning(cards)):
            found, _count = await _search_and_rank_candidates(
                self.db, {"name": "Magnezone", "language": "en", **info},
            )
        return [card["tcg_card_id"] for card in found]

    async def test_name_search_drops_synced_and_unsynced_digital_sets(self):
        no_artwork = {**brief("B1a-026"), "image": None}
        cards = [no_artwork, brief("A9-001", "tcgp"), brief("sv1-026")]
        self.assertEqual(await self.search(cards), ["sv1-026"])

    async def test_digital_printings_do_not_use_up_the_shortlist(self):
        cards = [brief(f"A9-{n:03}", "tcgp") for n in range(1, 60)] + [brief("sv1-026")]
        self.assertEqual(await self.search(cards), ["sv1-026"])

    async def test_code_lookup_does_not_return_a_digital_card(self):
        found = await self.search([brief("B1a-026", "tcgp")], set_code="B1a", number_local="026")
        self.assertEqual(found, [])

    def test_the_offline_copy_is_filtered_too(self):
        found = _local_catalogue_candidates(self.db, {}, [("en", "Magnezone")])
        self.assertEqual([card["tcg_card_id"] for card in found], ["sv1-026"])


if __name__ == "__main__":
    unittest.main()
