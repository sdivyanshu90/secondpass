# Self-hosting and release verification

## Run on one host

From the checkout or extracted source bundle, start the service and create a project.

```sh
docker compose up --build --wait
curl --silent --show-error --fail http://127.0.0.1:8040/healthz
docker compose exec workbench secondpass init --name "Support"
```

Open `http://127.0.0.1:8040` and enter the review key. The CLI prints a separate ingest key for instrumentation. Store the two keys according to their roles. Each `init` creates a project and prints its credentials once.

Compose builds from the pinned Python image and locked runtime dependencies. The first build requires access to the image registry and Python packages. The running workbench uses a single process, SQLite and a named volume mounted at `/data`. It runs as UID/GID 10001 with a read-only root filesystem, drops Linux capabilities and binds its published port to loopback. Set `SECONDPASS_PORT` in `.env` to change the host port. The health check reads the project table. A successful response is `{"status":"ok"}`.

```sh
docker compose ps
docker compose exec workbench secondpass projects
docker compose down
docker compose up --no-build --wait
```

The last two commands recreate the container with its existing database. Compose derives its project name from the source directory by default. Keep a consistent project name or set `COMPOSE_PROJECT_NAME` when moving the source tree. Volume access grants administrative access to all projects. Supported deployment and privacy boundaries are documented separately. [Security](../SECURITY.md) · [Architecture](architecture.md)

## Back up, restore and upgrade

Stop the service before copying the entire SQLite directory so its database and any WAL files represent the same moment. This example saves a private backup under the operator's home directory and checks its integrity.

```sh
backup_dir=$(mktemp -d "$HOME/secondpass-backup.XXXXXXXX")
docker compose stop workbench
docker compose cp workbench:/data/. "$backup_dir/"
docker compose up --no-build --wait
python3 - "$backup_dir/workspace.sqlite3" <<'PY'
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

uri = Path(sys.argv[1]).resolve().as_uri() + "?mode=ro"
with closing(sqlite3.connect(uri, uri=True)) as db:
    assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
print("Backup integrity check passed")
PY
```

Test that backup with a fresh Compose project and an unused loopback port. The command checks that the target database path is empty. The workbench user writes the restored files, preserving its access to the database.

```bash
(
  set -euo pipefail
  export COMPOSE_PROJECT_NAME="secondpass-restore-$(date +%s)"
  export SECONDPASS_PORT=0
  docker compose build
  tar -C "$backup_dir" -cf - . | docker compose run --rm --no-deps -T workbench sh -c \
    'test ! -e "$SECONDPASS_DB" && tar --no-same-owner -xf - -C /data'
  docker compose up --no-build --wait
  docker compose port workbench 8040
  docker compose exec -T workbench secondpass projects
  docker compose down
)
```

Protect backups like the live workspace. Keep the previous release and a verified backup before upgrading. The service applies numbered migrations on startup and checks for a newer schema. To roll back, use the previous release with a separate volume restored from its pre-upgrade backup. Review the restored project before switching clients. `docker compose down --volumes` deletes that Compose project's workspace.

## Build and inspect release artifacts

Run these commands from the source root using Python 3.11 or newer, GNU tar and SHA-256 utilities. The source builder is standard-library only. It selects repository inputs by path, rejects symlink inputs and writes fixed archive metadata. The archive contains the application, migrations, fixtures, examples, tests, docs and its own build script. Its per-file manifest records the SHA-256 digest of each selected input. The sidecar checksum covers the whole compressed archive.

```sh
archive=$(python3 scripts/package_release.py --output-dir dist)
(cd "$(dirname "$archive")" && sha256sum --strict -c "$(basename "$archive").sha256")
source_dir=$(mktemp -d)
tar -xzf "$archive" --strip-components=1 -C "$source_dir"
(cd "$source_dir" && sha256sum --quiet --strict -c MANIFEST.sha256)
export SOURCE_DATE_EPOCH=315532800
python3 -m pip wheel --no-deps --wheel-dir "$PWD/dist" "$source_dir"
```

The package, OpenAPI document, wheel and source archive take their version from `secondpass.__version__`. The fixed build epoch is January 1, 1980, the earliest timestamp the wheel's ZIP format supports. CI compares wheel bytes from two separate source extractions using the same build environment.

Review `MANIFEST.sha256` in the extraction before distributing the files. The wheel carries the CLI, SDK, server, static assets, migrations, support and room-booking fixtures, LICENSE and NOTICE. The complete source archive also supplies Compose, documentation, examples and contribution materials.

For a machine without package-index access, prepare a wheelhouse using a connected machine with the same target platform and Python ABI. The wheelhouse can also build the Second Pass wheel from the verified source with the package index disabled.

```sh
wheelhouse=$(mktemp -d)
python3 -m pip download --only-binary=:all: --dest "$wheelhouse" -r requirements.lock \
  setuptools==78.1.1 wheel==0.46.3 packaging==26.4
SOURCE_DATE_EPOCH=315532800 python3 -m pip wheel --no-index --find-links "$wheelhouse" --no-deps \
  --wheel-dir "$wheelhouse" "$source_dir"
```

Transfer the wheelhouse and `requirements.lock` to the target host, set `wheelhouse` to its local path, then install in a new environment. The deterministic demo runs offline once installed.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --no-index --find-links "$wheelhouse" \
  -r requirements.lock "$wheelhouse"/secondpass-*-py3-none-any.whl
.venv/bin/python -m pip check
.venv/bin/secondpass demo --workload booking --seed-only
.venv/bin/secondpass demo
```

## Release checklist

- Run the core suite with its local Chromium browser and the optional framework suite using the pinned separate environment. Record the Python version, exact results and any skipped checks. [Contribution guide](../CONTRIBUTING.md)
- Review migration, authentication, project isolation, redaction, human approvals and held-out evaluation acceptance results. Record remaining constraints and the scope of any external integrations tested.
- Review license files for changed dependencies, confirm the notices in the built wheel and inspect the archive manifest for unintended files. [Notices](../NOTICE)
- Generate the source bundle twice from the same inputs and compare the archives. Verify the archive checksum, extract it, verify the file manifest and build the wheel from that extraction. Install the wheel in a clean environment and run its CLI outside the checkout.
- Build and start Compose from the release source. Query `/healthz`, create a disposable project, recreate the container and verify the project survives. Test a backup in a separate volume before performing a storage upgrade.
- Review the changelog or engineering status, quick start, supported operating mode and unresolved limits against the release artifacts. Public upload, tagging and deployment are separate maintainer decisions.

CI configures these package, browser, framework and Compose checks on GitHub-hosted Linux. [Workflow](../.github/workflows/ci.yml)
