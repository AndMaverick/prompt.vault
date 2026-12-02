import os
import pathlib
import random
import signal
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from prompt_vault import PromptVault
from prompt_vault.durable import ConflictError, DurableVault
from prompt_vault.vault import IntegrityError


def test_persists_and_reopens(tmp_path):
    p = str(tmp_path / "v.db")
    v = DurableVault(p)
    v.commit("a", "one")
    v.commit("a", "two")
    v.tag("a", "x", 1)
    v.close()
    w = DurableVault(p)
    assert [x.text for x in w.history("a")] == ["one", "two"] and w.get("a", "x").number == 1
    assert w.verify() == [] and w.tamper_check() == []


def test_expected_detects_stale_writer(tmp_path):
    p = str(tmp_path / "v.db")
    a, b = DurableVault(p), DurableVault(p)
    a.commit("p", "base", expected=0)
    b.refresh()
    a.commit("p", "from a", expected=1)
    with pytest.raises(ConflictError):
        b.commit("p", "from b", expected=1)  # b has not seen v2 locally, the check still uses the durable truth
    assert b.get("p").text == "from a" and b.size == a.size


def test_threads_race_one_winner_per_slot(tmp_path):
    p = str(tmp_path / "v.db")
    DurableVault(p).close()
    wins, losses = [], []
    barrier = threading.Barrier(8)

    def worker(i):
        v = DurableVault(p)
        barrier.wait()
        for _ in range(10):
            v.refresh()
            n = len(v._versions.get("p", []))
            try:
                v.commit("p", f"w{i} after {n}", expected=n)
                wins.append((i, n + 1))
            except ConflictError:
                losses.append(i)

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    v = DurableVault(p)
    nums = sorted(n for _, n in wins)
    assert nums == list(range(1, len(nums) + 1))  # no two writers got the same version number, none skipped
    assert len(v.history("p")) == len(wins) and v.verify() == [] and v.tamper_check() == []
    assert losses  # the race was real


def test_unconditional_writers_never_corrupt_the_chain(tmp_path):
    p = str(tmp_path / "v.db")
    DurableVault(p).close()

    def worker(i):
        v = DurableVault(p)
        for k in range(15):
            v.commit(f"n{i % 3}", f"{i}-{k}")

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    v = DurableVault(p)
    assert sum(len(v.history(n)) for n in v.names()) == 90 and v.tamper_check() == [] and v.size == 90


@pytest.mark.parametrize("stage", ["before_insert", "after_insert", "before_commit"])
def test_fault_injection_rolls_back_everything(tmp_path, stage):
    p = str(tmp_path / "v.db")
    DurableVault(p).commit("a", "kept")

    def boom(s):
        if s == stage:
            raise OSError("injected")

    v = DurableVault(p, fault=boom)
    with pytest.raises(OSError):
        v.commit("a", "lost")
    assert v.get("a").text == "kept" and v.size == 1  # memory rebuilt from durable state
    fresh = DurableVault(p)
    assert fresh.get("a").text == "kept" and fresh.tamper_check() == []
    v._fault = None
    v.commit("a", "next")
    assert DurableVault(p).get("a").number == 2


def test_tampered_row_refuses_to_open(tmp_path):
    p = str(tmp_path / "v.db")
    v = DurableVault(p)
    v.commit("a", "secret")
    v.close()
    db = sqlite3.connect(p)
    body, = db.execute("SELECT body FROM events WHERE seq=1").fetchone()
    db.execute("UPDATE events SET body=? WHERE seq=1", (body.replace("secret", "swapped"),))
    db.commit()
    db.close()
    with pytest.raises(IntegrityError):
        DurableVault(p)


def test_deleted_middle_event_detected(tmp_path):
    p = str(tmp_path / "v.db")
    v = DurableVault(p)
    for i in range(4):
        v.commit("a", f"t{i}")
    v.close()
    db = sqlite3.connect(p)
    db.execute("DELETE FROM events WHERE seq=2")
    db.commit()
    db.close()
    with pytest.raises(IntegrityError):
        DurableVault(p)


def test_sigkill_mid_stream_loses_nothing_acknowledged(tmp_path):
    p = str(tmp_path / "v.db")
    ack = str(tmp_path / "ack.txt")
    code = textwrap.dedent(f"""
        import sys
        from prompt_vault.durable import DurableVault
        v = DurableVault({p!r})
        i = 0
        while True:
            v.commit("k", f"text {{i}}")
            open({ack!r} + ".tmp", "w").write(str(i + 1))
            import os
            os.replace({ack!r} + ".tmp", {ack!r})
            i += 1
    """)
    for _ in range(3):
        proc = subprocess.Popen([sys.executable, "-c", code], cwd=os.getcwd())
        for _ in range(200):
            if os.path.exists(ack) and int(pathlib.Path(ack).read_text() or 0) > 5:
                break
            time.sleep(0.05)
        proc.send_signal(signal.SIGKILL)
        proc.wait()
        acked = int(pathlib.Path(ack).read_text())
        v = DurableVault(p)
        assert v.tamper_check() == []
        assert len(v.history("k")) >= acked  # every acknowledged commit survived
        v.close()
        os.unlink(ack)


def test_matches_in_memory_vault_on_random_ops(tmp_path):
    rnd = random.Random(7)
    d, m = DurableVault(str(tmp_path / "v.db"), clock=lambda: __import__("datetime").datetime(2026, 1, 1)), None
    m = PromptVault(clock=lambda: __import__("datetime").datetime(2026, 1, 1))
    for _ in range(80):
        name, text = rnd.choice("abc"), f"t{rnd.randint(0, 5)}"
        d.commit(name, text)
        m.commit(name, text)
        if rnd.random() < 0.3 and m.names():
            n = rnd.choice(m.names())
            d.tag(n, "t", 1)
            m.tag(n, "t", 1)
    assert d.head == m.head and d.to_jsonl() == m.to_jsonl()
