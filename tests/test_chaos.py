"""Chaos experiments: random faults while buyers are checking out.

The other experiments inject one fault at a time into a quiet system. These run
real load (buyers placing orders and retrying the way the apps do) while faults
come and go on a seeded random schedule, a database restart, and an API process
killed mid-checkout. Each experiment states the steady state it expects, and
checks it in the database afterwards:

* **Nobody is told "failed" for an order that went through**, and nobody is told
  "placed" for one that didn't: what each buyer saw matches the database.
* **No purchase becomes two orders**: every retry carries the same
  Idempotency-Key (api-performance-lab docs/idempotency.md).
* **No seat is sold twice, no order is empty, no seat is sold without an order.**
* **The system comes back by itself**: once the faults stop, a fresh order
  succeeds within seconds, and no buyer is left stuck.

CHAOS_SEED fixes the fault schedule (default: the date), so a failing run can be
replayed. The schedule and outcomes go into results/evidence.md.
"""

from __future__ import annotations

import os
import random
import shlex
import subprocess
import threading
import time
import uuid
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx
import psycopg
import pytest

from tests.conftest import wait_until_serving

pytestmark = pytest.mark.usefixtures("healthy_stack")

# What a client may retry with the same key: the outcome is unknown, or the API
# said to come back. A 409 "still being placed" means an earlier try is running.
RETRYABLE = {502, 503, 504}
TRIES = 12


@dataclass
class Purchase:
    """One buyer buying one seat, retried with one Idempotency-Key until settled."""

    buyer: str
    seat: int
    key: str = field(default_factory=lambda: uuid.uuid4().hex)
    order_ids: set[int] = field(default_factory=set)
    outcome: str = "unsettled"  # placed | refused | unsettled
    attempts: Counter[str] = field(default_factory=Counter)


def buy(client: httpx.Client, p: Purchase) -> None:
    """Place the order the way a careful app does: retry the unknowns, same key."""
    for _ in range(TRIES):
        try:
            r = client.post(
                "/orders",
                headers={"X-API-Key": p.buyer, "Idempotency-Key": p.key},
                json={"seat_ids": [p.seat]},
                timeout=8,
            )
        except httpx.HTTPError as e:
            p.attempts[type(e).__name__] += 1  # lost: it may or may not have gone through
            time.sleep(0.3)
            continue
        still_placing = r.status_code == 409 and "still being placed" in r.text
        p.attempts["409 still being placed" if still_placing else str(r.status_code)] += 1
        if r.status_code == 201:
            p.order_ids.add(r.json()["id"])
            p.outcome = "placed"
            return
        if r.status_code in RETRYABLE or (r.status_code == 409 and "still being placed" in r.text):
            time.sleep(float(r.headers.get("Retry-After", "0.5")))
            continue
        p.outcome = "refused"  # a real answer: the seat is taken, the card declined...
        p.attempts[f"refused: {r.text[:80]}"] += 1
        return


def check_steady_state(database_url: str, event_id: int, purchases: list[Purchase]) -> dict:
    """What every buyer saw, against what the database holds."""
    with psycopg.connect(database_url) as conn:
        rows = conn.execute(
            "SELECT o.id, s.id FROM orders o "
            "JOIN order_items oi ON oi.order_id = o.id "
            "JOIN seats s ON s.id = oi.seat_id WHERE s.event_id = %s",
            (event_id,),
        ).fetchall()
        sold = conn.execute(
            "SELECT count(*) FROM seats WHERE event_id = %s AND status = 'sold'", (event_id,)
        ).fetchone()
        empty = conn.execute(
            "SELECT count(*) FROM orders o WHERE NOT EXISTS "
            "(SELECT 1 FROM order_items oi WHERE oi.order_id = o.id)"
        ).fetchone()
    orders_by_seat: dict[int, set[int]] = {}
    for order_id, seat in rows:
        orders_by_seat.setdefault(seat, set()).add(order_id)

    problems = []
    for p in purchases:
        in_db = orders_by_seat.get(p.seat, set())
        if len(p.order_ids) > 1:
            problems.append(f"{p.buyer} seat {p.seat}: told about {len(p.order_ids)} orders")
        if p.outcome == "placed" and p.order_ids != in_db:
            problems.append(f"{p.buyer} seat {p.seat}: told {p.order_ids}, database has {in_db}")
        if p.outcome != "placed" and in_db:
            problems.append(f"{p.buyer} seat {p.seat}: told {p.outcome}, but order {in_db} exists")
    double = [seat for seat, ids in orders_by_seat.items() if len(ids) > 1]
    assert sold is not None and empty is not None
    if double:
        problems.append(f"seats in more than one order: {double}")
    if sold[0] != len(orders_by_seat):
        problems.append(f"{sold[0]} seats sold, {len(orders_by_seat)} in orders")
    if empty[0]:
        problems.append(f"{empty[0]} orders with no seats")
    return {
        "problems": problems,
        "outcomes": Counter(p.outcome for p in purchases),
        "attempts": sum((p.attempts for p in purchases), Counter()),
    }


