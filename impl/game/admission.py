"""Admit game-learning documents through the Axis, never around it.

`civilian-restore` plans the documents and does not write them. This module is the other half of
that contract: it checks every planned payload, presents the canonical plan manifest to the Axis
for a `game-admit` ticket, requires a receipt in which the Axis recomputed that manifest digest,
and only then stamps the receipt and stores the document.

Three collections carry the loop:

    secure_shell.game_episodes      one civilian.game-episode/1 record, keyed by episode_id
    secure_shell.game_measurements  metric rows, keyed by episode_id + ":" + metric
    secure_shell.game_lessons       lesson rows, keyed by lesson_id

The planner's digest is the document's identity while it is planned; admission keeps it as
`plan_digest`, stamps the Axis receipt, and recomputes the stored digest over the admitted body.
A stored document is therefore reproducible from its own bytes, and a plan re-offered with the
same identity and different bytes is refused `game-document-digest` rather than overwritten.

What this proves and what it does not: a matching digest proves the document is the document the
Axis witnessed. It does not prove the episode was a real match, that the postcondition is true, or
that a civilian learned anything. Those claims need the CUA receipt and the independent readback,
which are fields of the episode and not of this store.

A direct client write is the refusal this module exists to prevent. `admit_plan` cannot be called
without a receipt, and a receipt is only issued by the Axis to an attested driver that declared
`game-admit`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from blake3 import blake3

from impl.packages.identity import Refused
from impl.packages.mongo_store import client as mongo_client

DATABASE = "secure_shell"
ADMISSION_SCHEMA = "secure-shell.game-admission/1"
RECEIPT_SCHEMA = "secure-shell.axis-receipt/1"
AXIS_ACTION = "game-admit"
AXIS_SCOPE = "device"
TIMEOUT_S = 20

SCHEMAS = {
    "game_episodes": "civilian.game-episode/1",
    "game_measurements": "civilian.game-measurement/1",
    "game_lessons": "civilian.game-lesson/1",
}
COLLECTIONS = tuple(SCHEMAS)

# The indexes are the ones docs/GAME-LEARNING-MEASUREMENT.md §5 names. A named index is idempotent:
# a second run finds it and leaves it alone, and a conflicting existing index is an error, not a
# silent replacement.
INDEXES = (
    ("game_episodes", (("resident_id", 1), ("started_at", -1)), "resident_started", {}),
    ("game_episodes", (("game", 1), ("started_at", -1)), "game_started", {}),
    ("game_episodes", (("ticket.id", 1),), "ticket_id", {"unique": True}),
    ("game_measurements", (("metric", 1), ("recorded_at", -1)), "metric_recorded", {}),
    ("game_lessons", (("resident_id", 1), ("created_at", -1)), "resident_created", {}),
)

REQUIRED = {
    "game_episodes": ("episode_id", "resident_id", "body_id", "game", "started_at", "ended_at",
                      "observation", "decisions", "ticket", "action", "postcondition",
                      "measurement", "learning"),
    "game_measurements": ("metric", "value", "sample", "evidence_ref", "recorded_at"),
    "game_lessons": ("lesson_id", "episode_id", "resident_id", "update", "applied",
                     "evidence_ref"),
}
STATE_PLANNED = "planned-not-admitted"
STATE_ADMITTED = "admitted"

GROUPS = {
    "game_episodes": "episodes",
    "game_measurements": "measurements",
    "game_lessons": "lessons",
}


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def digest_bytes(raw: bytes) -> str:
    return "blake3:" + blake3(raw).hexdigest()


def axis_digest_bytes(raw: bytes) -> str:
    """The Axis receipt digest is SHA-256; the document digest is BLAKE3. They are not the same."""
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def digest(document: dict[str, Any]) -> str:
    """The family's canonical document digest: everything but the digest fields themselves."""
    body = {key: value for key, value in document.items() if key != "digest"}
    if isinstance(body.get("mongo"), dict):
        body["mongo"] = {key: value for key, value in body["mongo"].items() if key != "digest"}
    return digest_bytes(canonical(body))


