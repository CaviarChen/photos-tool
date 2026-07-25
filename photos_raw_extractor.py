#!/usr/bin/env python3
"""Archive RAW components from RAW+JPEG assets in an Apple Photos library.

The normal scan/export/verify commands are read-only with respect to the Photos
library. Experimental ``surgery-*`` commands can remove a local RAW resource
from a version-locked library while preserving the Photos asset itself.
"""

from __future__ import annotations

import argparse
import base64
import csv
import gc
import hashlib
import importlib.metadata
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, NotRequired, TypedDict, cast


MANIFEST_JSON = "raw-archive-manifest.json"
MANIFEST_CSV = "raw-archive-manifest.csv"
SCHEMA_VERSION = 1
SURGERY_SCHEMA_VERSION = 2
SUPPORTED_SURGERY_SCHEMA_VERSIONS = {1, SURGERY_SCHEMA_VERSION}
SURGERY_STATE = "raw-surgery-state.json"
SURGERY_PLAN = "raw-surgery-plan.json"
APPLY_CONFIRMATION = "UNSUPPORTED-DATABASE-SURGERY"
ROLLBACK_CONFIRMATION = "ROLLBACK-DATABASE-SURGERY"

# ZPACKEDBADGEATTRIBUTES is a bit field. Photos uses bit 2 (value 4) to
# classify an asset as RAW-capable and to render the JPEG+RAW badge. Removing
# only the subtype-17 resource leaves that classification stale.
RAW_BADGE_MASK = 1 << 2

# The database edit has only been inspected and exercised on this exact schema.
SUPPORTED_DB_VERSION = "5001"
SUPPORTED_PHOTOS_VERSION = 11
SUPPORTED_MODEL_VERSION = "19607"
SUPPORTED_OSXPHOTOS_VERSION = "0.76.1"
SUPPORTED_PYTHON_VERSION = "3.13"


@dataclass(frozen=True)
class Candidate:
    uuid: str
    original_name: str
    captured: str
    year: str
    raw_source: str
    raw_name: str
    raw_size: int


class ArchiveAsset(TypedDict):
    uuid: str
    original_name: str
    captured: str
    raw_size: int
    sha256: str
    archive_path: str


class SurgeryAssetBase(TypedDict):
    uuid: str
    original_name: str
    archive_path: str
    raw_size: int
    sha256: str


class EligibleSurgeryAsset(SurgeryAssetBase):
    asset_pk: int
    asset_opt: int
    asset_badges: int
    resource_pk: int
    raw_library_path: str
    primary_library_path: str
    resource_row: dict[str, Any]


class BlockedSurgeryAsset(SurgeryAssetBase):
    reasons: list[str]


class SurgeryPlan(TypedDict):
    surgery_schema_version: int
    created_at: str
    library: str
    archive: str
    versions: dict[str, Any]
    eligible: list[EligibleSurgeryAsset]
    blocked: list[BlockedSurgeryAsset]


class SurgeryState(TypedDict):
    surgery_schema_version: int
    operation_id: str
    created_at: str
    status: str
    library: str
    archive: str
    versions: dict[str, Any]
    database_backup: str
    assets: list[EligibleSurgeryAsset]
    blocked: list[BlockedSurgeryAsset]
    applied_at: NotRequired[str]
    rolled_back_at: NotRequired[str]


