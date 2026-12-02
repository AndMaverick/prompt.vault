"""Small benchmark: durable commit throughput, contended commits across threads, cycle search, compile. Prints figures as measured."""
import os
import tempfile
import threading
import time

from prompt_vault import PromptVault
from prompt_vault.compose import compile, find_cycles, graph
from prompt_vault.durable import ConflictError, DurableVault


def main() -> None:
    with tempfile.TemporaryDirectory() as d:
        v = DurableVault(os.path.join(d, "a.db"))
        t = time.perf_counter()
        for i in range(300):
            v.commit("p", f"text {i}")
        dt = time.perf_counter() - t
        print(f"durable commits (synchronous=FULL): {300 / dt:.0f}/s ({dt / 300 * 1000:.2f} ms each)")
        v.close()

        p = os.path.join(d, "b.db")
        DurableVault(p).close()
        wins = [0] * 4
        lost = [0] * 4

        def w(i):
            x = DurableVault(p)
            for _ in range(50):
                x.refresh()
                n = len(x._versions.get("q", []))
                try:
                    x.commit("q", f"{i} {n}", expected=n)
                    wins[i] += 1
                except ConflictError:
                    lost[i] += 1

        ts = [threading.Thread(target=w, args=(i,)) for i in range(4)]
        t = time.perf_counter()
        [x.start() for x in ts]
        [x.join() for x in ts]
        dt = time.perf_counter() - t
        print(f"4 threads, 200 attempts: {sum(wins)} won, {sum(lost)} conflicts, {dt:.2f}s, chain ok={DurableVault(p).tamper_check() == []}")

    m = PromptVault()
    for i in range(2000):
        m.commit(f"n{i}", f"x {{{{> n{i + 1}}}}}" if i < 1999 else "end")
    t = time.perf_counter()
    g = graph(m)
    c = find_cycles(g)
    print(f"graph + cycle search over 2000 chained prompts: {(time.perf_counter() - t) * 1000:.1f} ms, cycles={len(c)}")
    m2 = PromptVault()
    for i in range(30):
        m2.commit(f"n{i}", f"x {{{{> n{i + 1}}}}}" if i < 29 else "end")
    t = time.perf_counter()
    for _ in range(200):
        compile(m2, "n0")
    print(f"compile 30-deep chain: {(time.perf_counter() - t) / 200 * 1000:.2f} ms")


if __name__ == "__main__":
    main()
