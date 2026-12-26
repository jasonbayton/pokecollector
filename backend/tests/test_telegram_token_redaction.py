"""Telegram bot tokens stay out of the logs.

The Bot API puts the token in the request URL, so the request log from httpx and
any exception text are enough to persist it.
"""

import io
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# Resolve the signing key before services.auth is imported, so importing the
# application graph does not try to write the container's auth directory.
os.environ.setdefault("JWT_SECRET_KEY", "unit-test-telegram-redaction-key")

class LogRedactionTests(unittest.TestCase):
    def test_telegram_token_is_removed_from_a_bot_api_url(self):
        from services.log_redaction import redact_telegram_tokens

        message = (
            "HTTP Request: POST https://api.telegram.org/bot123456:AAH-secret_/"
            "sendMessage \"HTTP/1.1 400 Bad Request\""
        )
        redacted = redact_telegram_tokens(message)
        self.assertNotIn("AAH-secret_", redacted)
        self.assertIn("api.telegram.org/bot<redacted>/sendMessage", redacted)

    def test_filter_redacts_record_message_and_arguments(self):
        from services.log_redaction import (
            TelegramTokenRedactionFilter,
            redact_telegram_tokens,
        )

        record = logging.LogRecord(
            "httpx",
            logging.INFO,
            __file__,
            1,
            "POST %s failed: %s",
            (
                "https://api.telegram.org/bot1:super-secret/sendMessage",
                "https://api.telegram.org/bot2:other-secret/getMe",
            ),
            None,
        )
        TelegramTokenRedactionFilter().filter(record)
        rendered = record.getMessage()
        self.assertNotIn("super-secret", rendered)
        self.assertNotIn("other-secret", rendered)
        self.assertEqual(rendered.count("<redacted>"), 2)
        self.assertEqual(redact_telegram_tokens("no url here"), "no url here")

    def test_filter_redacts_an_httpx_url_object_argument(self):
        # httpx logs `request.url` (an httpx.URL), not a string; a filter that
        # only handled string arguments left the producer that actually leaks it.
        import httpx

        from services.log_redaction import TelegramTokenRedactionFilter

        record = logging.LogRecord(
            "httpx",
            logging.INFO,
            __file__,
            1,
            'HTTP Request: %s %s "HTTP/%s %d %s"',
            (
                "POST",
                httpx.URL("https://api.telegram.org/bot9:producer-secret/sendMessage"),
                "1.1",
                400,
                "Bad Request",
            ),
            None,
        )
        TelegramTokenRedactionFilter().filter(record)
        rendered = record.getMessage()
        self.assertNotIn("producer-secret", rendered)
        self.assertIn("api.telegram.org/bot<redacted>/sendMessage", rendered)

    def test_httpx_producer_is_redacted_at_the_handler(self):
        # End-to-end at the real producer: httpx logs the request URL through the
        # `httpx` logger. This fails if the filter is only attached to handlers
        # that happened to exist when it was installed.
        import httpx

        from services.log_redaction import install_telegram_log_redaction

        install_telegram_log_redaction()
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger = logging.getLogger("httpx")
        previous_level = logger.level
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        try:
            transport = httpx.MockTransport(
                lambda request: httpx.Response(200, json={"ok": True})
            )
            with httpx.Client(transport=transport) as client:
                client.post(
                    "https://api.telegram.org/bot5:producer-secret/sendMessage",
                    json={},
                )
        finally:
            logger.removeHandler(handler)
            logger.setLevel(previous_level)

        output = stream.getvalue()
        self.assertIn("HTTP Request", output)
        self.assertNotIn("producer-secret", output)
        self.assertIn("api.telegram.org/bot<redacted>/sendMessage", output)

    def test_debug_file_handler_redacts_a_bot_token(self):
        from services import debug_logging

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "debug.log"
            with patch.object(debug_logging, "DEBUG_LOG_PATH", path):
                debug_logging.configure_debug_logging(True)
                try:
                    logging.getLogger("services.telegram").error(
                        "POST https://api.telegram.org/bot7:file-secret/sendMessage"
                    )
                finally:
                    debug_logging.configure_debug_logging(False)
            content = path.read_text(encoding="utf-8")

        self.assertNotIn("file-secret", content)
        self.assertIn("api.telegram.org/bot<redacted>/sendMessage", content)

    def test_send_message_logs_only_the_exception_class(self):
        from services import telegram

        class _FailingClient:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def post(self, url, json=None):
                raise RuntimeError(f"request to {url} failed with a token")

        with patch.object(
            telegram,
            "_get_telegram_credentials",
            return_value=("123456:bot-secret", "-100123456789"),
        ), patch.object(telegram.httpx, "Client", _FailingClient):
            with self.assertLogs("services.telegram", level="ERROR") as captured:
                self.assertFalse(telegram.send_message("hello"))

        output = "\n".join(captured.output)
        self.assertNotIn("bot-secret", output)
        self.assertNotIn("api.telegram.org", output)
        self.assertIn("RuntimeError", output)


if __name__ == "__main__":
    unittest.main()