def atomic_write_json(path: Path, value: dict[str, Any] | SurgeryPlan | SurgeryState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.part")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def database_path(library: Path) -> Path:
    return library.expanduser().resolve() / "database" / "Photos.sqlite"


def database_integrity(connection: sqlite3.Connection) -> str:
    return connection.execute("PRAGMA integrity_check").fetchone()[0]


def require_database_integrity(
    connection: sqlite3.Connection, description: str
) -> None:
    result = database_integrity(connection)
    if result != "ok":
        raise RuntimeError(f"{description} integrity check failed: {result}")


@contextmanager
def sqlite_readonly(path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        yield connection
    finally:
        connection.close()


@contextmanager
def sqlite_transaction(path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        yield connection
        require_database_integrity(connection, path.name)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def load_photosdb(library: Path):
    try:
        import osxphotos
    except ImportError as error:
        raise SystemExit(
            "osxphotos is not installed. Run this script with .venv/bin/python."
        ) from error

    library = library.expanduser().resolve()
    if not library.is_dir() or library.suffix != ".photoslibrary":
        raise SystemExit(f"Not a Photos library bundle: {library}")
    return osxphotos.PhotosDB(dbfile=str(library))


def library_versions(photosdb) -> dict[str, Any]:
    return {
        "db_version": str(photosdb.db_version),
        "photos_version": int(photosdb.photos_version),
        "model_version": str(photosdb._model_ver),
        "osxphotos_version": importlib.metadata.version("osxphotos"),
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}",
    }


def require_supported_versions(versions: dict[str, Any]) -> None:
    expected = {
        "db_version": SUPPORTED_DB_VERSION,
        "photos_version": SUPPORTED_PHOTOS_VERSION,
        "model_version": SUPPORTED_MODEL_VERSION,
        "osxphotos_version": SUPPORTED_OSXPHOTOS_VERSION,
        "python_version": SUPPORTED_PYTHON_VERSION,
    }
    if versions != expected:
        raise SystemExit(
            f"Unsupported Photos schema: {versions}; this build only permits {expected}"
        )


def library_holders(library: Path) -> list[str]:
    """Return lsof output lines for external processes using the database."""
    db_path = database_path(library)
    try:
        result = subprocess.run(
            ["lsof", str(db_path)], capture_output=True, text=True, check=False
        )
    except FileNotFoundError as error:
        raise SystemExit("lsof is required for the surgery safety check") from error
    lines = result.stdout.splitlines()
    external = [
        line
        for line in lines[1:]
        if len(line.split()) < 2 or line.split()[1] != str(os.getpid())
    ]
    return [lines[0], *external] if external and lines else []


def require_library_closed(library: Path) -> None:
    """Refuse writes if any external process has the target database open."""
    holders = library_holders(library)
    if holders:
        processes = "\n".join(holders[:12])
        raise SystemExit(
            "The target Photos library is open. Quit Photos and wait for its "
            f"background services to release the database:\n{processes}"
        )


def encode_sql_value(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"base64": base64.b64encode(value).decode("ascii")}
    return value


def decode_sql_value(value: Any) -> Any:
    if isinstance(value, dict) and set(value) == {"base64"}:
        return base64.b64decode(value["base64"])
    return value


def sha256(path: Path, chunk_size: int = 8 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def load_candidates(library: Path) -> tuple[list[Candidate], list[str]]:
    library = library.expanduser().resolve()
    photos = load_photosdb(library).photos()
    candidates: list[Candidate] = []
    unavailable: list[str] = []

    for photo in photos:
        # has_raw means a JPEG/HEIC-style primary image plus an associated RAW.
        # A standalone RAW has israw=True and has_raw=False, so it is skipped.
        if not photo.has_raw or photo.israw or not photo.isphoto:
            continue

        raw_path_text = photo.path_raw
        if not raw_path_text:
            unavailable.append(f"{photo.uuid}: RAW component is not available locally")
            continue
        raw_path = Path(raw_path_text)
        if not raw_path.is_file():
            unavailable.append(f"{photo.uuid}: RAW file is missing: {raw_path}")
            continue

        captured = photo.date
        year = str(captured.year) if captured else "unknown-year"
        captured_text = captured.isoformat() if captured else ""
        original_name = photo.original_filename or photo.filename or photo.uuid
        raw_name = f"{Path(original_name).stem}{raw_path.suffix.lower()}"
        candidates.append(
            Candidate(
                uuid=photo.uuid,
                original_name=original_name,
                captured=captured_text,
                year=year,
                raw_source=str(raw_path),
                raw_name=raw_name,
                raw_size=raw_path.stat().st_size,
            )
        )

    candidates.sort(key=lambda item: (item.captured, item.uuid))
    return candidates, unavailable


def destination_paths(candidates: Iterable[Candidate]) -> dict[str, Path]:
    """Return deterministic, collision-safe relative paths keyed by UUID."""
    grouped: dict[tuple[str, str], list[Candidate]] = {}
    for candidate in candidates:
        grouped.setdefault((candidate.year, candidate.raw_name.casefold()), []).append(
            candidate
        )

    paths: dict[str, Path] = {}
    for (year, _), group in grouped.items():
        for candidate in group:
            name = candidate.raw_name
            if len(group) > 1:
                raw = Path(name)
                name = f"{raw.stem}__{candidate.uuid[:8]}{raw.suffix}"
            paths[candidate.uuid] = Path(year) / name
    return paths


def format_bytes(value: int) -> str:
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    amount = float(value)
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            return f"{amount:.1f} {unit}" if unit != "B" else f"{value} B"
        amount /= 1024
    raise AssertionError("unreachable")


def print_scan(candidates: list[Candidate], unavailable: list[str]) -> None:
    total = sum(item.raw_size for item in candidates)
    print(f"Eligible RAW+image assets: {len(candidates)}")
    print(f"RAW bytes to archive:       {format_bytes(total)}")
    for candidate in candidates:
        print(
            f"  {candidate.year}  {candidate.original_name} -> "
            f"{candidate.raw_name}  ({format_bytes(candidate.raw_size)})"
        )
    for message in unavailable:
        print(f"UNAVAILABLE: {message}", file=sys.stderr)


def copy_verified(source: Path, destination: Path, overwrite: bool) -> str:
    source_hash = sha256(source)
    if destination.exists():
        if destination.is_file() and destination.stat().st_size == source.stat().st_size:
            if sha256(destination) == source_hash:
                return source_hash
        if not overwrite:
            raise RuntimeError(
                f"Destination exists with different content: {destination} "
                "(use --overwrite to replace it)"
            )

    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".part", dir=destination.parent
    )
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        shutil.copy2(source, temporary)
        if temporary.stat().st_size != source.stat().st_size:
            raise RuntimeError(f"Size verification failed while copying {source}")
        if sha256(temporary) != source_hash:
            raise RuntimeError(f"SHA-256 verification failed while copying {source}")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return source_hash


def write_manifests(export_dir: Path, manifest: dict[str, Any]) -> None:
    json_path = export_dir / MANIFEST_JSON
    atomic_write_json(json_path, manifest)

    csv_path = export_dir / MANIFEST_CSV
    csv_temp = csv_path.with_suffix(".csv.part")
    fields = [
        "uuid",
        "original_name",
        "captured",
        "raw_size",
        "sha256",
        "archive_path",
    ]
    with csv_temp.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(
            {field: item[field] for field in fields} for item in manifest["assets"]
        )
    os.replace(csv_temp, csv_path)


def export_raws(
    library: Path, export_dir: Path, overwrite: bool
) -> tuple[int, int]:
    candidates, unavailable = load_candidates(library)
    if unavailable:
        print_scan(candidates, unavailable)
        raise SystemExit(
            "Refusing a partial archive because one or more paired RAW files are "
            "unavailable. Download originals in Photos, then retry."
        )

    export_dir = export_dir.expanduser().resolve()
    export_dir.mkdir(parents=True, exist_ok=True)
    paths = destination_paths(candidates)
    assets: list[dict[str, Any]] = []

    for index, candidate in enumerate(candidates, start=1):
        relative_path = paths[candidate.uuid]
        destination = export_dir / relative_path
        print(f"[{index}/{len(candidates)}] {relative_path}")
        digest = copy_verified(Path(candidate.raw_source), destination, overwrite)
        item = asdict(candidate)
        item.update(sha256=digest, archive_path=relative_path.as_posix())
        # The internal bundle path is useful while exporting but should not be
        # necessary to restore or audit the archive.
        item.pop("raw_source")
        item.pop("raw_name")
        item.pop("year")
        assets.append(item)

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_library": str(library.expanduser().resolve()),
        "asset_count": len(assets),
        "total_raw_bytes": sum(item["raw_size"] for item in assets),
        "assets": assets,
    }
    write_manifests(export_dir, manifest)
    return len(assets), manifest["total_raw_bytes"]


def verify_archive(export_dir: Path) -> tuple[int, int]:
    export_dir = export_dir.expanduser().resolve()
    manifest_path = export_dir / MANIFEST_JSON
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise SystemExit(f"Manifest not found: {manifest_path}") from error
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise SystemExit("Unsupported manifest schema version")

    failures: list[str] = []
    total = 0
    for item in manifest["assets"]:
        path = export_dir / item["archive_path"]
        if not path.is_file():
            failures.append(f"missing: {path}")
            continue
        size = path.stat().st_size
        total += size
        if size != item["raw_size"]:
            failures.append(f"wrong size: {path}")
        elif sha256(path) != item["sha256"]:
            failures.append(f"wrong SHA-256: {path}")
        else:
            print(f"OK  {item['archive_path']}")

    if failures:
        for failure in failures:
            print(f"FAIL  {failure}", file=sys.stderr)
        raise SystemExit(f"Archive verification failed ({len(failures)} error(s))")
    return len(manifest["assets"]), total


def read_archive_manifest(archive: Path) -> dict[str, Any]:
    manifest_path = archive / MANIFEST_JSON
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise SystemExit(f"Archive manifest not found: {manifest_path}") from error
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise SystemExit("Unsupported archive manifest schema")
    return manifest


def require_surgery_schema(connection: sqlite3.Connection) -> None:
    requirements = {
        "ZINTERNALRESOURCE": {
            "Z_PK",
            "Z_OPT",
            "ZASSET",
            "ZDATASTORESUBTYPE",
            "ZRESOURCETYPE",
            "ZDATALENGTH",
            "ZLOCALAVAILABILITY",
            "ZREMOTEAVAILABILITY",
            "ZFILESYSTEMBOOKMARK",
            "ZFILESYSTEMVOLUME",
        },
        "ZASSET": {
            "Z_PK",
            "Z_OPT",
            "ZUUID",
            "ZCLOUDASSETGUID",
            "ZPACKEDBADGEATTRIBUTES",
        },
    }
    for table, required_columns in requirements.items():
        columns = {
            row[1] for row in connection.execute(f"PRAGMA table_info({table})")
        }
        if not required_columns.issubset(columns):
            raise SystemExit(f"{table} schema does not match the tested layout")


def photo_surgery_reasons(photo: Any) -> list[str]:
    checks = [
        (photo.has_raw, "asset no longer reports a RAW pair"),
        (not photo.israw, "asset is standalone RAW"),
        (photo.isphoto, "asset is not a photo"),
        (not photo.raw_original, "RAW is selected as the original"),
        (not photo.iscloudasset, "asset belongs to iCloud Photos"),
        (photo.incloud in (None, False), "asset has cloud sync state"),
        (not photo.shared, "asset is shared"),
        (not photo.shared_library, "asset is in Shared Library"),
        (not photo.isreference, "asset is externally referenced"),
        (not photo.intrash, "asset is in Recently Deleted"),
        (not photo.ismissing, "primary image is missing"),
        (bool(photo.path), "primary image path is unavailable"),
        (bool(photo.path_raw), "RAW path is unavailable"),
    ]
    return [message for passed, message in checks if not passed]


def primary_library_path(library: Path, path_text: str | None) -> tuple[str, list[str]]:
    if not path_text:
        return "", []
    primary = Path(path_text).resolve()
    if not primary.is_file():
        return "", ["primary image file is absent"]
    if not primary.is_relative_to(library / "originals"):
        return "", ["primary image is not managed inside the library"]
    return primary.relative_to(library).as_posix(), []


def raw_library_path(
    library: Path, path_text: str | None, archived: ArchiveAsset
) -> tuple[str, list[str]]:
    if not path_text:
        return "", []
    raw = Path(path_text).resolve()
    if raw.is_symlink():
        return "", ["RAW path is a symbolic link"]
    if not raw.is_file():
        return "", ["RAW file is absent"]
    if not raw.is_relative_to(library / "originals"):
        return "", ["RAW is not managed inside the library"]
    if raw.stat().st_size != archived["raw_size"]:
        return "", ["RAW size differs from archive manifest"]
    if sha256(raw) != archived["sha256"]:
        return "", ["RAW SHA-256 differs from archive"]
    return raw.relative_to(library).as_posix(), []


def database_surgery_rows(
    connection: sqlite3.Connection, archived: ArchiveAsset
) -> tuple[sqlite3.Row | None, sqlite3.Row | None, list[str]]:
    reasons: list[str] = []
    asset = connection.execute(
        "SELECT Z_PK,Z_OPT,ZCLOUDASSETGUID,ZPACKEDBADGEATTRIBUTES "
        "FROM ZASSET WHERE ZUUID=?",
        (archived["uuid"],),
    ).fetchone()
    if asset is None:
        return None, None, ["ZASSET row is missing"]

    asset_pk = asset["Z_PK"]
    if asset["ZCLOUDASSETGUID"] is not None:
        reasons.append("ZASSET has a cloud GUID")
    resources = connection.execute(
        "SELECT * FROM ZINTERNALRESOURCE "
        "WHERE ZASSET=? AND ZDATASTORESUBTYPE=17",
        (asset_pk,),
    ).fetchall()
    resource = resources[0] if len(resources) == 1 else None
    if resource is None:
        reasons.append(f"expected one RAW resource row, found {len(resources)}")
    else:
        checks = [
            (resource["ZRESOURCETYPE"] == 4, "RAW resource type is not the tested value 4"),
            (resource["ZLOCALAVAILABILITY"] == 1, "RAW is not marked locally available"),
            (
                resource["ZREMOTEAVAILABILITY"] in (None, 0),
                "RAW is marked remotely available",
            ),
            (
                resource["ZDATALENGTH"] == archived["raw_size"],
                "database RAW length differs from archive",
            ),
            (
                resource["ZFILESYSTEMBOOKMARK"] is None,
                "RAW has a filesystem bookmark relationship",
            ),
            (
                resource["ZFILESYSTEMVOLUME"] is None,
                "RAW has a filesystem volume relationship",
            ),
        ]
        reasons.extend(message for passed, message in checks if not passed)
        dependencies = [
            (
                "SELECT COUNT(*) FROM ZFILESYSTEMBOOKMARK WHERE ZRESOURCE=?",
                "RAW has dependent filesystem bookmark rows",
            ),
            (
                "SELECT COUNT(*) FROM ZASSETRESOURCEUPLOADJOB "
                "WHERE ZASSETRESOURCE=?",
                "RAW has pending resource upload jobs",
            ),
        ]
        for query, message in dependencies:
            if connection.execute(query, (resource["Z_PK"],)).fetchone()[0]:
                reasons.append(message)

    if connection.execute(
        "SELECT COUNT(*) FROM ZCLOUDRESOURCE WHERE ZASSET=?", (asset_pk,)
    ).fetchone()[0]:
        reasons.append("asset has cloud resource rows")
    return asset, resource, reasons


def surgery_asset_summary(archived: ArchiveAsset) -> SurgeryAssetBase:
    return {
        "uuid": archived["uuid"],
        "original_name": archived["original_name"],
        "archive_path": archived["archive_path"],
        "raw_size": archived["raw_size"],
        "sha256": archived["sha256"],
    }


def inspect_surgery_asset(
    connection: sqlite3.Connection,
    library: Path,
    photos: dict[str, Any],
    archived: ArchiveAsset,
) -> EligibleSurgeryAsset | BlockedSurgeryAsset:
    summary = surgery_asset_summary(archived)
    photo = photos.get(archived["uuid"])
    if photo is None:
        return {**summary, "reasons": ["asset UUID is no longer present"]}

    reasons = photo_surgery_reasons(photo)
    primary_relative, primary_reasons = primary_library_path(library, photo.path)
    raw_relative, raw_reasons = raw_library_path(
        library, photo.path_raw, archived
    )
    asset, resource, database_reasons = database_surgery_rows(connection, archived)
    reasons.extend(primary_reasons + raw_reasons + database_reasons)
    if reasons:
        return {**summary, "reasons": sorted(set(reasons))}

    assert asset is not None and resource is not None
    return {
        **summary,
        "asset_pk": asset["Z_PK"],
        "asset_opt": asset["Z_OPT"],
        "asset_badges": asset["ZPACKEDBADGEATTRIBUTES"] or 0,
        "resource_pk": resource["Z_PK"],
        "raw_library_path": raw_relative,
        "primary_library_path": primary_relative,
        "resource_row": {
            key: encode_sql_value(resource[key]) for key in resource.keys()
        },
    }


def build_surgery_plan(library: Path, archive: Path) -> SurgeryPlan:
    library = library.expanduser().resolve()
    archive = archive.expanduser().resolve()
    manifest = read_archive_manifest(archive)
    if Path(manifest["source_library"]).resolve() != library:
        raise SystemExit(
            "Archive was created from a different library: "
            f"{manifest['source_library']}"
        )
    verify_archive(archive)

    photosdb = load_photosdb(library)
    versions = library_versions(photosdb)
    require_supported_versions(versions)
    photos = {photo.uuid: photo for photo in photosdb.photos()}

    eligible: list[EligibleSurgeryAsset] = []
    blocked: list[BlockedSurgeryAsset] = []
    with sqlite_readonly(database_path(library)) as connection:
        connection.row_factory = sqlite3.Row
        require_surgery_schema(connection)
        for archived in cast(list[ArchiveAsset], manifest["assets"]):
            inspected = inspect_surgery_asset(connection, library, photos, archived)
            if "reasons" in inspected:
                blocked.append(inspected)
            else:
                eligible.append(inspected)

    plan: SurgeryPlan = {
        "surgery_schema_version": SURGERY_SCHEMA_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "library": str(library),
        "archive": str(archive),
        "versions": versions,
        "eligible": eligible,
        "blocked": blocked,
    }
    del photos, photosdb
    gc.collect()
    return plan


def print_surgery_plan(plan: SurgeryPlan) -> None:
    eligible_bytes = sum(item["raw_size"] for item in plan["eligible"])
    print(f"Eligible for surgery: {len(plan['eligible'])} ({format_bytes(eligible_bytes)})")
    for item in plan["eligible"]:
        print(f"  YES  {item['original_name']}  {item['uuid']}")
    print(f"Blocked:              {len(plan['blocked'])}")
    for item in plan["blocked"]:
        print(f"  NO   {item['original_name']}  {'; '.join(item['reasons'])}")


def backup_database(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=False)
    destination_connection = sqlite3.connect(destination)
    try:
        with sqlite_readonly(source) as source_connection:
            source_connection.backup(destination_connection)
        require_database_integrity(destination_connection, "database backup")
    finally:
        destination_connection.close()


def load_surgery_state(state_path: Path) -> SurgeryState:
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise SystemExit(f"Surgery state not found: {state_path}") from error
    if state.get("surgery_schema_version") not in SUPPORTED_SURGERY_SCHEMA_VERSIONS:
        raise SystemExit("Unsupported surgery state schema")
    return cast(SurgeryState, state)


def update_surgery_status(
    state_path: Path,
    state: SurgeryState,
    status: str,
    timestamp_key: str | None = None,
) -> None:
    state["status"] = status
    if timestamp_key:
        cast(dict[str, Any], state)[timestamp_key] = datetime.now(
            timezone.utc
        ).isoformat()
    atomic_write_json(state_path, state)


def verify_surgery(state_path: Path) -> tuple[int, int]:
    state_path = state_path.expanduser().resolve()
    state = load_surgery_state(state_path)
    library = Path(state["library"]).resolve()
    archive = Path(state["archive"]).resolve()
    failures: list[str] = []

    with sqlite_readonly(database_path(library)) as connection:
        if database_integrity(connection) != "ok":
            failures.append("Photos.sqlite integrity_check failed")
        for item in state["assets"]:
            count = connection.execute(
                "SELECT COUNT(*) FROM ZINTERNALRESOURCE "
                "WHERE ZASSET=? AND ZDATASTORESUBTYPE=17",
                (item["asset_pk"],),
            ).fetchone()[0]
            if count:
                failures.append(f"{item['uuid']}: RAW resource row still exists")
            asset = connection.execute(
                "SELECT ZPACKEDBADGEATTRIBUTES FROM ZASSET WHERE Z_PK=?",
                (item["asset_pk"],),
            ).fetchone()
            if asset is None:
                failures.append(f"{item['uuid']}: ZASSET row is missing")
            elif (asset[0] or 0) & RAW_BADGE_MASK:
                failures.append(f"{item['uuid']}: Photos RAW badge is still set")
            raw_path = library / item["raw_library_path"]
            if raw_path.exists():
                failures.append(f"{item['uuid']}: RAW still exists inside library")
            primary = library / item["primary_library_path"]
            if not primary.is_file():
                failures.append(f"{item['uuid']}: primary image is missing")
            archived = archive / item["archive_path"]
            if not archived.is_file() or archived.stat().st_size != item["raw_size"]:
                failures.append(f"{item['uuid']}: archive copy is missing/wrong size")
            elif sha256(archived) != item["sha256"]:
                failures.append(f"{item['uuid']}: archive SHA-256 mismatch")

    photos = {photo.uuid: photo for photo in load_photosdb(library).photos()}
    for item in state["assets"]:
        photo = photos.get(item["uuid"])
        if photo is None:
            failures.append(f"{item['uuid']}: Photos asset disappeared")
        elif photo.has_raw:
            failures.append(f"{item['uuid']}: osxphotos still reports has_raw")

    if failures:
        for failure in failures:
            print(f"FAIL  {failure}", file=sys.stderr)
        raise SystemExit(f"Surgery verification failed ({len(failures)} error(s))")
    total = sum(item["raw_size"] for item in state["assets"])
    return len(state["assets"]), total


def apply_surgery(
    library: Path,
    archive: Path,
    state_path: Path,
    confirmation: str,
    show_plan: bool = True,
) -> tuple[int, int]:
    if confirmation != APPLY_CONFIRMATION:
        raise SystemExit(f"Refusing surgery: pass --confirm {APPLY_CONFIRMATION}")
    library = library.expanduser().resolve()
    archive = archive.expanduser().resolve()
    state_path = state_path.expanduser().resolve()
    if state_path.exists():
        previous = load_surgery_state(state_path)
        if previous.get("status") != "rolled_back":
            raise SystemExit(f"Active surgery state already exists: {state_path}")

    plan = build_surgery_plan(library, archive)
    if show_plan:
        print_surgery_plan(plan)
    if not plan["eligible"]:
        raise SystemExit("No assets meet the surgery safety contract")
    require_library_closed(library)

    operation_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = archive / "surgery-backups" / operation_id / "Photos.sqlite"
    backup_database(database_path(library), backup)
    state: SurgeryState = {
        "surgery_schema_version": SURGERY_SCHEMA_VERSION,
        "operation_id": operation_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": "prepared",
        "library": str(library),
        "archive": str(archive),
        "versions": plan["versions"],
        "database_backup": str(backup),
        "assets": plan["eligible"],
        "blocked": plan["blocked"],
    }
    atomic_write_json(state_path, state)

    with sqlite_transaction(database_path(library)) as connection:
        for item in state["assets"]:
            cursor = connection.execute(
                "DELETE FROM ZINTERNALRESOURCE "
                "WHERE Z_PK=? AND ZASSET=? AND ZDATASTORESUBTYPE=17",
                (item["resource_pk"], item["asset_pk"]),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(f"unexpected RAW row count for {item['uuid']}")
            badges_before = item["asset_badges"]
            cursor = connection.execute(
                "UPDATE ZASSET SET ZPACKEDBADGEATTRIBUTES=?, Z_OPT=Z_OPT+1 "
                "WHERE Z_PK=? AND Z_OPT=? "
                "AND COALESCE(ZPACKEDBADGEATTRIBUTES, 0)=?",
                (
                    badges_before & ~RAW_BADGE_MASK,
                    item["asset_pk"],
                    item["asset_opt"],
                    badges_before,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(
                    f"asset badge state changed for {item['uuid']}; "
                    "the transaction has been rolled back"
                )

    update_surgery_status(state_path, state, "database_patched")
    for item in state["assets"]:
        raw_path = library / item["raw_library_path"]
        if sha256(raw_path) != item["sha256"]:
            raise RuntimeError(f"RAW changed before removal: {raw_path}")
        raw_path.unlink()
    update_surgery_status(state_path, state, "applied", "applied_at")
    return verify_surgery(state_path)


def rollback_surgery(state_path: Path, confirmation: str) -> tuple[int, int]:
    if confirmation != ROLLBACK_CONFIRMATION:
        raise SystemExit(f"Refusing rollback: pass --confirm {ROLLBACK_CONFIRMATION}")
    state_path = state_path.expanduser().resolve()
    state = load_surgery_state(state_path)
    library = Path(state["library"]).resolve()
    archive = Path(state["archive"]).resolve()
    require_library_closed(library)
    require_supported_versions(state["versions"])

    for item in state["assets"]:
        source = archive / item["archive_path"]
        destination = library / item["raw_library_path"]
        if destination.exists():
            if sha256(destination) != item["sha256"]:
                raise SystemExit(f"Refusing to overwrite changed RAW: {destination}")
        else:
            copy_verified(source, destination, overwrite=False)

    with sqlite_transaction(database_path(library)) as connection:
        valid_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(ZINTERNALRESOURCE)")
        }
        for item in state["assets"]:
            existing = connection.execute(
                "SELECT Z_PK FROM ZINTERNALRESOURCE WHERE Z_PK=?",
                (item["resource_pk"],),
            ).fetchone()
            if not existing:
                conflict = connection.execute(
                    "SELECT Z_PK FROM ZINTERNALRESOURCE "
                    "WHERE ZASSET=? AND ZDATASTORESUBTYPE=17",
                    (item["asset_pk"],),
                ).fetchone()
                if conflict:
                    raise RuntimeError(f"conflicting RAW resource for {item['uuid']}")
                row = item["resource_row"]
                if not set(row).issubset(valid_columns):
                    raise RuntimeError("saved resource row does not match current schema")
                columns = list(row)
                placeholders = ",".join("?" for _ in columns)
                connection.execute(
                    f"INSERT INTO ZINTERNALRESOURCE ({','.join(columns)}) "
                    f"VALUES ({placeholders})",
                    [decode_sql_value(row[column]) for column in columns],
                )
            badge_bits = item.get("asset_badges", RAW_BADGE_MASK) & RAW_BADGE_MASK
            cursor = connection.execute(
                "UPDATE ZASSET SET "
                "ZPACKEDBADGEATTRIBUTES=COALESCE(ZPACKEDBADGEATTRIBUTES, 0) | ?, "
                "Z_OPT=Z_OPT+1 WHERE Z_PK=?",
                (badge_bits, item["asset_pk"]),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(f"asset row is missing for {item['uuid']}")

    photos = {photo.uuid: photo for photo in load_photosdb(library).photos()}
    for item in state["assets"]:
        if item["uuid"] not in photos or not photos[item["uuid"]].has_raw:
            raise RuntimeError(f"rollback verification failed for {item['uuid']}")
    update_surgery_status(state_path, state, "rolled_back", "rolled_back_at")
    total = sum(item["raw_size"] for item in state["assets"])
    return len(state["assets"]), total


def prompt_yes_no(question: str) -> bool:
    if not sys.stdin.isatty():
        raise SystemExit("The run command requires an interactive terminal")
    while True:
        answer = input(f"{question} [y/N] ").strip().casefold()
        if answer in ("", "n", "no"):
            return False
        if answer in ("y", "yes"):
            return True
        print("Please answer yes or no.")


def prompt_confirmation_phrase() -> bool:
    if not sys.stdin.isatty():
        raise SystemExit("The run command requires an interactive terminal")
    print("\nThis next step modifies the Photos database and removes eligible RAW")
    print("files from the library. The verified archive and backups are retained.")
    print(f"Type {APPLY_CONFIRMATION} to continue, or press Return to stop.")
    return input("> ").strip() == APPLY_CONFIRMATION


def quit_photos_and_wait(library: Path, timeout: int = 20) -> None:
    result = subprocess.run(
        ["osascript", "-e", 'tell application "Photos" to quit'],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise SystemExit(f"Could not quit Photos: {result.stderr.strip()}")

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not library_holders(library):
            return
        time.sleep(1)
    require_library_closed(library)


def default_backup_path(library: Path) -> Path:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return library.with_name(f"{library.stem}.backup-{timestamp}.photoslibrary")


def copy_library_backup(library: Path, backup: Path) -> None:
    if backup.exists():
        raise SystemExit(f"Backup destination already exists: {backup}")
    backup.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["ditto", str(library), str(backup)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise SystemExit(
            f"Full library backup failed; inspect/remove the partial destination "
            f"{backup}: {result.stderr.strip()}"
        )
    backup_db = database_path(backup)
    if not backup_db.is_file():
        raise SystemExit(f"Backup is missing Photos.sqlite: {backup}")
    with sqlite_readonly(backup_db) as connection:
        result = database_integrity(connection)
    if result != "ok":
        raise SystemExit(f"Backup database integrity check failed: {result}")


def interactive_run(library: Path, archive: Path, backup: Path | None) -> int:
    library = library.expanduser().resolve()
    archive = archive.expanduser().resolve()
    backup = (
        backup.expanduser().resolve() if backup else default_backup_path(library)
    )

    photosdb = load_photosdb(library)
    versions = library_versions(photosdb)
    require_supported_versions(versions)
    del photosdb
    gc.collect()

    print("Photos RAW Extractor — interactive guarded workflow")
    print(f"  Library: {library}")
    print(f"  Archive: {archive}")
    print(f"  Backup:  {backup}")
    print(f"  Runtime: Python {versions['python_version']}, "
          f"osxphotos {versions['osxphotos_version']}")
    print("\nLocal JPEG-selected RAW pairs can be modified, including assets")
    print("with nondestructive Photos edits or adjustments.")
    print("iCloud, shared, referenced, and unfamiliar resource layouts will")
    print("be blocked automatically.")
    if not prompt_yes_no("\nQuit Photos and create the full library backup?"):
        print("Stopped before making changes.")
        return 0

    quit_photos_and_wait(library)
    require_library_closed(library)
    print(f"\nCreating full library backup: {backup}")
    copy_library_backup(library, backup)
    print("Backup database integrity: OK")

    if archive.exists():
        manifest_path = archive / MANIFEST_JSON
        if not manifest_path.is_file():
            raise SystemExit(
                f"Archive directory exists without a manifest: {archive}"
            )
        if not prompt_yes_no("\nReuse and verify the existing RAW archive?"):
            print("Stopped after creating the full library backup.")
            return 0
        count, total = verify_archive(archive)
        manifest = read_archive_manifest(archive)
        if Path(manifest["source_library"]).resolve() != library:
            raise SystemExit("Existing archive belongs to a different library")
        print(f"Verified existing archive: {count} RAW(s), {format_bytes(total)}")
    else:
        if not prompt_yes_no("\nExport and checksum the paired RAW files now?"):
            print("Stopped after creating the full library backup.")
            return 0
        count, total = export_raws(library, archive, overwrite=False)
        print(f"Archived and verified {count} RAW(s), {format_bytes(total)}")

    print("\nBuilding the version-locked surgery plan...")
    plan = build_surgery_plan(library, archive)
    print_surgery_plan(plan)
    plan_path = archive / SURGERY_PLAN
    atomic_write_json(plan_path, plan)
    print(f"Plan saved to: {plan_path}")
    if not plan["eligible"]:
        print("Nothing is eligible; the library has not been modified.")
        return 1

    if not prompt_confirmation_phrase():
        print("Stopped before database surgery. Backup and RAW archive were kept.")
        return 0

    state_path = archive / SURGERY_STATE
    count, total = apply_surgery(
        library, archive, state_path, APPLY_CONFIRMATION, show_plan=False
    )
    print(f"\nSurgery verified: {count} asset(s), {format_bytes(total)} removed.")
    print(f"Rollback state: {state_path}")
    print(f"Full backup:    {backup}")

    if prompt_yes_no("\nOpen the modified library in Photos for inspection?"):
        result = subprocess.run(
            ["open", "-a", "Photos", str(library)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            raise SystemExit(f"Could not open Photos: {result.stderr.strip()}")
        print("Photos opened. Inspect the affected images before removing backups.")
    else:
        print("Photos was left closed.")
    return 0


def cleanup_explanation() -> None:
    raise SystemExit(
        "Photos exposes a RAW+JPEG pair as one asset and provides no supported "
        "operation to remove only its RAW resource. The surgery commands implement "
        "an unsupported, version-locked database edit for local paired assets, "
        "including edited assets. Always run surgery-plan and keep both the archive "
        "and the automatic database backup. Never use surgery mode on iCloud/shared "
        "assets."
    )


def command_run(args: argparse.Namespace) -> int:
    return interactive_run(args.library, args.output, args.backup)


def command_scan(args: argparse.Namespace) -> int:
    candidates, unavailable = load_candidates(args.library)
    print_scan(candidates, unavailable)
    return 1 if unavailable else 0


def command_export(args: argparse.Namespace) -> int:
    count, total = export_raws(args.library, args.output, args.overwrite)
    print(f"Archived and verified {count} RAW file(s), {format_bytes(total)} total.")
    print(f"Manifest: {args.output.expanduser().resolve() / MANIFEST_JSON}")
    return 0


def command_verify(args: argparse.Namespace) -> int:
    count, total = verify_archive(args.output)
    print(f"Verified {count} RAW file(s), {format_bytes(total)} total.")
    return 0


def command_cleanup_info(_args: argparse.Namespace) -> int:
    cleanup_explanation()


def command_surgery_plan(args: argparse.Namespace) -> int:
    plan = build_surgery_plan(args.library, args.archive)
    print_surgery_plan(plan)
    output = (
        args.output.expanduser().resolve()
        if args.output
        else args.archive.expanduser().resolve() / SURGERY_PLAN
    )
    atomic_write_json(output, plan)
    print(f"Plan: {output}")
    return 0 if plan["eligible"] else 1


def command_surgery_apply(args: argparse.Namespace) -> int:
    state = (
        args.state.expanduser().resolve()
        if args.state
        else args.archive.expanduser().resolve() / SURGERY_STATE
    )
    count, total = apply_surgery(
        args.library, args.archive, state, args.confirm
    )
    print(f"Surgery verified for {count} asset(s), {format_bytes(total)} removed.")
    print(f"Rollback state: {state}")
    return 0


def command_surgery_verify(args: argparse.Namespace) -> int:
    count, total = verify_surgery(args.state)
    print(f"Surgery verified for {count} asset(s), {format_bytes(total)} removed.")
    return 0


def command_surgery_rollback(args: argparse.Namespace) -> int:
    count, total = rollback_surgery(args.state, args.confirm)
    print(f"Rolled back {count} asset(s), {format_bytes(total)} restored.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Interactively archive and extract paired RAW files from Photos."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run = subparsers.add_parser(
        "run", help="Run the complete guarded workflow interactively"
    )
    run.add_argument("--library", type=Path, required=True)
    run.add_argument("--output", type=Path, default=Path("./raw-export"))
    run.add_argument("--backup", type=Path)
    run.set_defaults(handler=command_run)

    scan = subparsers.add_parser("scan", help="List eligible assets without copying")
    scan.add_argument("--library", type=Path, required=True)
    scan.set_defaults(handler=command_scan)

    export = subparsers.add_parser("export", help="Copy and hash eligible RAW files")
    export.add_argument("--library", type=Path, required=True)
    export.add_argument("--output", type=Path, required=True)
    export.add_argument(
        "--overwrite", action="store_true", help="Replace mismatched archive files"
    )
    export.set_defaults(handler=command_export)

    verify = subparsers.add_parser("verify", help="Verify files against the manifest")
    verify.add_argument("--output", type=Path, required=True)
    verify.set_defaults(handler=command_verify)

    cleanup_info = subparsers.add_parser(
        "cleanup-info", help="Explain why in-place RAW deletion is unsupported"
    )
    cleanup_info.set_defaults(handler=command_cleanup_info)

    surgery_plan = subparsers.add_parser(
        "surgery-plan", help="Plan guarded local-only database surgery"
    )
    surgery_plan.add_argument("--library", type=Path, required=True)
    surgery_plan.add_argument("--archive", type=Path, required=True)
    surgery_plan.add_argument("--output", type=Path)
    surgery_plan.set_defaults(handler=command_surgery_plan)

    surgery_apply = subparsers.add_parser(
        "surgery-apply", help="Remove eligible RAW resources from the library"
    )
    surgery_apply.add_argument("--library", type=Path, required=True)
    surgery_apply.add_argument("--archive", type=Path, required=True)
    surgery_apply.add_argument("--state", type=Path)
    surgery_apply.add_argument("--confirm", required=True)
    surgery_apply.set_defaults(handler=command_surgery_apply)

    surgery_verify = subparsers.add_parser(
        "surgery-verify", help="Verify a completed surgery operation"
    )
    surgery_verify.add_argument("--state", type=Path, required=True)
    surgery_verify.set_defaults(handler=command_surgery_verify)

    surgery_rollback = subparsers.add_parser(
        "surgery-rollback", help="Restore RAW rows and files from the archive"
    )
    surgery_rollback.add_argument("--state", type=Path, required=True)
    surgery_rollback.add_argument("--confirm", required=True)
    surgery_rollback.set_defaults(handler=command_surgery_rollback)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    return args.handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