def evidence(title: str, lines: list[str]) -> None:
    path = Path("results/evidence.md")
    path.parent.mkdir(exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(f"\n### Chaos: {title}\n\n" + "\n".join(f"- {line}" for line in lines) + "\n")


@pytest.fixture
def through_proxy() -> Iterator[httpx.Client]:
    """Buyers reach the API through the api proxy, so faults can hit their connections."""
    url = os.environ.get("API_PROXY_URL", "http://127.0.0.1:18000")
    with httpx.Client(base_url=url) as client:
        yield client


def first_buyers(n: int, start: int) -> list[str]:
    """Seeded buyers (CI seeds key-user-1 to key-user-200), a range per experiment."""
    assert start >= 1 and start + n - 1 <= 200, "only key-user-1 to key-user-200 exist"
    return [f"key-user-{i}" for i in range(start, start + n)]


# A claim on an Idempotency-Key with no order is taken over once it's 30 s old
# (RL-05, api-performance-lab#68): a buyer left by a dead request has to be able
# to finish within a minute of the faults stopping.
SETTLE_WITHIN = 60.0


def settle(client: httpx.Client, purchases: list[Purchase]) -> None:
    """After the faults: every unsettled purchase keeps trying with its key, as an app would."""
    deadline = time.monotonic() + SETTLE_WITHIN
    while time.monotonic() < deadline:
        waiting = [p for p in purchases if p.outcome == "unsettled"]
        if not waiting:
            return
        for p in waiting:
            buy(client, p)
        time.sleep(2)


def arrive_over(client: httpx.Client, p: Purchase, seconds: float) -> None:
    """Buyers arrive spread over a few seconds, so a fault at 1-3 s meets orders in flight."""
    time.sleep(random.uniform(0, seconds))  # noqa: S311 - arrival times, not a secret
    buy(client, p)


# --- 1. Random faults under load -----------------------------------------------

FAULTS = [
    ("database 400 ms slower", lambda t: t.toxic("db", "latency", latency=400, jitter=200)),
    ("database connections reset", lambda t: t.toxic("db", "reset_peer", stream="upstream", timeout=0)),
    ("database unreachable", lambda t: t.disable("db")),
    ("buyers' answers cut off", lambda t: t.toxic("api", "reset_peer", stream="downstream", timeout=0)),
    ("buyers' connections stall", lambda t: t.toxic("api", "timeout", stream="downstream", timeout=3000)),
    ("buyers on a slow link", lambda t: t.toxic("api", "latency", latency=1500, jitter=500)),
]


def test_random_faults_under_load_never_double_charge_or_lie(
    toxi, api: httpx.Client, through_proxy: httpx.Client, database_url: str, new_event
) -> None:
    seed = int(os.environ.get("CHAOS_SEED", datetime.now(UTC).strftime("%Y%m%d")))
    rng = random.Random(seed)  # noqa: S311 - a replayable fault schedule, not a secret
    event_id, seats = new_event(80)
    purchases = [Purchase(b, s) for b, s in zip(first_buyers(80, 101), seats, strict=True)]
    pace = random.Random(seed + 1)  # noqa: S311 - buyers arrive over time

    schedule: list[str] = []
    stop = threading.Event()

    def chaos() -> None:
        while not stop.is_set():
            name, inject = rng.choice(FAULTS)
            hold = rng.uniform(1.0, 3.0)
            schedule.append(f"{name} for {hold:.1f} s")
            inject(toxi)
            stop.wait(hold)
            toxi.reset()
            stop.wait(rng.uniform(0.5, 1.5))  # a breath between faults

    monkey = threading.Thread(target=chaos, daemon=True)
    monkey.start()
    started = time.monotonic()

    def arrive_and_buy(p: Purchase) -> None:
        time.sleep(pace.uniform(0.2, 0.8))
        buy(through_proxy, p)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(arrive_and_buy, purchases))
    stop.set()
    monkey.join(10)
    toxi.reset()
    recovered_in = wait_until_serving(api)
    settle(through_proxy, purchases)

    state = check_steady_state(database_url, event_id, purchases)
    evidence(
        "random faults under load",
        [
            f"seed {seed}; {len(schedule)} faults in {time.monotonic() - started:.0f} s: "
            + "; ".join(schedule),
            f"outcomes: {dict(state['outcomes'])}",
            f"every attempt: {dict(state['attempts'])}",
            f"recovered {recovered_in:.1f} s after the last fault",
            f"steady state: {'held' if not state['problems'] else state['problems']}",
        ],
    )
    assert len(schedule) >= 3, f"control: only {len(schedule)} faults were injected"
    assert not state["problems"], state["problems"]
    stuck = [p for p in purchases if p.outcome == "unsettled"]
    assert not stuck, f"RL-05: {len(stuck)} buyers left stuck: {stuck[0].attempts}"
    # Every seat is free to its one buyer: once the faults stop, all should be placed.
    assert state["outcomes"]["placed"] == len(purchases), dict(state["outcomes"])


