"""Reject incompatible catalog keys before partly upgrading the database."""

import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from recorder.catalog import Catalog, CatalogSchemaMismatch


class CatalogSchemaTest(unittest.TestCase):
    def test_legacy_revision_keys_fail_before_creating_recordings(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "catalog.sqlite")
            with closing(sqlite3.connect(path)) as connection:
                connection.execute("CREATE TABLE cameras (revision_pk TEXT NOT NULL, "
                                   "camera_id TEXT NOT NULL, PRIMARY KEY (revision_pk, camera_id))")
                connection.execute("INSERT INTO cameras VALUES ('old-recording', 'cam0')")
                connection.commit()
            with self.assertRaisesRegex(CatalogSchemaMismatch, "old revisions schema"):
                Catalog(record_dir=root, adopt=False)
            with closing(sqlite3.connect(path)) as connection:
                self.assertEqual(connection.execute("SELECT * FROM cameras").fetchall(),
                                 [("old-recording", "cam0")])
                names = [row[0] for row in connection.execute("SELECT name FROM sqlite_master")]
                self.assertNotIn("recordings", names)

    def test_missing_nullable_columns_still_upgrade(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "catalog.sqlite")
            with closing(sqlite3.connect(path)) as connection:
                connection.execute("CREATE TABLE cameras (recording_pk TEXT NOT NULL, "
                                   "camera_id TEXT NOT NULL, PRIMARY KEY (recording_pk, camera_id))")
            catalog = Catalog(record_dir=root, adopt=False)
            catalog.dispose()
            with closing(sqlite3.connect(path)) as connection:
                names = [row[1] for row in connection.execute("PRAGMA table_info(cameras)")]
                self.assertIn("width", names)
                self.assertIn("settings", names)


if __name__ == "__main__":
    unittest.main()
