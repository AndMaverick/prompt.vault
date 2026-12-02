import json
import sqlite3
import subprocess
import sys

import pytest

from prompt_vault import PromptVault
from prompt_vault.durable import SCHEMA_VERSION, DurableVault, SchemaError
from prompt_vault.vault import IntegrityError

ROOT = __file__.rsplit("/tests/", 1)[0]


def _v1_db(tmp_path):
    """Build a database with the code as shipped in 09b3151 (schema v1), extracted with git archive."""
    old = tmp_path / "old"
    old.mkdir()
    tar = subprocess.run(["git", "archive", "09b3151", "prompt_vault"], cwd=ROOT, capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(old)], input=tar, check=True)
    path = str(tmp_path / "v1.db")
    code = ("from prompt_vault.durable import DurableVault\n"
            f"v = DurableVault({path!r})\nv.commit('a','one')\nv.commit('a','two')\nv.tag('a','x',1)\nv.commit('b','{{{{> a}}}}')\n")
    subprocess.run([sys.executable, "-c", code], cwd=old, check=True, env={"PYTHONPATH": str(old), "PATH": ""})
    return path


def test_upgrade_from_shipped_v1_schema(tmp_path):
    path = _v1_db(tmp_path)
    raw = sqlite3.connect(path)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 0
    assert [r[1] for r in raw.execute("PRAGMA table_info(events)")] == ["seq", "hash", "body"]
    before = list(raw.execute("SELECT seq, hash, body FROM events ORDER BY seq"))
    raw.close()
    v = DurableVault(path)
    assert v.schema_version == SCHEMA_VERSION == 2
    assert [x.text for x in v.history("a")] == ["one", "two"] and v.get("a", "x").number == 1
    assert v.tamper_check() == [] and v.verify() == []
    raw = sqlite3.connect(path)
    assert list(raw.execute("SELECT seq, hash, body FROM events ORDER BY seq")) == before  # chain bytes untouched
    assert [r[0] for r in raw.execute("SELECT kind FROM events ORDER BY seq")] == ["commit", "commit", "tag", "commit"]
    v.commit("a", "three")
    assert DurableVault(path).get("a").number == 3


def test_old_writer_after_upgrade_is_backfilled(tmp_path):
    path = _v1_db(tmp_path)
    DurableVault(path).close()
    raw = sqlite3.connect(path)
    raw.execute("UPDATE events SET kind=NULL, at=NULL WHERE seq=4")  # what an old writer's INSERT leaves behind
    raw.commit()
    raw.close()
    DurableVault(path)
    assert sqlite3.connect(path).execute("SELECT kind FROM events WHERE seq=4").fetchone()[0] == "commit"


def test_newer_schema_refused_and_failed_migration_rolls_back(tmp_path):
    path = str(tmp_path / "n.db")
    DurableVault(path).close()
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA user_version=99")
    raw.close()
    with pytest.raises(SchemaError):
        DurableVault(path)
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] == 99


def _log():
    m = PromptVault(stages=("dev", "prod"), protected=("prod",))
    m.commit("a", "one")
    m.commit("a", "two", note="n", config={"t": 0.2})
    m.tag("a", "dev", 2)
    m.release("a", "prod", lambda v: True)
    return m


def test_import_preserves_chain_exactly(tmp_path):
    m = _log()
    d = DurableVault(str(tmp_path / "i.db"))
    assert d.import_jsonl(m.to_jsonl(), expected_head=m.head) == m.size
    assert d.head == m.head and d.to_jsonl() == m.to_jsonl() and d.tamper_check() == []
    assert DurableVault(str(tmp_path / "i.db")).get("a", "prod").number == 2
    d.commit("a", "three")  # keeps chaining from the imported head
    assert d.tamper_check() == []


def test_import_rejects_tampering_and_writes_nothing(tmp_path):
    m = _log()
    lines = m.to_jsonl().splitlines()
    cases = {
        "edited": [lines[0], lines[1].replace("one", "ONE")] + lines[2:],
        "reordered": [lines[0], lines[2], lines[1]] + lines[3:],
        "dropped middle": lines[:2] + lines[3:],
        "garbage": lines + ["{nope"],
    }
    for label, bad in cases.items():
        d = DurableVault(str(tmp_path / f"{label.replace(' ', '_')}.db"))
        with pytest.raises(IntegrityError):
            d.import_jsonl("\n".join(bad) + "\n")
        assert d.size == 0, label
    d = DurableVault(str(tmp_path / "trunc.db"))
    with pytest.raises(IntegrityError):
        d.import_jsonl("\n".join(lines[:-1]) + "\n", expected_head=m.head)  # truncation needs the published head
    assert d.size == 0


def test_import_into_non_empty_refused(tmp_path):
    d = DurableVault(str(tmp_path / "x.db"))
    d.commit("a", "x")
    with pytest.raises(ValueError):
        d.import_jsonl(_log().to_jsonl())
    assert d.size == 1 and d.tamper_check() == []


def test_reads_see_other_writers_without_refresh(tmp_path):
    p = str(tmp_path / "r.db")
    a, b = DurableVault(p), DurableVault(p)
    a.commit("p", "one")
    assert b.get("p").text == "one" and b.names() == ["p"] and b.size == 1 and b.head == a.head
    a.commit("p", "two")
    a.tag("p", "t", 1)
    assert [v.text for v in b.history("p")] == ["one", "two"] and b.tags("p")["t"].number == 1
    assert b.render("p") == "two" and len(b.events()) == 3 and b.deploy_log() == []
    json.loads(b.to_jsonl().splitlines()[0])