def problems(document: Any, collection: str, state: str = STATE_PLANNED,
             database: str = DATABASE) -> list[str]:
    """Every reason this document cannot be admitted, named rather than returned as a boolean."""
    found: list[str] = []
    if collection not in SCHEMAS:
        return [f"collection:{collection}"]
    if not isinstance(document, dict):
        return ["document-not-object"]
    if document.get("schema") != SCHEMAS[collection]:
        found.append("schema")
    identifier = document.get("_id")
    if not isinstance(identifier, str) or identifier == "":
        found.append("_id")
    for field in REQUIRED[collection]:
        if field not in document:
            found.append(f"missing:{field}")
    if not document.get("created_at"):
        found.append("created_at")
    if document.get("state") != state:
        found.append("state")
    if document.get("axis_receipt", "absent") not in (None, "absent"):
        found.append("axis_receipt-prestamped")
    mongo = document.get("mongo")
    if not isinstance(mongo, dict):
        found.append("mongo")
    else:
        if mongo.get("database") != database:
            found.append("mongo-database")
        if mongo.get("collection") != collection:
            found.append("mongo-collection")
        if mongo.get("document_id") != identifier:
            found.append("mongo-document-id")
        if mongo.get("digest") != document.get("digest"):
            found.append("mongo-digest")
    if isinstance(document.get("digest"), str) and document.get("digest") != digest(document):
        found.append("digest")
    if collection == "game_episodes":
        if document.get("episode_id") != identifier:
            found.append("episode_id")
        decisions = document.get("decisions")
        if not isinstance(decisions, list) or len(decisions) < 2:
            found.append("decisions")
        else:
            instruments = {row.get("instrument") for row in decisions if isinstance(row, dict)}
            if "laya" not in instruments:
                found.append("laya-absent")
            if not ({"von", "classifier"} & instruments):
                found.append("von-or-classifier-absent")
        ticket = document.get("ticket")
        if not isinstance(ticket, dict) or not ticket.get("id"):
            found.append("ticket")
        if not isinstance(document.get("postcondition"), dict) or not isinstance(
                document.get("postcondition", {}).get("passed"), bool):
            found.append("postcondition")
        if isinstance(document.get("mongo"), dict) and not str(
                document.get("mongo", {}).get("digest", "")).startswith("blake3:"):
            found.append("mongo-digest-format")
    if collection == "game_lessons" and document.get("lesson_id") != identifier:
        found.append("lesson_id")
    if collection == "game_measurements":
        if not isinstance(document.get("value"), (int, float)):
            found.append("value")
        if not isinstance(document.get("sample"), int) or document.get("sample", 0) < 1:
            found.append("sample")
    return found


def rows_of(plan: dict[str, Any], database: str = DATABASE) -> list[tuple[str, dict[str, Any]]]:
    """The plan's three groups as one ordered list, refusing an unknown group rather than ignoring it."""
    if plan.get("schema") != "civilian-restore.game-learning-plan/1":
        raise Refused("game-plan-schema", "plan", "not a game-learning plan")
    if plan.get("state") != STATE_PLANNED:
        raise Refused("game-plan-state", "plan", "the plan is not in the planned state")
    rows: list[tuple[str, dict[str, Any]]] = []
    for collection in COLLECTIONS:
        group = plan.get(GROUPS[collection])
        if group is None:
            continue
        if not isinstance(group, list):
            raise Refused("game-plan-group", collection, "the group is not a list")
        for document in group:
            found = problems(document, collection, database=database)
            if found:
                raise Refused("game-document-invalid", str((document or {}).get("_id")),
                              ",".join(found))
            rows.append((collection, document))
    if not rows:
        raise Refused("game-plan-empty", "plan", "the plan carries no documents")
    seen: set[tuple[str, str]] = set()
    for collection, document in rows:
        key = (collection, document["_id"])
        if key in seen:
            raise Refused("game-plan-duplicate", document["_id"], f"twice in {collection}")
        seen.add(key)
    return rows


def manifest(rows: list[tuple[str, dict[str, Any]]], database: str = DATABASE) -> dict[str, Any]:
    documents = sorted(
        ({"collection": collection, "document_id": document["_id"], "digest": document["digest"]}
         for collection, document in rows),
        key=lambda row: (row["collection"], row["document_id"]),
    )
    return {"schema": ADMISSION_SCHEMA, "database": database, "documents": documents}


def manifest_digest(rows: list[tuple[str, dict[str, Any]]], database: str = DATABASE) -> str:
    return digest_bytes(canonical(manifest(rows, database)))


