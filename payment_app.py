import json
import os
import subprocess
import sys
import threading
import time

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(HERE, "combined_log.txt")

PRIMARY = "http://127.0.0.1:5001"
REPLICA = "http://127.0.0.1:5002"
ORDER = "http://127.0.0.1:5003"
PAYMENT = "http://127.0.0.1:5004"

open(LOG_PATH, "w").close()
logfile = open(LOG_PATH, "a", buffering=1, encoding="utf-8")
procs = []


def say(text=""):
    print(text, flush=True)
    logfile.write(text + "\n")
    logfile.flush()


def step(text):
    say()
    say(f"[{time.strftime('%H:%M:%S')}] >>> {text}")


def start(script, *args):
    procs.append(subprocess.Popen([sys.executable, "-u", os.path.join(HERE, script), *args],
                                  stdout=logfile, stderr=subprocess.STDOUT, cwd=HERE))


def wait_healthy(base, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        try:
            if requests.get(f"{base}/health", timeout=1).status_code == 200:
                return True
        except requests.RequestException:
            time.sleep(0.2)
    return False


def state():
    c = requests.get(f"{PRIMARY}/products/1", timeout=5).json()
    r = requests.get(f"{REPLICA}/products/1", timeout=5).json()
    p = requests.get(f"{PAYMENT}/accounts/1", timeout=5).json()
    return c, r, p


def show_state(label, c, r, p):
    say(f"    {label}")
    say(f"      Catalog Primary: stock={c['stock']}  reserved={c['reserved']}  available={c['available']}  version={c['version']}")
    say(f"      Catalog Replica: stock={r['stock']}  version={r['version']}")
    say(f"      Payment:         balance={p['balance']}  reserved={p['reserved']}  available={p['available']}")


def scenario(title, payload, pause=3):
    """Reset, create one order with a pause between the phases, and show the state at each point."""
    say("\n" + "=" * 76 + f"\n{title}\n" + "=" * 76)

    step("Reset Catalog Primary, Catalog Replica (stock 10) and Payment (balance 50000)")
    for url in (PRIMARY, REPLICA, PAYMENT):
        requests.post(f"{url}/reset", timeout=5)
    before = state()
    show_state("State BEFORE the order:", *before)

    step(f"Create the order: {json.dumps(payload)}")
    result = {}

    def call():
        r = requests.post(f"{ORDER}/orders", json={**payload, "decision_delay": pause}, timeout=30)
        result["status"], result["body"] = r.status_code, r.json()

    t = threading.Thread(target=call)
    t.start()
    time.sleep(1.2)
    step("PREPARE finished, decision not sent yet. Look at the participants now:")
    between = state()
    show_state("State BETWEEN the phases (reservations exist, final data unchanged):", *between)
    t.join()
    t_done = time.perf_counter()

    o = result["body"]
    step("Order Service answered")
    say(f"    HTTP {result['status']}  transaction_id={o['transaction_id']}")
    say(f"    Catalog vote: {o['votes']['catalog']['vote']}  ({o['votes']['catalog']['reason']})")
    say(f"    Payment vote: {o['votes']['payment']['vote']}  ({o['votes']['payment']['reason']})")
    say(f"    Decision: {o['decision']}   Order status: NEW -> {o['status']}")

    after = state()
    show_state("State right AFTER the decision:", *after)
    return o, before, between, after, t_done


def table(header, rows):
    widths = [max(len(str(r[i])) for r in rows + [header]) for i in range(len(header))]
    line = "  ".join("{:<" + str(w) + "}" for w in widths)
    say(line.format(*header))
    say("  ".join("-" * w for w in widths))
    for r in rows:
        say(line.format(*r))


def main():
    try:
        say("LAB 6 - COMBINED LOG OF THE THREE SCENARIOS (two-phase commit)")
        say("Catalog: product 1, stock 10, price 10000 (Primary 5001 + read-only Replica 5002).")
        say("Payment: user 1, balance 50000. Coordinator: Order Service. One transaction_id per order.")
        say("The Primary is the 2PC participant. The Replica only receives COMMITTED changes (async, 5 s).")

        step("Starting Catalog Replica (5002), Catalog Primary (5001), Payment (5004) and Order Service (5003)")
        start("catalog_replica.py", "--port", "5002")
        start("catalog_primary.py", "--port", "5001", "--replica-url", REPLICA, "--async-delay", "5")
        start("payment_service.py", "--port", "5004")
        start("order_service.py", "--port", "5003", "--catalog-url", PRIMARY, "--replica-url", REPLICA,
              "--payment-url", PAYMENT)
        for name, url in (("Replica", REPLICA), ("Primary", PRIMARY), ("Payment", PAYMENT), ("Order", ORDER)):
            if not wait_healthy(url):
                say(f"ERROR: {name} did not start. Are ports 5001-5004 free?")
                return
        say("    All four services are running.")

        o1, b1, _, a1, t_commit = scenario("EXPERIMENT 1: SUCCESSFUL ORDER  (quantity 2, amount 20000)",
                                           {"product_id": 1, "user_id": 1, "quantity": 2, "amount": 20000})
        step("The COMMIT changed the Primary. Has it reached the Replica yet? (see 'right AFTER' above)")
        say(f"    Replica right after COMMIT: stock={a1[1]['stock']} version={a1[1]['version']}  (stale)")
        step("Wait until the Replica receives the committed change (async replication, 5 s)")
        while True:
            r_now = requests.get(f"{REPLICA}/products/1", timeout=5).json()
            waited = time.perf_counter() - t_commit
            if r_now["version"] >= a1[0]["version"] or waited > 20:
                break
            time.sleep(0.5)
        say(f"    Replica after {waited:.1f} s: stock={r_now['stock']} version={r_now['version']}")
        step("Order Service reads the product (primary first, replica as fallback)")
        rd = requests.get(f"{ORDER}/products/1", timeout=5).json()
        say(f"    catalog_source={rd['catalog_source']}  catalog_version={rd['catalog_version']}  stock={rd['product']['stock']}")

        o2, b2, m2, a2, _ = scenario("EXPERIMENT 2: INSUFFICIENT STOCK  (quantity 20, amount 20000)",
                                     {"product_id": 1, "user_id": 1, "quantity": 20, "amount": 20000})
        o3, b3, m3, a3, _ = scenario("EXPERIMENT 3: INSUFFICIENT BALANCE  (quantity 6, amount 60000)",
                                     {"product_id": 1, "user_id": 1, "quantity": 6, "amount": 60000})
        step("ABORT changes no data, so nothing was replicated (see the Replica lines above: still version 1)")

        say("\n" + "=" * 76 + "\nRESULTS TABLES\n" + "=" * 76)
        say("\nExperiment 1 (transaction " + o1["transaction_id"] + ")")
        table(("Value", "Before", "After COMMIT"), [
            ("Catalog stock", b1[0]["stock"], a1[0]["stock"]),
            ("Payment balance", b1[2]["balance"], a1[2]["balance"]),
            ("Order status", "NEW", o1["status"]),
        ])
        say("\nExperiment 1: the committed change travels to the Replica (async replication)")
        table(("Time", "Catalog Primary", "Catalog Replica"), [
            ("Before the order", f"stock {b1[0]['stock']}, v{b1[0]['version']}", f"stock {b1[1]['stock']}, v{b1[1]['version']}"),
            ("Right after COMMIT", f"stock {a1[0]['stock']}, v{a1[0]['version']}", f"stock {a1[1]['stock']}, v{a1[1]['version']} (stale)"),
            (f"After {waited:.0f} seconds", f"stock {a1[0]['stock']}, v{a1[0]['version']}", f"stock {r_now['stock']}, v{r_now['version']}"),
        ])
        say("\nAll scenarios")
        table(("Scenario", "Tx", "Catalog", "Payment", "Order", "Result"), [
            ("Successful", o1["transaction_id"], o1["votes"]["catalog"]["vote"], o1["votes"]["payment"]["vote"],
             o1["decision"], f"stock {b1[0]['stock']}->{a1[0]['stock']}, balance {b1[2]['balance']}->{a1[2]['balance']}; replica follows after replication"),
            ("No stock", o2["transaction_id"], o2["votes"]["catalog"]["vote"], o2["votes"]["payment"]["vote"],
             o2["decision"], f"data unchanged (stock {a2[0]['stock']}, balance {a2[2]['balance']}); "
                             f"Payment reservation {m2[2]['reserved']} released -> {a2[2]['reserved']}; replica unchanged"),
            ("No money", o3["transaction_id"], o3["votes"]["catalog"]["vote"], o3["votes"]["payment"]["vote"],
             o3["decision"], f"data unchanged (stock {a3[0]['stock']}, balance {a3[2]['balance']}); "
                             f"Catalog reservation {m3[0]['reserved']} released -> {a3[0]['reserved']}; replica unchanged"),
        ])
        say()
        say("Log lines of the four services are mixed into this file in time order.")
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
        for p in procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    main()