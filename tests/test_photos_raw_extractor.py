import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import photos_raw_extractor as extractor


UUID = "C2C60342-AA2F-4F7A-82A7-C00464F4E435"
RAW_BYTES = b"test-raw-data"
PRIMARY_BYTES = b"test-jpeg-data"


class FakePhotosDB:
    db_version = extractor.SUPPORTED_DB_VERSION
    photos_version = extractor.SUPPORTED_PHOTOS_VERSION
    _model_ver = extractor.SUPPORTED_MODEL_VERSION

    def __init__(self, photos):
        self._photos = photos

    def photos(self):
        return self._photos


class SurgeryTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.library = self.root / "Test.photoslibrary"
        self.archive = self.root / "archive"
        self.database = extractor.database_path(self.library)
        self.primary = self.library / "originals/C/primary.jpeg"
        self.raw = self.library / "originals/C/paired.arw"
        self.archived_raw = self.archive / "2021/paired.arw"
        self.state_path = self.archive / extractor.SURGERY_STATE

        self.database.parent.mkdir(parents=True)
        self.primary.parent.mkdir(parents=True)
        self.archived_raw.parent.mkdir(parents=True)
        self.primary.write_bytes(PRIMARY_BYTES)
        self.raw.write_bytes(RAW_BYTES)
        self.archived_raw.write_bytes(RAW_BYTES)

        connection = sqlite3.connect(self.database)
        connection.executescript(
            """
            CREATE TABLE ZASSET (
                Z_PK INTEGER PRIMARY KEY,
                Z_OPT INTEGER NOT NULL,
                ZUUID TEXT NOT NULL,
                ZCLOUDASSETGUID TEXT,
                ZPACKEDBADGEATTRIBUTES INTEGER
            );
            CREATE TABLE ZINTERNALRESOURCE (
                Z_PK INTEGER PRIMARY KEY,
                Z_OPT INTEGER NOT NULL,
                ZASSET INTEGER NOT NULL,
                ZDATASTORESUBTYPE INTEGER NOT NULL,
                ZRESOURCETYPE INTEGER NOT NULL,
                ZDATALENGTH INTEGER NOT NULL,
                ZLOCALAVAILABILITY INTEGER,
                ZREMOTEAVAILABILITY INTEGER,
                ZFILESYSTEMBOOKMARK INTEGER,
                ZFILESYSTEMVOLUME INTEGER
            );
            CREATE TABLE ZFILESYSTEMBOOKMARK (ZRESOURCE INTEGER);
            CREATE TABLE ZASSETRESOURCEUPLOADJOB (ZASSETRESOURCE INTEGER);
            CREATE TABLE ZCLOUDRESOURCE (ZASSET INTEGER);
            """
        )
        connection.execute(
            "INSERT INTO ZASSET VALUES (1, 8, ?, NULL, 12)",
            (UUID,),
        )
        connection.execute(
            "INSERT INTO ZINTERNALRESOURCE VALUES "
            "(11, 1, 1, 17, 4, ?, 1, 0, NULL, NULL)",
            (len(RAW_BYTES),),
        )
        connection.commit()
        connection.close()

        manifest = {
            "schema_version": extractor.SCHEMA_VERSION,
            "source_library": str(self.library.resolve()),
            "assets": [
                {
                    "uuid": UUID,
                    "original_name": "paired.JPG",
                    "raw_size": len(RAW_BYTES),
                    "sha256": extractor.sha256(self.archived_raw),
                    "archive_path": "2021/paired.arw",
                }
            ],
        }
        (self.archive / extractor.MANIFEST_JSON).write_text(
            json.dumps(manifest), encoding="utf-8"
        )

    def tearDown(self):
        self.temporary.cleanup()

    def fake_load_photosdb(self, _library):
        connection = sqlite3.connect(self.database)
        has_raw = bool(
            connection.execute(
                "SELECT COUNT(*) FROM ZINTERNALRESOURCE "
                "WHERE ZASSET=1 AND ZDATASTORESUBTYPE=17"
            ).fetchone()[0]
        )
        connection.close()
        photo = SimpleNamespace(
            uuid=UUID,
            has_raw=has_raw,
            israw=False,
            isphoto=True,
            raw_original=False,
            hasadjustments=True,
            iscloudasset=False,
            incloud=None,
            shared=False,
            shared_library=False,
            isreference=False,
            intrash=False,
            ismissing=False,
            path=str(self.primary),
            path_raw=str(self.raw) if self.raw.exists() else None,
        )
        return FakePhotosDB([photo])

    def read_asset(self):
        connection = sqlite3.connect(self.database)
        row = connection.execute(
            "SELECT Z_OPT,ZPACKEDBADGEATTRIBUTES FROM ZASSET WHERE Z_PK=1"
        ).fetchone()
        raw_count = connection.execute(
            "SELECT COUNT(*) FROM ZINTERNALRESOURCE "
            "WHERE ZASSET=1 AND ZDATASTORESUBTYPE=17"
        ).fetchone()[0]
        connection.close()
        return row, raw_count

    def test_plan_accepts_an_edited_raw_pair(self):
        with mock.patch.object(
            extractor, "load_photosdb", side_effect=self.fake_load_photosdb
        ):
            plan = extractor.build_surgery_plan(self.library, self.archive)

        self.assertEqual([UUID], [item["uuid"] for item in plan["eligible"]])
        self.assertEqual([], plan["blocked"])
        self.assertEqual(12, plan["eligible"][0]["asset_badges"])

    def test_apply_clears_raw_badge_and_rollback_restores_it(self):
        with (
            mock.patch.object(
                extractor, "load_photosdb", side_effect=self.fake_load_photosdb
            ),
            mock.patch.object(extractor, "require_library_closed"),
        ):
            count, total = extractor.apply_surgery(
                self.library,
                self.archive,
                self.state_path,
                extractor.APPLY_CONFIRMATION,
                show_plan=False,
            )
            self.assertEqual((1, len(RAW_BYTES)), (count, total))
            self.assertEqual(((9, 8), 0), self.read_asset())
            self.assertFalse(self.raw.exists())

            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.assertEqual(
                extractor.SURGERY_SCHEMA_VERSION,
                state["surgery_schema_version"],
            )
            self.assertEqual(12, state["assets"][0]["asset_badges"])

            count, total = extractor.rollback_surgery(
                self.state_path, extractor.ROLLBACK_CONFIRMATION
            )
            self.assertEqual((1, len(RAW_BYTES)), (count, total))

        self.assertEqual(((10, 12), 1), self.read_asset())
        self.assertEqual(RAW_BYTES, self.raw.read_bytes())
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual("rolled_back", state["status"])

    def test_verify_rejects_a_stale_raw_badge(self):
        with (
            mock.patch.object(
                extractor, "load_photosdb", side_effect=self.fake_load_photosdb
            ),
            mock.patch.object(extractor, "require_library_closed"),
        ):
            extractor.apply_surgery(
                self.library,
                self.archive,
                self.state_path,
                extractor.APPLY_CONFIRMATION,
                show_plan=False,
            )

        connection = sqlite3.connect(self.database)
        connection.execute(
            "UPDATE ZASSET SET ZPACKEDBADGEATTRIBUTES=12 WHERE Z_PK=1"
        )
        connection.commit()
        connection.close()

        with (
            mock.patch.object(
                extractor, "load_photosdb", side_effect=self.fake_load_photosdb
            ),
            self.assertRaisesRegex(SystemExit, "Surgery verification failed"),
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
        ):
            extractor.verify_surgery(self.state_path)

    def test_rollback_accepts_state_from_the_previous_schema(self):
        with (
            mock.patch.object(
                extractor, "load_photosdb", side_effect=self.fake_load_photosdb
            ),
            mock.patch.object(extractor, "require_library_closed"),
        ):
            extractor.apply_surgery(
                self.library,
                self.archive,
                self.state_path,
                extractor.APPLY_CONFIRMATION,
                show_plan=False,
            )
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            state["surgery_schema_version"] = 1
            state["assets"][0].pop("asset_badges")
            state["assets"][0].pop("asset_opt")
            self.state_path.write_text(json.dumps(state), encoding="utf-8")

            extractor.rollback_surgery(
                self.state_path, extractor.ROLLBACK_CONFIRMATION
            )

        self.assertEqual(((10, 12), 1), self.read_asset())
        self.assertEqual(RAW_BYTES, self.raw.read_bytes())


if __name__ == "__main__":
    unittest.main()
