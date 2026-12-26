"""Credentials are offered to a named origin, never to a wildcard."""

import os
import unittest

os.environ.setdefault("JWT_SECRET_KEY", "unit-test-cors-key")

from main import cors_origin_options


class CorsOriginTests(unittest.TestCase):
    def test_wildcard_modes_never_offer_credentials(self):
        for value in (None, "", "  ", ",", "*", "https://a.example, *"):
            with self.subTest(value=value):
                environ = {} if value is None else {"CORS_ORIGINS": value}
                self.assertEqual(
                    cors_origin_options(environ),
                    {"allow_origins": ["*"], "allow_credentials": False},
                )

    def test_a_named_list_keeps_credentials_and_is_trimmed(self):
        self.assertEqual(
            cors_origin_options({"CORS_ORIGINS": "https://a.example , https://b.example"}),
            {"allow_origins": ["https://a.example", "https://b.example"], "allow_credentials": True},
        )


if __name__ == "__main__":
    unittest.main()
