"""Keep the game-learning store connected, not merely implemented.

The admission module can write the three game collections, but a module that is only called by a
test is a fixture on paper. This worker is the permanent fixture: a systemd service that holds the
sealed Mongo credential, keeps the five indexes in place, admits every plan left in its inbox
through the Axis, and writes a heartbeat document under a `game-admit` receipt. A stopped worker is
visible as a stale status file, not as a sentence that says the store is fine.

Why a heartbeat: an empty store cannot prove it is reachable. The heartbeat is a real document in
`secure_shell.game_store_status`, stamped with the Axis receipt that admitted it. It records the
database ping, the collection counts and the five index names, and nothing that identifies this
host, a credential or a local path. The worker never claims an episode was played; the episode
counts are read from the collections and are allowed to stay zero.

The loop does not exit on a transient failure. Mongo down, the Axis down, a malformed plan: each is
recorded as a named refusal in the status file, and the worker retries on its interval. `--once`
runs one pass and exits non-zero when that pass was refused, which is how an installation is tested.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from impl.game import admission as adm
from impl.packages.identity import Refused
from impl.packages.mongo_store import client as mongo_client

STATUS_SCHEMA = "secure-shell.game-store-status/1"
HEARTBEAT_SCHEMA = "secure-shell.game-store-heartbeat/1"
HEARTBEAT_COLLECTION = "game_store_status"
DEFAULT_INBOX = "/var/lib/secure-shell/game-inbox"
DEFAULT_ARCHIVE = "/var/lib/secure-shell/game-archive"
DEFAULT_STATUS = "/var/lib/secure-shell/game-store-status.json"
DEFAULT_AXIS = "http://127.0.0.1:8787"
DEFAULT_DRIVER = "game-store"
VERIFIER = "secure-shell-game-store"
ATTEST_HOURS = 24
HEARTBEAT_DAYS = 7


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def credential(credential_name: str | None, uri_file: str | None) -> str:
    """The sealed credential is read from the unit's credential directory, never from the ambient env."""
    if credential_name:
        root = os.environ.get("CREDENTIALS_DIRECTORY", "")
        if not root:
            raise Refused("game-credential-absent", credential_name,
                          "CREDENTIALS_DIRECTORY is not set; run under the systemd unit")
        path = Path(root) / credential_name
        if not path.is_file():
            raise Refused("game-credential-absent", credential_name, "the credential file is absent")
        return path.read_text(encoding="utf-8").strip()
    if uri_file:
        return Path(uri_file).read_text(encoding="utf-8").strip()
    raise Refused("game-credential-absent", "worker", "no --credential or --uri-file was supplied")


def register(axis: str, driver: str) -> None:
    """Idempotent registration and a self-attestation the status file names as self-attested."""
    try:
        adm.post(axis, "/api/axis/drivers", {
            "id": driver, "kind": "cua-node", "revision": "1",
            "capabilities": [adm.AXIS_ACTION],
        })
    except Refused as refusal:
        if refusal.refusal != "driver-duplicate":
            raise
    adm.post(axis, "/api/axis/attest", {
        "driver": driver, "verifier": VERIFIER,
        "expiresAt": int(time.time() * 1000) + ATTEST_HOURS * 3_600_000,
    })


def collection_counts(handle, database: str) -> dict[str, int]:
    return {name: int(handle[database][name].count_documents({})) for name in adm.COLLECTIONS}


def collection_indexes(handle, database: str) -> dict[str, list[str]]:
    return {name: sorted(handle[database][name].index_information())
            for name in adm.COLLECTIONS}


def heartbeat_document(handle, database: str, processed: int, refused: int,
                       driver: str = DEFAULT_DRIVER) -> dict[str, Any]:
    at = now()
    document = {
        "_id": "heartbeat:" + at,
        "schema": HEARTBEAT_SCHEMA,
        "at": at,
        "state": "held",
        "mongo": {
            "database": database,
            "ping": True,
            "counts": collection_counts(handle, database),
            "indexes": collection_indexes(handle, database),
        },
        "worker": {
            "driver": driver,
            "self_attested": True,
            "processed": processed,
            "refused": refused,
        },
    }
    document["digest"] = adm.digest(document)
    return document


def store_heartbeat(handle, axis: str, driver: str, database: str,
                    document: dict[str, Any]) -> dict[str, Any]:
    """One real update: a ticket, a read receipt for the manifest, then the heartbeat write."""
    rows = [(HEARTBEAT_COLLECTION, document)]
    answer = adm.axis_admit(axis, driver, rows, database)
    adm.check_receipt(answer["receipt"], driver, adm.manifest_axis_digest(rows, database),
                      answer["ticket"])
    stored = dict(document)
    stored["axis_receipt"] = answer["receipt"]["digest"]
    stored["digest"] = adm.digest(stored)
    handle[database][HEARTBEAT_COLLECTION].replace_one({"_id": stored["_id"]}, stored, upsert=True)
    return stored


