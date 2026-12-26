"""A restore reports what happened, and never applies half a backup."""

import io
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("JWT_SECRET_KEY", "unit-test-backup-key")

from fastapi import HTTPException, UploadFile

from api import backup

ADMIN = SimpleNamespace(role="admin")


class BackupCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.enterContext(patch.object(backup, "BACKUP_DIR", self.directory))
        self.enterContext(patch.object(backup, "DATABASE_URL", "postgresql://u:p@h/d"))

    async def restore(self, content=b"SELECT 1;", *, returncode=0, name="b.sql"):
        self.command = None

        def run(command, **_options):
            self.command = command
            with open(command[command.index("-f") + 1], "rb") as f:
                self.seen = f.read()
            return SimpleNamespace(returncode=returncode, stderr="ERROR: no", stdout="")

        with patch.object(backup.subprocess, "run", side_effect=run):
            return await backup.restore_backup(
                file=UploadFile(io.BytesIO(content), filename=name), current_user=ADMIN,
            )


class RestoreTests(BackupCase):
    async def test_it_stops_at_the_first_error_inside_one_transaction(self):
        await self.restore()
        self.assertIn("--single-transaction", self.command)
        self.assertEqual(self.command[self.command.index("-v") + 1], "ON_ERROR_STOP=1")
        self.assertEqual(self.seen, b"SELECT 1;")

    async def test_older_backups_are_wrapped_so_the_sequence_can_be_replaced(self):
        await self.restore()
        steps = [part for part in self.command if part in ("-c", "-f")]
        self.assertEqual(steps, ["-c", "-f", "-c"])

    async def test_failure_is_reported_and_the_upload_is_removed(self):
        with self.assertRaises(HTTPException) as raised:
            await self.restore(returncode=3)
        self.assertEqual(raised.exception.status_code, 500)
        self.assertEqual(os.listdir(self.directory), [])

    async def test_empty_and_misnamed_files_never_reach_the_database(self):
        for content, name in ((b"  \n", "b.sql"), (b"SELECT 1;", "b.txt")):
            with self.subTest(name=name), self.assertRaises(HTTPException) as raised:
                await self.restore(content, name=name)
            self.assertEqual(raised.exception.status_code, 400)
            self.assertIsNone(self.command)


class DownloadTests(BackupCase):
    async def test_a_full_backup_keeps_the_image_cache_table_without_its_rows(self):
        with patch.object(
            backup.subprocess, "run", return_value=SimpleNamespace(returncode=0, stderr="")
        ) as run:
            backup.download_backup(include="full", current_user=ADMIN)
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("--exclude-table-data") + 1], "image_cache")
        self.assertNotIn("--exclude-table", command)


if __name__ == "__main__":
    unittest.main()
