"""Exit tests for Axis-guarded game-learning admission.

Run: python tests/game/run_cases.py — prints one line per case and a final count, exit 1 if any
case fails. The Axis is a fake that returns the receipt the admission contract requires, and the
store is an in-memory handle, so these cases prove the guards rather than a live deployment.

What they do not prove: that a real Axis issued a ticket, that mongod on the Debian host holds the
indexes, or that an episode came from a real match. Those are the admission run's own evidence.
"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from impl.game import admission as adm  # noqa: E402
from impl.game import worker as w  # noqa: E402
from impl.packages.identity import Refused  # noqa: E402

CREATED = "2026-11-29T00:00:00+00:00"
ZERO = "blake3:" + "0" * 64
DRIVER = "test-game-driver"
TICKET = {"id": "test:ticket:1", "action": adm.AXIS_ACTION, "driver": DRIVER, "scope": "device"}
CASES: list = []


def case(function):
    CASES.append(function)
    return function


def refused(code: str, call, *arguments, **keywords) -> None:
    try:
        call(*arguments, **keywords)
    except Refused as error:
        assert error.refusal == code, f"refused {error.refusal}, expected {code}"
        assert error.subject, "a refusal must carry a subject"
        assert error.reason, "a refusal must carry a reason"
        return
    raise AssertionError(f"expected refusal {code}, got a value")


class FakeCollection:
    def __init__(self):
        self.documents: dict = {}
        self.indexes: list = []

    def create_index(self, keys, name=None, **options):
        self.indexes.append((name, tuple(keys), options))
        return name

    def find_one(self, query):
        return self.documents.get(query.get("_id"))

    def insert_one(self, document):
        if document["_id"] in self.documents:
            raise RuntimeError("duplicate key")
        self.documents[document["_id"]] = copy.deepcopy(document)

    def count_documents(self, query):
        return len(self.documents)

    def index_information(self):
        return {"_id_": {}} if not self.indexes else {row[0]: {} for row in self.indexes}


class FakeDatabase:
    def __init__(self):
        self.collections: dict = {}

    def __getitem__(self, name):
        return self.collections.setdefault(name, FakeCollection())


class FakeHandle:
    def __init__(self):
        self.databases: dict = {}

    def __getitem__(self, name):
        return self.databases.setdefault(name, FakeDatabase())


def planned(collection: str, identifier: str, **fields) -> dict:
    document = {
        "_id": identifier, "schema": adm.SCHEMAS[collection], "created_at": CREATED,
        "axis_receipt": None, "state": adm.STATE_PLANNED, **fields,
        "mongo": {"database": adm.DATABASE, "collection": collection, "document_id": identifier},
    }
    document["digest"] = adm.digest(document)
    document["mongo"]["digest"] = document["digest"]
    return document


def episode(identifier: str = "ep-1") -> dict:
    return planned(
        "game_episodes", identifier, episode_id=identifier, resident_id="resident-1",
        body_id="body-1", game="fixture-game", started_at=CREATED, ended_at=CREATED,
        observation={"source": "fixture", "digest": ZERO, "reference": "fixture/observation"},
        decisions=[
            {"instrument": "laya", "question_id": "q", "answer": "advance", "confidence": 0.7,
             "model": "fixture-laya"},
            {"instrument": "von", "question_id": "q", "answer": "advance", "confidence": 0.6,
             "model": "fixture-von"},
        ],
        ticket={"id": "axis:ticket:1", "driver": DRIVER, "capability": adm.AXIS_ACTION,
                "scope": "device"},
        action={"verb": "advance", "receipt": "fixture/cua"},
        postcondition={"source": "readback", "digest": ZERO, "passed": True,
                       "evidence_ref": "fixture/postcondition"},
        measurement={"metric": "task_success", "before": {}, "after": {}, "delta": {}},
        learning={"lesson_id": "lesson-1", "update": "keep", "applied": False,
                  "evidence_ref": "fixture/lesson"},
    )


def rows() -> list:
    return [
        ("game_episodes", episode()),
        ("game_measurements", planned(
            "game_measurements", "ep-1:task_success", episode_id="ep-1", resident_id="resident-1",
            game="fixture-game", metric="task_success", instrument=None, value=1.0, sample=1,
            recorded_at=CREATED, evidence_ref="fixture/postcondition")),
        ("game_lessons", planned(
            "game_lessons", "lesson-1", lesson_id="lesson-1", episode_id="ep-1",
            resident_id="resident-1", update="keep", applied=False,
            evidence_ref="fixture/lesson")),
    ]


def plan(items: list | None = None) -> dict:
    items = items if items is not None else rows()
    documents = [document for _, document in items]
    return {
        "schema": "civilian-restore.game-learning-plan/1", "state": adm.STATE_PLANNED,
        "episodes": [d for c, d in items if c == "game_episodes"],
        "measurements": [d for c, d in items if c == "game_measurements"],
        "lessons": [d for c, d in items if c == "game_lessons"],
        "plan_digest": adm.manifest_digest(items), "documents": len(documents),
    }


def receipt(items: list | None = None, **changes) -> dict:
    items = items if items is not None else rows()
    value = adm.manifest_axis_digest(items)
    document = {
        "schema": adm.RECEIPT_SCHEMA, "at": CREATED, "ticket": TICKET["id"], "driver": DRIVER,
        "action": adm.AXIS_ACTION, "scope": "device", "presenter": DRIVER, "digest": value,
        "digestState": "read", "recomputed": value, "expected": None, "observed": None,
    }
    document.update(changes)
    return document


@case
def digest_binds_content_not_transport():
    document = episode()
    original = adm.digest(document)
    changed = copy.deepcopy(document)
    changed["mongo"]["digest"] = "blake3:" + "1" * 64
    assert adm.digest(changed) == original
    changed = copy.deepcopy(document)
    changed["measurement"]["delta"] = {"score": 1}
    assert adm.digest(changed) != original


@case
def indexes_match_the_contract():
    handle = FakeHandle()
    names = adm.ensure_indexes(handle)
    assert len(names) == 5, names
    assert "game_episodes.ticket_id" in names
    tickets = [row for row in handle[adm.DATABASE]["game_episodes"].indexes
               if row[0] == "ticket_id"]
    assert tickets and tickets[0][2].get("unique") is True
    assert tuple(tickets[0][1]) == (("ticket.id", 1),)


@case
def wrong_collection_is_refused():
    document = episode()
    document["mongo"]["collection"] = "packages"
    assert "mongo-collection" in adm.problems(document, "game_episodes")


@case
def prestamped_receipt_is_refused():
    document = episode()
    document["axis_receipt"] = "blake3:" + "1" * 64
    assert "axis_receipt-prestamped" in adm.problems(document, "game_episodes")


@case
def plan_digest_mismatch_is_refused():
    answer = plan()
    answer["plan_digest"] = "blake3:" + "1" * 64
    refused("game-plan-digest", adm.admit_plan, FakeHandle(), answer, receipt(), driver=DRIVER)


@case
def duplicate_identity_in_a_plan_is_refused():
    items = rows()
    items.append(("game_measurements", items[1][1]))
    refused("game-plan-duplicate", adm.rows_of, plan(items))


@case
def receipt_must_be_read_by_the_axis():
    refused("game-receipt-unread", adm.admit_plan, FakeHandle(), plan(),
            receipt(digestState="absent", recomputed=""), driver=DRIVER)


@case
def receipt_must_name_the_manifest():
    refused("game-receipt-digest", adm.admit_plan, FakeHandle(), plan(),
            receipt(digest="sha256:" + "0" * 64), driver=DRIVER)


@case
def admission_stamps_the_receipt_and_reads_back():
    handle = FakeHandle()
    answer = adm.admit_plan(handle, plan(), receipt(), driver=DRIVER, ticket=TICKET)
    assert answer["state"] == "admitted" and answer["documents"] == 3
    stored = handle[adm.DATABASE]["game_episodes"].documents["ep-1"]
    assert stored["state"] == adm.STATE_ADMITTED
    assert stored["axis_receipt"] == answer["axis_receipt"]
    assert stored["plan_digest"] == episode()["digest"]
    assert adm.digest(stored) == stored["digest"]
    again = adm.admit_plan(handle, plan(), receipt(), driver=DRIVER, ticket=TICKET)
    assert all(row["duplicate"] for row in again["admitted"])
    assert adm.verify(handle, plan())["state"] == "held"


@case
def tampered_document_is_refused_on_readback():
    handle = FakeHandle()
    adm.admit_plan(handle, plan(), receipt(), driver=DRIVER, ticket=TICKET)
    handle[adm.DATABASE]["game_episodes"].documents["ep-1"]["measurement"]["delta"] = {"score": 9}
    refused("game-document-digest", adm.verify, handle, plan())


@case
def other_bytes_under_one_identity_are_refused():
    handle = FakeHandle()
    adm.admit_plan(handle, plan(), receipt(), driver=DRIVER, ticket=TICKET)
    items = rows()
    changed = copy.deepcopy(items[1][1])
    changed["value"] = 0.0
    changed["digest"] = adm.digest(changed)
    changed["mongo"]["digest"] = changed["digest"]
    items[1] = ("game_measurements", changed)
    refused("game-document-digest", adm.admit_plan, handle, plan(items), receipt(items),
            driver=DRIVER, ticket=TICKET)


@case
def index_creation_is_idempotent():
    handle = FakeHandle()
    adm.ensure_indexes(handle)
    adm.ensure_indexes(handle)
    assert len(handle[adm.DATABASE]["game_episodes"].indexes) == 6


@case
def heartbeat_is_a_digested_document():
    document = w.heartbeat_document(FakeHandle(), adm.DATABASE, 2, 1)
    assert document["schema"] == w.HEARTBEAT_SCHEMA
    assert adm.digest(document) == document["digest"]
    assert set(document["mongo"]["counts"]) == set(adm.COLLECTIONS)
    assert document["worker"]["self_attested"] is True


@case
def status_carries_no_path_or_credential():
    document = w.heartbeat_document(FakeHandle(), adm.DATABASE, 0, 0)
    stored = dict(document, axis_receipt="sha256:" + "a" * 64)
    status = w.status_document(stored, 0, 0)
    text = json.dumps(status)
    assert status["state"] == "held" and status["axis_receipt"].startswith("sha256:")
    assert "mongodb://" not in text and "C:/" not in text


@case
def status_write_replaces_atomically():
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "status.json"
        w.write_status(path, {"schema": w.STATUS_SCHEMA, "state": "held"})
        w.write_status(path, {"schema": w.STATUS_SCHEMA, "state": "refused", "refusal": "x"})
        assert json.loads(path.read_text(encoding="utf-8"))["state"] == "refused"
        assert not (Path(folder) / "status.json.tmp").exists()


def main() -> int:
    failures = 0
    for function in CASES:
        try:
            function()
        except Exception:  # noqa: BLE001 - a failing case is reported, never swallowed
            failures += 1
            detail = traceback.format_exc(limit=1).strip().splitlines()[-1]
            print(f"FAIL {function.__name__}: {detail}")
        else:
            print(f"ok   {function.__name__}")
    print(f"\n{len(CASES)} cases, {failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