def prune_heartbeats(handle, database: str, days: int = HEARTBEAT_DAYS) -> int:
    """Keep the operational heartbeat bounded; an unbounded status log is not a fixture."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    answer = handle[database][HEARTBEAT_COLLECTION].delete_many({"_id": {"$lt": "heartbeat:" + cutoff}})
    return int(getattr(answer, "deleted_count", 0))


def status_document(stored: dict[str, Any], processed: int, refused: int) -> dict[str, Any]:
    return {
        "schema": STATUS_SCHEMA,
        "at": now(),
        "state": "held",
        "store": stored["_id"],
        "axis_receipt": stored.get("axis_receipt"),
        "mongo": stored["mongo"],
        "worker": stored["worker"],
        "refusal": None,
    }


def refused_status(code: str, processed: int, refused: int,
                   driver: str = DEFAULT_DRIVER) -> dict[str, Any]:
    return {
        "schema": STATUS_SCHEMA, "at": now(), "state": "refused", "refusal": code,
        "worker": {"driver": driver, "self_attested": True,
                   "processed": processed, "refused": refused},
    }


def write_status(path: Path, document: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def archive_plan(path: Path, archive: Path, suffix: str, payload: dict[str, Any]) -> None:
    archive.mkdir(parents=True, exist_ok=True)
    sidecar = archive / (path.stem + suffix)
    sidecar.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    target = archive / path.name
    if target.exists():
        target.unlink()
    os.replace(path, target)


def process_plan(path: Path, archive: Path, handle, axis: str, driver: str,
                 database: str) -> dict[str, Any]:
    plan = json.loads(path.read_text(encoding="utf-8"))
    rows = adm.rows_of(plan, database)
    answer = adm.axis_admit(axis, driver, rows, database)
    adm.check_receipt(answer["receipt"], driver, adm.manifest_axis_digest(rows, database),
                      answer["ticket"])
    result = adm.admit_plan(handle, plan, answer["receipt"], database,
                            answer["ticket"], driver)
    archive_plan(path, archive, ".admitted.json", result)
    return result


def run(args) -> int:
    inbox = Path(args.inbox)
    archive = Path(args.archive)
    status_path = Path(args.status)
    export_path = Path(args.status_export) if args.status_export else None
    inbox.mkdir(parents=True, exist_ok=True)
    processed = 0
    refused = 0
    while True:
        try:
            uri = credential(args.credential, args.uri_file)
            handle = mongo_client(uri)
            adm.ensure_indexes(handle, args.database)
            register(args.axis, args.driver)
            for plan_path in sorted(inbox.glob("*.json")):
                try:
                    process_plan(plan_path, archive, handle, args.axis, args.driver, args.database)
                    processed += 1
                except Refused as refusal:
                    refused += 1
                    archive_plan(plan_path, archive, ".refused.json", refusal.as_dict())
            heartbeat = heartbeat_document(handle, args.database, processed, refused, args.driver)
            stored = store_heartbeat(handle, args.axis, args.driver, args.database, heartbeat)
            prune_heartbeats(handle, args.database)
            status = status_document(stored, processed, refused)
        except Refused as refusal:
            status = refused_status(refusal.refusal, processed, refused, args.driver)
        except Exception as error:  # noqa: BLE001 - a daemon records the failure and keeps its interval
            status = refused_status(type(error).__name__, processed, refused, args.driver)
        write_status(status_path, status)
        if export_path is not None:
            try:
                write_status(export_path, status)
            except OSError:
                pass
        if args.once:
            return 0 if status.get("state") == "held" else 1
        time.sleep(args.interval)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="impl.game.worker")
    parser.add_argument("command", nargs="?", choices=("run", "status"), default="run")
    parser.add_argument("--credential")
    parser.add_argument("--uri-file")
    parser.add_argument("--axis", default=os.environ.get("AXIS_URL", DEFAULT_AXIS))
    parser.add_argument("--driver", default=DEFAULT_DRIVER)
    parser.add_argument("--database", default=adm.DATABASE)
    parser.add_argument("--inbox", default=DEFAULT_INBOX)
    parser.add_argument("--archive", default=DEFAULT_ARCHIVE)
    parser.add_argument("--status", default=DEFAULT_STATUS)
    parser.add_argument("--status-export",
                        default=os.environ.get("GAME_STORE_STATUS_EXPORT") or None)
    parser.add_argument("--interval", type=float, default=15.0)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "status":
        path = Path(args.status)
        if not path.is_file():
            print(json.dumps({"schema": STATUS_SCHEMA, "state": "absent",
                              "refusal": "store-status-absent"}, sort_keys=True))
            return 1
        print(path.read_text(encoding="utf-8").strip())
        return 0
    return run(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
