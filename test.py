import json
import os
import subprocess
import sys
import threading
import time

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(HERE, "combined_log.txt")

CATALOG = "http://127.0.0.1:5001"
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
    c = requests.get(f"{CATALOG}/products/1", timeout=5).json()
    p = requests.get(f"{PAYMENT}/accounts/1", timeout=5).json()
    return c, p


def show_state(label, c, p):
    say(f"    {label}")
    say(f"      Catalog: stock={c['stock']}  reserved={c['reserved']}  available={c['available']}")
    say(f"      Payment: balance={p['balance']}  reserved={p['reserved']}  available={p['available']}")


def scenario(title, payload, pause=3):
    """Reset, create one order with a pause between the phases, and show the state at each point."""
    say("\n" + "=" * 72 + f"\n{title}\n" + "=" * 72)

    step("Reset Catalog (stock 10) and Payment (balance 50000)")
    requests.post(f"{CATALOG}/reset", timeout=5)
    requests.post(f"{PAYMENT}/reset", timeout=5)
    c0, p0 = state()
    show_state("State BEFORE the order:", c0, p0)

    step(f"Create the order: {json.dumps(payload)}")
    result = {}

    def call():
        r = requests.post(f"{ORDER}/orders", json={**payload, "decision_delay": pause}, timeout=30)
        result["status"], result["body"] = r.status_code, r.json()

    t = threading.Thread(target=call)
    t.start()
    time.sleep(1.2)       # PREPARE is done, the coordinator is pausing before its decision
    step("PREPARE finished, decision not sent yet. Look at the participants now:")
    c1, p1 = state()
    show_state("State BETWEEN the phases (reservations exist, final data unchanged):", c1, p1)
    t.join()

    o = result["body"]
    step("Order Service answered")
    say(f"    HTTP {result['status']}  transaction_id={o['transaction_id']}")
    say(f"    Catalog vote: {o['votes']['catalog']['vote']}  ({o['votes']['catalog']['reason']})")
    say(f"    Payment vote: {o['votes']['payment']['vote']}  ({o['votes']['payment']['reason']})")
    say(f"    Decision: {o['decision']}   Order status: NEW -> {o['status']}")

    c2, p2 = state()
    show_state("State AFTER the decision:", c2, p2)
    return o, (c0, p0), (c1, p1), (c2, p2)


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
        say("Catalog: product 1, stock 10, price 10000.  Payment: user 1, balance 50000.")
        say("Coordinator: Order Service. Each order gets a transaction_id (tx1, tx2, tx3).")

        step("Starting Catalog (5001), Payment (5004) and Order Service (5003)")
        start("catalog_service.py", "--port", "5001")
        start("payment_service.py", "--port", "5004")
        start("order_service.py", "--port", "5003", "--catalog-url", CATALOG, "--payment-url", PAYMENT)
        for name, url in (("Catalog", CATALOG), ("Payment", PAYMENT), ("Order", ORDER)):
            if not wait_healthy(url):
                say(f"ERROR: {name} did not start. Are ports 5001, 5003 and 5004 free?")
                return
        say("    All three services are running.")

        o1, b1, _, a1 = scenario("EXPERIMENT 1: SUCCESSFUL ORDER  (quantity 2, amount 20000)",
                                 {"product_id": 1, "user_id": 1, "quantity": 2, "amount": 20000})
        o2, b2, m2, a2 = scenario("EXPERIMENT 2: INSUFFICIENT STOCK  (quantity 20, amount 20000)",
                                  {"product_id": 1, "user_id": 1, "quantity": 20, "amount": 20000})
        o3, b3, m3, a3 = scenario("EXPERIMENT 3: INSUFFICIENT BALANCE  (quantity 6, amount 60000)",
                                  {"product_id": 1, "user_id": 1, "quantity": 6, "amount": 60000})

        say("\n" + "=" * 72 + "\nRESULTS TABLES\n" + "=" * 72)
        say("\nExperiment 1 (transaction " + o1["transaction_id"] + ")")
        table(("Value", "Before", "After COMMIT"), [
            ("Catalog stock", b1[0]["stock"], a1[0]["stock"]),
            ("Payment balance", b1[1]["balance"], a1[1]["balance"]),
            ("Order status", "NEW", o1["status"]),
        ])
        say("\nAll scenarios")
        table(("Scenario", "Tx", "Catalog", "Payment", "Order", "Result"), [
            ("Successful", o1["transaction_id"], o1["votes"]["catalog"]["vote"], o1["votes"]["payment"]["vote"],
             o1["decision"], f"stock {b1[0]['stock']}->{a1[0]['stock']}, balance {b1[1]['balance']}->{a1[1]['balance']}"),
            ("No stock", o2["transaction_id"], o2["votes"]["catalog"]["vote"], o2["votes"]["payment"]["vote"],
             o2["decision"], f"data unchanged (stock {a2[0]['stock']}, balance {a2[1]['balance']}); "
                             f"Payment reservation {m2[1]['reserved']} released -> {a2[1]['reserved']}"),
            ("No money", o3["transaction_id"], o3["votes"]["catalog"]["vote"], o3["votes"]["payment"]["vote"],
             o3["decision"], f"data unchanged (stock {a3[0]['stock']}, balance {a3[1]['balance']}); "
                             f"Catalog reservation {m3[0]['reserved']} released -> {a3[0]['reserved']}"),
        ])
        say()
        say("Log lines of the three services are mixed into this file in time order.")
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