def manifest_axis_digest(rows: list[tuple[str, dict[str, Any]]], database: str = DATABASE) -> str:
    return axis_digest_bytes(canonical(manifest(rows, database)))


def ensure_indexes(handle, database: str = DATABASE) -> list[str]:
    """Create the five declared indexes; an existing one is left as it is."""
    created = []
    for collection, keys, name, options in INDEXES:
        try:
            handle[database][collection].create_index(list(keys), name=name, **options)
        except Exception as error:  # noqa: BLE001 - a store error is named, never swallowed
            raise Refused("game-index", f"{database}.{collection}.{name}", type(error).__name__)
        created.append(f"{collection}.{name}")
    return created


def post(axis: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
    request = urllib.request.Request(
        axis.rstrip("/") + path,
        data=json.dumps(body).encode("utf-8"),
        headers={"content-type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as answer:
            return json.loads(answer.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        payload = json.loads(error.read().decode("utf-8") or "{}")
        raise Refused(
            str(payload.get("refused") or "axis-refused"),
            str(payload.get("subject") or body.get("driver") or "axis"),
            str(payload.get("why") or payload.get("detail") or f"http {error.code}"),
        )


def axis_admit(axis: str, driver: str, rows: list[tuple[str, dict[str, Any]]],
               database: str = DATABASE) -> dict[str, Any]:
    """Ask the Axis for a game-admit ticket, present the manifest, and keep the receipt."""
    answer = post(axis, "/api/axis/tickets",
                 {"driver": driver, "action": AXIS_ACTION, "scope": AXIS_SCOPE})
    ticket = answer.get("ticket") or {}
    if ticket.get("action") != AXIS_ACTION or ticket.get("driver") != driver:
        raise Refused("game-ticket-mismatch", driver, "the Axis issued another action or driver")
    payload = canonical(manifest(rows, database))
    receipt = post(axis, "/api/axis/act", {
        "ticket": ticket.get("id"), "action": AXIS_ACTION, "driver": driver,
        "presenter": driver, "digest": axis_digest_bytes(payload),
        "bytes": payload.decode("utf-8"),
    }).get("receipt") or {}
    return {"ticket": ticket, "receipt": receipt}


def check_receipt(receipt: dict[str, Any], driver: str, manifest_digest_value: str,
                  ticket: dict[str, Any] | None = None) -> None:
    """A receipt is worth what the Axis recomputed, not what the caller typed."""
    if receipt.get("schema") != RECEIPT_SCHEMA:
        raise Refused("game-receipt-schema", driver, "not an Axis receipt")
    if receipt.get("action") != AXIS_ACTION:
        raise Refused("game-receipt-action", driver, f"receipt names {receipt.get('action')}")
    if receipt.get("driver") != driver:
        raise Refused("game-receipt-driver", driver, f"receipt names {receipt.get('driver')}")
    if receipt.get("digest") != manifest_digest_value:
        raise Refused("game-receipt-digest", driver, "the receipt names another manifest")
    if receipt.get("digestState") != "read" or receipt.get("recomputed") != manifest_digest_value:
        raise Refused("game-receipt-unread", driver, "the Axis did not recompute the manifest")
    if ticket is not None and receipt.get("ticket") != ticket.get("id"):
        raise Refused("game-receipt-ticket", driver, "the receipt names another ticket")


def admit_plan(handle, plan: dict[str, Any], receipt: dict[str, Any],
               database: str = DATABASE, ticket: dict[str, Any] | None = None,
               driver: str | None = None) -> dict[str, Any]:
    """Admit every planned document under a receipt; the store is written only after it is checked."""
    rows = rows_of(plan, database)
    expected = manifest_digest(rows, database)
    expected_axis = manifest_axis_digest(rows, database)
    if plan.get("plan_digest") not in (None, expected):
        raise Refused("game-plan-digest", "plan", "the plan's manifest digest does not recompute")
    check_receipt(receipt, driver or str(receipt.get("driver") or ""), expected_axis, ticket)
    indexes = ensure_indexes(handle, database)
    admitted = []
    for collection, document in rows:
        existing = handle[database][collection].find_one({"_id": document["_id"]})
        if existing is not None:
            if existing.get("plan_digest") != document["digest"]:
                raise Refused("game-document-digest", document["_id"],
                              f"stored plan digest {existing.get('plan_digest')}, "
                              f"offered {document['digest']}")
            admitted.append({"collection": collection, "document_id": document["_id"],
                             "digest": existing.get("digest"), "duplicate": True})
            continue
        stored = dict(document)
        stored["state"] = STATE_ADMITTED
        stored["plan_digest"] = document["digest"]
        stored["axis_receipt"] = receipt.get("digest")
        stored["mongo"] = dict(document["mongo"])
        stored["digest"] = digest(stored)
        stored["mongo"]["digest"] = stored["digest"]
        try:
            handle[database][collection].insert_one(stored)
        except Exception as error:  # noqa: BLE001 - a store error is named, never swallowed
            raise Refused("game-store", document["_id"], type(error).__name__)
        readback = handle[database][collection].find_one({"_id": stored["_id"]}) or {}
        if readback.get("digest") != stored["digest"] or digest(readback) != stored["digest"]:
            raise Refused("game-document-digest", document["_id"],
                          "the document read back does not match what was written")
        admitted.append({"collection": collection, "document_id": document["_id"],
                         "digest": stored["digest"], "plan_digest": stored["plan_digest"],
                         "duplicate": False})
    return {"state": "admitted", "database": database, "axis_receipt": receipt.get("digest"),
            "plan_digest": expected, "axis_digest": expected_axis,
            "documents": len(admitted), "indexes": indexes,
            "admitted": admitted}


def verify(handle, plan: dict[str, Any], database: str = DATABASE) -> dict[str, Any]:
    """Read each planned document back and recompute its digest; no write, no repair."""
    rows = rows_of(plan, database)
    checked = []
    for collection, document in rows:
        stored = handle[database][collection].find_one({"_id": document["_id"]})
        if stored is None:
            raise Refused("game-document-absent", document["_id"], f"not in {database}.{collection}")
        if stored.get("state") != STATE_ADMITTED:
            raise Refused("game-document-state", document["_id"], f"state {stored.get('state')}")
        if not stored.get("axis_receipt"):
            raise Refused("game-document-receipt", document["_id"], "no axis receipt on the document")
        if stored.get("plan_digest") != document.get("digest"):
            raise Refused("game-document-plan", document["_id"], "the stored plan digest differs")
        if digest(stored) != stored.get("digest"):
            raise Refused("game-document-digest", document["_id"], "the stored digest does not recompute")
        checked.append({"collection": collection, "document_id": document["_id"],
                        "digest": stored["digest"], "axis_receipt": stored["axis_receipt"]})
    return {"state": "held", "database": database, "documents": len(checked), "checked": checked}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="impl.game.admission")
    parser.add_argument("command", choices=("admit", "verify", "indexes"))
    parser.add_argument("--uri-file", required=True)
    parser.add_argument("--plan")
    parser.add_argument("--axis", default="http://127.0.0.1:8787")
    parser.add_argument("--driver", default="game-learning-driver")
    parser.add_argument("--database", default=DATABASE)
    args = parser.parse_args(argv)
    uri = Path(args.uri_file).read_text(encoding="utf-8").strip()
    try:
        handle = mongo_client(uri)
        if args.command == "indexes":
            print(json.dumps({"state": "held", "database": args.database,
                              "indexes": ensure_indexes(handle, args.database)}, sort_keys=True))
            return 0
        if not args.plan:
            raise Refused("game-argument-missing", args.command, "--plan is required")
        plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
        if args.command == "verify":
            print(json.dumps(verify(handle, plan, args.database), sort_keys=True))
            return 0
        rows = rows_of(plan, args.database)
        ticket_receipt = axis_admit(args.axis, args.driver, rows, args.database)
        check_receipt(ticket_receipt["receipt"], args.driver,
                      manifest_axis_digest(rows, args.database),
                      ticket_receipt["ticket"])
        print(json.dumps(admit_plan(handle, plan, ticket_receipt["receipt"], args.database,
                                    ticket_receipt["ticket"], args.driver), sort_keys=True))
        return 0
    except Refused as refusal:
        print(json.dumps(refusal.as_dict(), sort_keys=True))
        return 1


if __name__ == "__main__":
    sys.exit(main())
