"""Who may change the sync cadence, and which cadences are accepted."""

import os
import unittest
from unittest.mock import patch

os.environ.setdefault("JWT_SECRET_KEY", "isolated-sync-authorization-test")

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.auth import get_current_user
from api.sync import router
from database import Base, get_db
from models import Setting, User


class SyncRescheduleAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine)()
        self.admin = User(username="admin", hashed_password="x", role="admin")
        self.trainer = User(username="trainer", hashed_password="x", role="trainer")
        self.db.add_all([self.admin, self.trainer])
        self.db.commit()
        self.app = FastAPI()
        self.app.include_router(router, prefix="/api/sync")
        self.app.dependency_overrides[get_db] = lambda: self.db
        self.app.dependency_overrides[get_current_user] = lambda: self.trainer
        self.client = TestClient(self.app)
        self.price_schedule = self.enterContext(
            patch("services.scheduler.reschedule_price_sync")
        )
        self.full_schedule = self.enterContext(
            patch("services.scheduler.reschedule_full_sync")
        )
        self.addCleanup(self.engine.dispose)
        self.addCleanup(self.db.close)
        self.addCleanup(self.client.close)

    def test_trainer_cannot_reschedule_prices_or_write_settings(self):
        response = self.client.post(
            "/api/sync/reschedule-prices", json={"interval_minutes": 60}
        )
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(self.db.query(Setting).first())
        self.price_schedule.assert_not_called()

    def test_trainer_cannot_reschedule_full_or_write_settings(self):
        response = self.client.post(
            "/api/sync/reschedule-full", json={"interval_days": 7}
        )
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(self.db.query(Setting).first())
        self.full_schedule.assert_not_called()

    def test_admin_can_keep_the_existing_thirty_minute_price_interval(self):
        self.app.dependency_overrides[get_current_user] = lambda: self.admin
        response = self.client.post(
            "/api/sync/reschedule-prices", json={"interval_minutes": 30}
        )
        self.assertEqual(response.status_code, 200)
        setting = self.db.query(Setting).filter_by(
            key="price_sync_interval_minutes"
        ).one()
        self.assertEqual(setting.value, "30")
        self.price_schedule.assert_called_once_with(30)

    def test_admin_keeps_the_existing_full_sync_default(self):
        self.app.dependency_overrides[get_current_user] = lambda: self.admin
        response = self.client.post("/api/sync/reschedule-full", json={})
        self.assertEqual(response.status_code, 200)
        setting = self.db.query(Setting).filter_by(key="full_sync_interval_days").one()
        self.assertEqual(setting.value, "5")
        self.full_schedule.assert_called_once_with(5)

    def test_out_of_policy_intervals_are_refused_and_not_stored(self):
        self.app.dependency_overrides[get_current_user] = lambda: self.admin
        for path, body in (
            ("reschedule-prices", {"interval_minutes": 1}),
            ("reschedule-prices", {"interval_minutes": 0}),
            ("reschedule-prices", {"interval_minutes": "soon"}),
            ("reschedule-prices", {}),
            ("reschedule-full", {"interval_days": 0}),
            ("reschedule-full", {"interval_days": 10**12}),
        ):
            with self.subTest(path=path, body=body):
                response = self.client.post(f"/api/sync/{path}", json=body)
                self.assertEqual(response.status_code, 422)
        self.assertIsNone(self.db.query(Setting).first())
        self.price_schedule.assert_not_called()
        self.full_schedule.assert_not_called()


class SettingsIntervalPolicyTests(unittest.TestCase):
    def test_the_generic_settings_route_applies_the_same_policy(self):
        from fastapi import HTTPException

        from api.settings import _coerce_setting_value

        self.assertEqual(_coerce_setting_value("price_sync_interval_minutes", "60"), "60")
        self.assertEqual(_coerce_setting_value("full_sync_interval_days", 1), "1")
        for key in ("price_sync_interval_minutes", "full_sync_interval_days"):
            with self.subTest(key=key), self.assertRaises(HTTPException) as raised:
                _coerce_setting_value(key, "0")
            self.assertEqual(raised.exception.status_code, 422)


class StoredIntervalTests(unittest.TestCase):
    """The old endpoints stored anything, so startup has to cope with it."""

    def read(self, key, value):
        from services import scheduler

        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        session = sessionmaker(bind=engine)
        with session() as db:
            db.add(Setting(key=key, value=value))
            db.commit()
        reader = {
            "price_sync_interval_minutes": scheduler._get_price_sync_interval_minutes,
            "full_sync_interval_days": scheduler._get_full_sync_interval_days,
        }[key]
        with patch("database.SessionLocal", session):
            return reader()

    def test_custom_cadence_survives_and_unusable_values_fall_back(self):
        self.assertEqual(self.read("price_sync_interval_minutes", "90"), 90)
        self.assertEqual(self.read("price_sync_interval_minutes", "0"), 30)
        self.assertEqual(self.read("full_sync_interval_days", "10"), 10)
        self.assertEqual(self.read("full_sync_interval_days", "-1"), 5)


if __name__ == "__main__":
    unittest.main()