# --- 2. The database restarts mid-load -------------------------------------------


def _docker(*args: str) -> None:
    # CI's own Postgres container, named by CI: no outside input.
    subprocess.run(["docker", *args], check=True, capture_output=True, timeout=120)  # noqa: S603, S607


@pytest.mark.skipif(not os.environ.get("PG_CONTAINER"), reason="needs PG_CONTAINER (CI sets it)")
def test_a_database_restart_mid_load_loses_nothing(
    toxi, api: httpx.Client, through_proxy: httpx.Client, database_url: str, new_event
) -> None:
    event_id, seats = new_event(30)
    purchases = [Purchase(b, s) for b, s in zip(first_buyers(30, 1), seats, strict=True)]

    restarted: list[str] = []

    def restart_soon() -> None:
        time.sleep(2.0)
        # Slow the database first, so orders are mid-transaction when it goes.
        toxi.toxic("db", "latency", latency=1500)
        time.sleep(1.0)
        try:
            _docker("restart", "--time", "2", os.environ["PG_CONTAINER"])
            restarted.append("ok")
        except Exception as e:  # noqa: BLE001 - reported below, a thread can't fail the test
            restarted.append(f"{type(e).__name__}: {getattr(e, 'stderr', b'')!r} {e}")
        finally:
            toxi.reset()

    restarter = threading.Thread(target=restart_soon)
    restarter.start()
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(lambda p: arrive_over(through_proxy, p, 6.0), purchases))
    restarter.join()
    assert restarted == ["ok"], f"control: Postgres wasn't restarted: {restarted}"
    recovered_in = wait_until_serving(api, within=60)
    settle(through_proxy, purchases)

    state = check_steady_state(database_url, event_id, purchases)
    evidence(
        "Postgres restarted mid-load",
        [
            f"outcomes: {dict(state['outcomes'])}",
            f"every attempt: {dict(state['attempts'])}",
            f"the API served again {recovered_in:.1f} s after the restart finished",
            f"steady state: {'held' if not state['problems'] else state['problems']}",
        ],
    )
    assert not state["problems"], state["problems"]
    assert state["outcomes"]["placed"] == len(purchases), dict(state["outcomes"])
    assert any(p.attempts.total() > 1 for p in purchases), "control: the restart didn't touch any order"


# --- 3. The API process is killed mid-checkout -----------------------------------


@pytest.mark.skipif(not os.environ.get("API_RESTART_CMD"), reason="needs API_RESTART_CMD (CI sets it)")
def test_an_api_killed_mid_checkout_leaves_no_buyer_stuck(
    toxi, api: httpx.Client, through_proxy: httpx.Client, database_url: str, new_event
) -> None:
    """SIGKILL, not a clean shutdown: requests in flight die with the process.

    The ones that had claimed their Idempotency-Key but not finished leave that
    claim behind. Once the API is back, retrying with the same key must place
    the order (or return it), not answer "still being placed" forever.
    """
    event_id, seats = new_event(30)
    purchases = [Purchase(b, s) for b, s in zip(first_buyers(30, 31), seats, strict=True)]

    def kill_soon() -> None:
        time.sleep(2.0)
        # Slow the database first, so orders are mid-checkout (key claimed, seat
        # locked, not committed) when the process dies, not between requests.
        toxi.toxic("db", "latency", latency=1500)
        time.sleep(1.0)
        # The command comes from the CI workflow, never from a request.
        restart = shlex.split(os.environ["API_RESTART_CMD"])
        process = subprocess.Popen(restart)  # noqa: S603
        # The kill happens at once; lift the latency before the API starts up
        # again, so its startup isn't what's being slowed.
        time.sleep(0.8)
        toxi.reset()
        killed.append(process.wait(timeout=90))

    killed: list[int] = []
    killer = threading.Thread(target=kill_soon)
    killer.start()
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(lambda p: arrive_over(through_proxy, p, 6.0), purchases))
    killer.join()
    assert killed == [0], f"control: the kill and restart script failed: {killed}"
    wait_until_serving(api, within=60)
    settle(through_proxy, purchases)

    state = check_steady_state(database_url, event_id, purchases)
    stuck = [p for p in purchases if p.outcome == "unsettled"]
    evidence(
        "API process killed mid-checkout",
        [
            f"outcomes: {dict(state['outcomes'])}",
            f"every attempt: {dict(state['attempts'])}",
            f"left stuck after retrying: {len(stuck)}",
            f"steady state: {'held' if not state['problems'] else state['problems']}",
        ],
    )
    assert not state["problems"], state["problems"]
    assert not stuck, f"RL-05: {len(stuck)} buyers still can't place their order: {stuck[0].attempts}"
    assert any(p.attempts.total() > 1 for p in purchases), "control: the kill didn't touch any order"
    assert state["outcomes"]["placed"] == len(purchases), dict(state["outcomes"])
