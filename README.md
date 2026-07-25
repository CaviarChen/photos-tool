# Photos RAW Extractor

`photos_raw_extractor.py` finds only Photos assets that contain a normal image
plus an associated RAW file. Standalone RAW assets and assets without RAW data
are skipped. Paired assets remain candidates when they contain nondestructive
Photos edits or adjustments.

## Environment setup

The dependency is isolated in a workspace-local virtual environment and pinned
in `requirements.txt`. Python 3.13 is recorded in `.python-version`.

Create or refresh the environment:

```bash
python3 --version  # should report Python 3.13.x
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip check
```

Activate it if you prefer shorter commands:

```bash
source .venv/bin/activate
python photos_raw_extractor.py --help
```

Activation is optional; the examples below call `.venv/bin/python` explicitly
so it is always clear which interpreter and dependencies are being used.

## Happy path

Run the complete workflow interactively:

```bash
.venv/bin/python photos_raw_extractor.py run \
  --library ./test_library.photoslibrary \
  --output ./export
```

The `run` command pauses before each consequential stage. It:

1. Shows and validates the library, archive, runtime, and automatically named
   full-library backup paths.
2. Asks before quitting Photos and creating the full backup.
3. Asks before exporting and checksumming the RAW archive.
4. Displays and saves the eligibility plan.
5. Requires typing `UNSUPPORTED-DATABASE-SURGERY` before modifying anything.
6. Applies and verifies the database surgery.
7. Shows the rollback state and backup paths.
8. Asks whether to reopen the modified library in Photos.

Use `--backup /path/to/new-backup.photoslibrary` to choose the full-backup
location. If omitted, a timestamped backup is created next to the source
library. Keep both the backup and archive until the modified library has been
inspected and used successfully.

The normal `scan`, `export`, and `verify` commands are read-only with respect to
the Photos library. They copy original RAW files into one directory per capture
year and create SHA-256 JSON and CSV manifests. Re-running an export is safe:
matching files are verified and left in place; conflicting files cause an
error unless `--overwrite` is specified.

## Usage

Use the workspace virtual environment, which contains `osxphotos`:

```bash
.venv/bin/python photos_raw_extractor.py scan \
  --library ./test_library.photoslibrary

.venv/bin/python photos_raw_extractor.py export \
  --library ./test_library.photoslibrary \
  --output ./export

.venv/bin/python photos_raw_extractor.py verify --output ./export
```

The resulting layout is similar to:

```text
export/
├── 2025/
│   └── DSC01234.arw
├── 2026/
│   └── DSC05795.arw
├── raw-archive-manifest.csv
└── raw-archive-manifest.json
```

Filename collisions within the same year receive a short Photos UUID suffix.

## Experimental database surgery

Apple Photos stores a RAW+JPEG pair as one Photos asset. Neither Photos nor
`osxphotos` provides a supported operation to detach its RAW resource. This
tool therefore includes an **unsupported and version-locked** surgery mode. It
removes the RAW resource's database row and then removes the already archived
RAW file from the library. It also clears Photos' RAW badge bit so the remaining
asset is no longer displayed as JPEG+RAW. The Photos asset, JPEG, UUID, faces,
albums, edits, adjustments, and metadata remain in place.

This mode was tested only with:

- Photos 11.1
- Photos database version 5001
- Photos model version 19607
- `osxphotos` 0.76.1

The script refuses all other schema or `osxphotos` versions. Normal archive
commands can still run with a compatible newer version, but surgery cannot. It
also refuses an asset if any of these conditions applies:

- the RAW is selected as the original;
- the asset or resource has iCloud/shared state;
- either original is missing, remote, or externally referenced;
- the RAW resource layout differs from the tested single local subtype-17 row;
- the RAW has bookmark, volume, cloud-resource, or upload-job dependencies;
- the archive is absent or does not match the source SHA-256 digest.

### Required sequence

First quit Photos. For an important library, make a separate full copy of the
entire `.photoslibrary` bundle in addition to the automatic SQLite backup.

Archive and verify every paired RAW:

```bash
.venv/bin/python photos_raw_extractor.py export \
  --library ./test_library.photoslibrary \
  --output ./export
```

Generate and inspect the surgery plan. This does not modify the library:

```bash
.venv/bin/python photos_raw_extractor.py surgery-plan \
  --library ./test_library.photoslibrary \
  --archive ./export
```

Apply only the eligible rows. The confirmation text is deliberately explicit:

```bash
.venv/bin/python photos_raw_extractor.py surgery-apply \
  --library ./test_library.photoslibrary \
  --archive ./export \
  --confirm UNSUPPORTED-DATABASE-SURGERY
```

The apply command refuses to run if Photos or a background process has the
target database open. Before changing anything it creates a consistent SQLite
backup under `export/surgery-backups/`. It also writes
`export/raw-surgery-state.json`, which contains the original resource rows and
asset badge state and is required for verification and rollback.

Verify again at any time:

```bash
.venv/bin/python photos_raw_extractor.py surgery-verify \
  --state ./export/raw-surgery-state.json
```

Then open Photos and inspect the affected assets. Do not run Photos Repair: the
database and physical resources have already been made consistent by the
operation.

### Rollback

Quit Photos before rollback. Keep the archive unchanged because it is the
source used to restore the exact RAW bytes:

```bash
.venv/bin/python photos_raw_extractor.py surgery-rollback \
  --state ./export/raw-surgery-state.json \
  --confirm ROLLBACK-DATABASE-SURGERY
```

Rollback copies each checksum-verified RAW back to its original internal path,
reinserts the exact saved resource row, restores the RAW badge bit, runs SQLite
integrity checks, and confirms that `osxphotos` once again reports a RAW pair.

### Important boundary

Direct Photos database editing is undocumented by Apple and could stop working
after any macOS update. Core Data persistent-history entries are not generated
by this operation. The tested local library accepted the patch when opened in
Photos, but surgery mode must not be used for iCloud Photos, Shared Library, or
an unrecognized database version.
