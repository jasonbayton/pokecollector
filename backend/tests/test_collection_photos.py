"""The owner's own photo of a card the catalogue has no scan of.

About one card in fourteen has no TCGdex image — trainer kits, Japanese
printings, the newest energy subsets — and the collection shows an anonymous
card back for every one of them. This lets the owner supply a photograph of the
actual card instead.

Most of what is asserted here is access control. A photograph of a card is also
a photograph of whatever it was resting on, and the obvious place to have put it
— the shared `cards` catalogue, served by the unauthenticated /api/images router
— would have handed every user's photos to anyone who could reach the instance.
It is keyed by owner and catalogue card, and the tests below hold that privacy
boundary and the sharing across grouped collection rows in place.
"""

import io
import unittest
from unittest.mock import patch

try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from PIL import Image

    from api.auth import get_current_user
    from api.collection import _annotate_scan_photos, router as collection_router
    from api.settings import router as settings_router
    from database import get_db
    API_TEST_DEPS_AVAILABLE = True
except ModuleNotFoundError:
    API_TEST_DEPS_AVAILABLE = False


def _fake_jpeg_bytes(color=(200, 30, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (24, 34), color).save(buf, format="JPEG")
    return buf.getvalue()


def _dominant_colour(data: bytes) -> tuple[int, int, int]:
    """Identify a photo by what it looks like rather than by its bytes.

    Storing re-encodes to strip EXIF, so the file that comes back is never the
    file that went in — but it is the same picture, which is what matters. Each
    fixture is a solid colour, so rounding away JPEG noise identifies it exactly.
    """
    pixel = Image.open(io.BytesIO(data)).convert("RGB").resize((1, 1)).getpixel((0, 0))
    return tuple(round(channel / 32) for channel in pixel)


@unittest.skipUnless(API_TEST_DEPS_AVAILABLE, "FastAPI/httpx are not installed in this lightweight test environment")
class CollectionPhotoTests(unittest.TestCase):
    def setUp(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool
        from database import Base
        from models import Card, CollectionItem, Set, User

        # TestClient serves requests on another thread, so an in-memory SQLite
        # DB has to share one connection across threads to stay visible.
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()

        self.owner = User(username="owner", hashed_password="x")
        self.other = User(username="other", hashed_password="x")
        self.db.add_all([self.owner, self.other])
        self.db.commit()
        self.current_user = self.owner

        # A card with no catalogue scan — the case this whole feature exists for.
        self.db.add(Set(id="pmcg2", name="Pokemon Jungle", lang="ja"))
        self.db.add(Card(id="pmcg2-035", name="プリン", set_id="pmcg2", number="035", lang="ja"))
        self.db.commit()

        self.entry = CollectionItem(card_id="pmcg2-035", user_id=self.owner.id, quantity=1, lang="ja")
        self.db.add(self.entry)
        self.db.commit()

        app = FastAPI()
        app.include_router(collection_router, prefix="/api/collection")
        app.include_router(settings_router, prefix="/api/settings")
        app.dependency_overrides[get_current_user] = lambda: self.current_user
        app.dependency_overrides[get_db] = lambda: self.db
        self.client = TestClient(app)

    def tearDown(self):
        self.db.close()

    def _upload(self, colour=(200, 30, 30), data=None):
        return self.client.post(
            f"/api/collection/{self.entry.id}/photo",
            files={"file": ("card.jpg", data or _fake_jpeg_bytes(colour), "image/jpeg")},
        )

    def test_a_photo_can_be_attached_and_read_back(self):
        self.assertEqual(self._upload().status_code, 200)
        resp = self.client.get(f"/api/collection/{self.entry.id}/photo")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers["content-type"], "image/jpeg")
        self.assertEqual(resp.headers["cache-control"], "no-store")
        self.assertIn("Authorization", resp.headers["vary"])
        # Not compared byte for byte: storing re-encodes to strip EXIF, so what
        # comes back is the same picture rather than the same file.
        self.assertEqual(_dominant_colour(resp.content), _dominant_colour(_fake_jpeg_bytes()))

    def test_a_second_upload_replaces_rather_than_duplicates(self):
        """Re-photographing a card should overwrite. The unique constraint means
        getting this wrong is an error, not a duplicate."""
        self._upload()
        self.assertEqual(self._upload(colour=(20, 180, 90)).status_code, 200)
        resp = self.client.get(f"/api/collection/{self.entry.id}/photo")
        self.assertEqual(_dominant_colour(resp.content), _dominant_colour(_fake_jpeg_bytes((20, 180, 90))))

    def test_all_grouped_rows_for_the_same_card_share_one_photo(self):
        from models import CollectionItem

        second = CollectionItem(
            card_id=self.entry.card_id,
            user_id=self.owner.id,
            quantity=1,
            condition="LP",
            lang="ja",
        )
        self.db.add(second)
        self.db.commit()

        self._upload()
        self.assertEqual(self.client.get(f"/api/collection/{second.id}/photo").status_code, 200)
        _annotate_scan_photos(self.db, self.owner, [self.entry, second])
        self.assertTrue(self.entry.has_scan_photo)
        self.assertTrue(second.has_scan_photo)

    def test_language_change_deletes_photo_after_final_old_reference(self):
        from models import Card

        self.db.add(Card(id="pmcg2-035_de", name="Pummeluff", set_id="pmcg2", number="035", lang="de"))
        self.db.commit()
        self._upload()

        response = self.client.put(
            f"/api/collection/{self.entry.id}",
            json={"lang": "de"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["card_id"], "pmcg2-035_de")
        self.assertEqual(self.client.get(f"/api/collection/{self.entry.id}/photo").status_code, 404)

    def test_language_change_keeps_photo_when_old_reference_remains(self):
        from models import Card, CollectionItem

        self.db.add(Card(id="pmcg2-035_de", name="Pummeluff", set_id="pmcg2", number="035", lang="de"))
        remaining = CollectionItem(
            card_id=self.entry.card_id,
            user_id=self.owner.id,
            quantity=1,
            condition="LP",
            lang="ja",
        )
        self.db.add(remaining)
        self.db.commit()
        self._upload()

        response = self.client.put(
            f"/api/collection/{self.entry.id}",
            json={"lang": "de"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get(f"/api/collection/{remaining.id}/photo").status_code, 200)
        self.assertEqual(self.client.get(f"/api/collection/{self.entry.id}/photo").status_code, 404)

    def test_editing_into_an_existing_identity_merges_the_two_rows(self):
        """Still never a 500 from the unique index - but no longer a refusal.

        Correcting a mis-filed row onto an identity that already exists means
        the two hold the same cards. Refusing left the owner to delete one by
        hand and remember to add its copies to the other.
        """
        from models import CollectionItem

        survivor = CollectionItem(
            card_id=self.entry.card_id,
            user_id=self.owner.id,
            quantity=1,
            condition="LP",
            variant="Normal",
            lang="ja",
        )
        self.db.add(survivor)
        self.db.commit()
        survivor_id = survivor.id
        absorbed_id = self.entry.id
        absorbed_quantity = self.entry.quantity

        response = self.client.put(
            f"/api/collection/{absorbed_id}",
            json={"condition": "LP"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["id"], survivor_id)
        self.assertIsNone(self.db.get(CollectionItem, absorbed_id))
        self.db.expire_all()
        self.assertEqual(
            self.db.get(CollectionItem, survivor_id).quantity, 1 + absorbed_quantity
        )

    def test_a_merge_carries_the_new_quantity_rather_than_the_old_one(self):
        # Changing quantity and identity in one edit must move what was asked
        # for, not the value being replaced.
        from models import CollectionItem

        survivor = CollectionItem(
            card_id=self.entry.card_id, user_id=self.owner.id, quantity=1,
            condition="LP", variant="Normal", lang="ja",
        )
        self.db.add(survivor)
        self.db.commit()
        survivor_id = survivor.id

        response = self.client.put(
            f"/api/collection/{self.entry.id}",
            json={"condition": "LP", "quantity": 4},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.db.expire_all()
        self.assertEqual(self.db.get(CollectionItem, survivor_id).quantity, 5)

    def test_a_source_deleted_before_the_lock_is_not_merged_anyway(self):
        """Reading before locking makes every pre-lock fact provisional.

        remove_from_collection takes no owner advisory lock, so it can delete
        and archive this row in the gap. Falling back to the stale object added
        its copies to the survivor and returned 200, leaving them both active
        here and restorable from the recycle bin.
        """
        from models import CollectionItem
        from api import collection as collection_module

        survivor = CollectionItem(
            card_id=self.entry.card_id, user_id=self.owner.id, quantity=1,
            condition="LP", variant="Normal", lang="ja",
        )
        self.db.add(survivor)
        self.db.commit()
        survivor_id, doomed_id = survivor.id, self.entry.id

        real_lock = collection_module._lock_collection_rows

        def delete_it_first(db, user_id, item_ids):
            db.query(CollectionItem).filter(CollectionItem.id == doomed_id).delete()
            db.flush()
            return real_lock(db, user_id, item_ids)

        with patch.object(collection_module, "_lock_collection_rows", delete_it_first):
            response = self.client.put(
                f"/api/collection/{doomed_id}", json={"condition": "LP"},
            )

        self.assertEqual(response.status_code, 404, response.text)
        self.db.expire_all()
        self.assertEqual(
            self.db.get(CollectionItem, survivor_id).quantity, 1,
            "copies from a row that no longer existed were added to the survivor",
        )

    def test_a_product_link_committed_before_the_lock_stops_the_merge(self):
        # The guards read tables this row does not lock. A product writer takes
        # no owner advisory lock, so it can link the row in the gap - and
        # ProductCard holds its reference without a foreign key, so nothing at
        # the database level would stop the merge deleting it.
        import datetime
        from models import CollectionItem, ProductCard, ProductPurchase
        from api import collection as collection_module

        survivor = CollectionItem(
            card_id=self.entry.card_id, user_id=self.owner.id, quantity=1,
            condition="LP", variant="Normal", lang="ja",
        )
        product = ProductPurchase(
            user_id=self.owner.id, product_name="Box", purchase_price=10.0,
            purchase_date=datetime.date(2026, 1, 1), lifecycle_status="opened",
        )
        self.db.add_all([survivor, product])
        self.db.commit()
        survivor_id, source_id = survivor.id, self.entry.id

        real_lock = collection_module._lock_collection_rows

        def link_it_first(db, user_id, item_ids):
            db.add(ProductCard(
                user_id=self.owner.id, product_id=product.id, card_id=self.entry.card_id,
                collection_item_id=source_id, initial_quantity=1, active_quantity=1,
                sold_quantity=0,
            ))
            db.flush()
            return real_lock(db, user_id, item_ids)

        with patch.object(collection_module, "_lock_collection_rows", link_it_first):
            response = self.client.put(
                f"/api/collection/{source_id}", json={"condition": "LP"},
            )

        self.assertEqual(response.status_code, 409, response.text)
        self.db.expire_all()
        self.assertIsNotNone(
            self.db.get(CollectionItem, source_id),
            "a row an active product card points at was deleted",
        )
        self.assertEqual(self.db.get(CollectionItem, survivor_id).quantity, 1)

    def test_a_merge_folds_two_entries_in_the_same_binder(self):
        # Blind reassignment violates uq_binder_collection_item when the binder
        # already holds the survivor. merge_binder_cards folds the entries and
        # reparents the physical slots.
        from models import Binder, BinderCard, CollectionItem

        survivor = CollectionItem(
            card_id=self.entry.card_id, user_id=self.owner.id, quantity=1,
            condition="LP", variant="Normal", lang="ja",
        )
        binder = Binder(name="Both", user_id=self.owner.id, binder_type="collection")
        self.db.add_all([survivor, binder])
        self.db.commit()
        self.db.add_all([
            BinderCard(binder_id=binder.id, card_id=survivor.card_id,
                       collection_item_id=survivor.id, required_quantity=1),
            BinderCard(binder_id=binder.id, card_id=self.entry.card_id,
                       collection_item_id=self.entry.id, required_quantity=1),
        ])
        self.db.commit()
        survivor_id = survivor.id

        response = self.client.put(
            f"/api/collection/{self.entry.id}", json={"condition": "LP"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.db.expire_all()
        entries = self.db.query(BinderCard).filter(
            BinderCard.binder_id == binder.id
        ).all()
        self.assertEqual(len(entries), 1, "the two entries were not folded together")
        self.assertEqual(entries[0].collection_item_id, survivor_id)
        self.assertEqual(entries[0].required_quantity, 2)

    def test_a_language_merge_moves_the_binder_onto_the_surviving_printing(self):
        # The entry must not keep pointing at the old catalogue card: the
        # binder would render that artwork, name and valuation while taking
        # its language from the survivor.
        from models import Binder, BinderCard, Card, CollectionItem

        from services import pokemon_api

        tcg_id, _ = pokemon_api.strip_lang_suffix(self.entry.card_id)
        german = Card(id=f"{tcg_id}_de", tcg_card_id=tcg_id, name="Glurak",
                      lang="de", is_custom=False)
        self.db.add(german)
        survivor = CollectionItem(
            card_id=german.id, user_id=self.owner.id, quantity=1,
            condition=self.entry.condition, variant=self.entry.variant, lang="de",
        )
        binder = Binder(name="Lang", user_id=self.owner.id, binder_type="collection")
        self.db.add_all([survivor, binder])
        self.db.commit()
        slot = BinderCard(binder_id=binder.id, card_id=self.entry.card_id,
                          collection_item_id=self.entry.id, required_quantity=1)
        self.db.add(slot)
        self.db.commit()
        slot_id = slot.id

        response = self.client.put(
            f"/api/collection/{self.entry.id}", json={"lang": "de"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.db.expire_all()
        moved = self.db.get(BinderCard, slot_id)
        self.assertEqual(moved.card_id, german.id, "the binder kept the old printing")

    def test_an_explicit_null_quantity_is_refused_rather_than_read_as_zero(self):
        # Treated as zero, a merge moved nothing and deleted the source anyway:
        # two single copies silently became one.
        from models import CollectionItem

        survivor = CollectionItem(
            card_id=self.entry.card_id, user_id=self.owner.id, quantity=1,
            condition="LP", variant="Normal", lang="ja",
        )
        self.db.add(survivor)
        self.db.commit()
        survivor_id = survivor.id

        response = self.client.put(
            f"/api/collection/{self.entry.id}",
            json={"condition": "LP", "quantity": None},
        )

        self.assertEqual(response.status_code, 422, response.text)
        self.db.expire_all()
        self.assertIsNotNone(self.db.get(CollectionItem, self.entry.id))
        self.assertEqual(self.db.get(CollectionItem, survivor_id).quantity, 1)

    def test_a_merge_moves_binder_slots_rather_than_orphaning_them(self):
        # collection_item_id is a real foreign key, so a slot left pointing at
        # the absorbed row would break the delete.
        from models import Binder, BinderCard, CollectionItem

        survivor = CollectionItem(
            card_id=self.entry.card_id, user_id=self.owner.id, quantity=1,
            condition="LP", variant="Normal", lang="ja",
        )
        binder = Binder(name="Slots", user_id=self.owner.id, binder_type="collection")
        self.db.add_all([survivor, binder])
        self.db.commit()
        slot = BinderCard(
            binder_id=binder.id, card_id=self.entry.card_id,
            collection_item_id=self.entry.id, required_quantity=1,
        )
        self.db.add(slot)
        self.db.commit()
        survivor_id, slot_id = survivor.id, slot.id

        response = self.client.put(
            f"/api/collection/{self.entry.id}",
            json={"condition": "LP"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.db.expire_all()
        self.assertEqual(self.db.get(BinderCard, slot_id).collection_item_id, survivor_id)

    def test_the_stored_photo_carries_no_exif(self):
        """The reason normalisation exists: a phone photo carries GPS, a camera
        serial and a timestamp, none of which describe a Pokémon card."""
        img = Image.new("RGB", (60, 80), (200, 30, 30))
        exif = img.getexif()
        exif[0x010F] = "TestPhone"
        exif[0x8825] = {1: "S", 2: (33.0, 52.0, 0.0)}
        buf = io.BytesIO()
        img.save(buf, format="JPEG", exif=exif)
        self.assertTrue(dict(Image.open(io.BytesIO(buf.getvalue())).getexif()))

        self._upload(data=buf.getvalue())
        stored = self.client.get(f"/api/collection/{self.entry.id}/photo").content
        self.assertFalse(dict(Image.open(io.BytesIO(stored)).getexif()))

    def test_another_user_cannot_read_the_photo(self):
        self._upload()
        self.current_user = self.other
        self.assertEqual(self.client.get(f"/api/collection/{self.entry.id}/photo").status_code, 404)

    def test_another_user_cannot_upload_onto_someone_elses_card(self):
        self.current_user = self.other
        self.assertEqual(self._upload().status_code, 404)

    def test_another_user_cannot_delete_the_photo(self):
        self._upload()
        self.current_user = self.other
        self.assertEqual(self.client.delete(f"/api/collection/{self.entry.id}/photo").status_code, 404)

    def test_uploading_junk_is_refused(self):
        resp = self._upload(data=b"not an image at all")
        self.assertEqual(resp.status_code, 400)

    def test_upload_larger_than_limit_is_refused(self):
        from services.collection_photos import MAX_UPLOAD_BYTES

        resp = self._upload(data=b"x" * (MAX_UPLOAD_BYTES + 1))
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["detail"], "Image too large")

    def test_a_photo_cannot_be_attached_to_a_collection_row_that_does_not_exist(self):
        resp = self.client.post(
            "/api/collection/99999/photo",
            files={"file": ("card.jpg", _fake_jpeg_bytes(), "image/jpeg")},
        )
        self.assertEqual(resp.status_code, 404)

    def test_removing_the_photo_falls_back_to_the_catalogue(self):
        self._upload()
        self.assertEqual(self.client.delete(f"/api/collection/{self.entry.id}/photo").status_code, 200)
        self.assertEqual(self.client.get(f"/api/collection/{self.entry.id}/photo").status_code, 404)

    def test_an_item_with_no_photo_reports_no_photo(self):
        self.assertEqual(self.client.get(f"/api/collection/{self.entry.id}/photo").status_code, 404)

    def test_the_listing_flag_tracks_the_photo(self):
        """The frontend decides whether to fetch the bytes from this flag alone,
        so it has to follow the photo in both directions."""
        _annotate_scan_photos(self.db, self.owner, [self.entry])
        self.assertFalse(self.entry.has_scan_photo)

        self._upload()
        _annotate_scan_photos(self.db, self.owner, [self.entry])
        self.assertTrue(self.entry.has_scan_photo)

        self.client.delete(f"/api/collection/{self.entry.id}/photo")
        _annotate_scan_photos(self.db, self.owner, [self.entry])
        self.assertFalse(self.entry.has_scan_photo)

    def test_the_listing_flag_is_not_set_from_another_users_photos(self):
        self._upload()
        _annotate_scan_photos(self.db, self.other, [self.entry])
        self.assertFalse(self.entry.has_scan_photo)

    def test_delete_all_removes_only_the_current_users_card_photos(self):
        from models import CollectionItem

        other_entry = CollectionItem(
            card_id=self.entry.card_id,
            user_id=self.other.id,
            quantity=1,
            lang="ja",
        )
        self.db.add(other_entry)
        self.db.commit()

        self._upload(colour=(200, 30, 30))
        self.current_user = self.other
        other_upload = self.client.post(
            f"/api/collection/{other_entry.id}/photo",
            files={"file": ("card.jpg", _fake_jpeg_bytes((20, 180, 90)), "image/jpeg")},
        )
        self.assertEqual(other_upload.status_code, 200)

        self.current_user = self.owner
        response = self.client.delete("/api/settings/card-photos")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["deleted"], 1)
        self.assertEqual(self.client.get(f"/api/collection/{self.entry.id}/photo").status_code, 404)

        self.current_user = self.other
        self.assertEqual(self.client.get(f"/api/collection/{other_entry.id}/photo").status_code, 200)

    def test_photo_outlives_the_last_row_because_the_deletion_is_recoverable(self):
        """Deliberate divergence from upstream, retested rather than deleted.

        Upstream removes the owner's photo once the last collection row for a
        card goes, which is correct where a deletion is final. In this fork a
        deletion is archived to the recycle bin and can be restored, so
        destroying the photo at the same moment would hand back a card whose
        image had been thrown away behind the user's back. The photo is kept;
        Settings still offers "Delete my card photos" for clearing them on
        purpose.
        """
        from models import CollectionCardPhoto, CollectionItem

        second = CollectionItem(
            card_id=self.entry.card_id,
            user_id=self.owner.id,
            quantity=1,
            condition="LP",
            lang="ja",
        )
        self.db.add(second)
        self.db.commit()
        self._upload()

        self.assertEqual(self.client.delete(f"/api/collection/{self.entry.id}").status_code, 200)
        self.assertEqual(self.client.get(f"/api/collection/{second.id}/photo").status_code, 200)
        self.assertEqual(self.client.delete(f"/api/collection/{second.id}").status_code, 200)
        self.assertIsNotNone(
            self.db.query(CollectionCardPhoto).filter(
                CollectionCardPhoto.user_id == self.owner.id,
                CollectionCardPhoto.card_id == second.card_id,
            ).first()
        )


if __name__ == "__main__":
    unittest.main()
