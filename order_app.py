import argparse
import logging
import threading
import time

import flask.cli
import requests
from flask import Flask, jsonify, request

flask.cli.show_server_banner = lambda *args, **kwargs: None

app = Flask(__name__)
log = logging.getLogger("ORDER")

orders = {}
next_id = 1
lock = threading.Lock()

CATALOG_URL = "http://127.0.0.1:5001"
REPLICA_URL = "http://127.0.0.1:5002"
PAYMENT_URL = "http://127.0.0.1:5004"
PARTICIPANT_TIMEOUT = 3.0 
PRIMARY_READ_TIMEOUT = 1.0 
REPLICA_READ_TIMEOUT = 2.0


def is_positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def is_positive_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def post(base_url, path, payload):
    try:
        r = requests.post(f"{base_url}{path}", json=payload, timeout=PARTICIPANT_TIMEOUT)
        return r.status_code, r.json()
    except (requests.RequestException, ValueError) as e:
        return None, {"error": f"{e.__class__.__name__}"}


def ask_vote(name, base_url, payload, tx):
    log.info("%s PREPARE -> %s %s", tx, name, payload)
    status, body = post(base_url, "/prepare", payload)
    if status == 200 and body.get("vote") in ("YES", "NO"):
        vote, reason = body["vote"], body.get("reason", "")
    else:
        vote, reason = "NO", f"no valid answer ({body.get('error', status)}); treated as NO"
    log.info("%s %s voted %s (%s)", tx, name, vote, reason)
    return vote, reason


def send_decision(name, base_url, decision, tx):
    path = "/commit" if decision == "COMMIT" else "/abort"
    log.info("%s %s -> %s", tx, decision, name)
    status, body = post(base_url, path, {"transaction_id": tx})
    if status != 200:
        log.error("%s %s could not be delivered to %s (%s); not retried in this lab", tx, decision, name, body)
        return False
    return True


@app.route("/orders", methods=["POST"])
def create_order():
    global next_id

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    product_id = data.get("product_id")
    user_id = data.get("user_id", 1)
    quantity = data.get("quantity")
    amount = data.get("amount")
    decision_delay = data.get("decision_delay", 0)

    if not is_positive_int(product_id):
        return jsonify({"error": "Field 'product_id' is required and must be a positive integer"}), 400
    if not is_positive_int(user_id):
        return jsonify({"error": "Field 'user_id' must be a positive integer"}), 400
    if not is_positive_int(quantity):
        return jsonify({"error": "Field 'quantity' is required and must be a positive integer"}), 400
    if not is_positive_number(amount):
        return jsonify({"error": "Field 'amount' is required and must be a number greater than 0"}), 400
    if not isinstance(decision_delay, (int, float)) or isinstance(decision_delay, bool) \
            or not 0 <= decision_delay <= 30:
        return jsonify({"error": "Field 'decision_delay' must be a number between 0 and 30"}), 400

    with lock:
        order_id = next_id
        next_id += 1
        tx = f"tx{order_id}"
        order = {"order_id": order_id, "transaction_id": tx, "product_id": product_id, "user_id": user_id,
                 "quantity": quantity, "amount": amount, "status": "NEW"}
        orders[order_id] = order
    log.info("%s order %s created with status NEW (product=%s quantity=%s user=%s amount=%s)",
             tx, order_id, product_id, quantity, user_id, amount)

    log.info("%s PHASE 1: PREPARE", tx)
    catalog_vote, catalog_reason = ask_vote(
        "Catalog", CATALOG_URL, {"transaction_id": tx, "product_id": product_id, "quantity": quantity}, tx)
    payment_vote, payment_reason = ask_vote(
        "Payment", PAYMENT_URL, {"transaction_id": tx, "user_id": user_id, "amount": amount}, tx)

    if decision_delay:
        log.info("%s pausing %ss before the decision (look at the reservations now)", tx, decision_delay)
        time.sleep(decision_delay)

    decision = "COMMIT" if (catalog_vote == "YES" and payment_vote == "YES") else "ABORT"
    log.info("%s PHASE 2: DECISION = %s (Catalog %s, Payment %s)", tx, decision, catalog_vote, payment_vote)
    delivered = [send_decision("Catalog", CATALOG_URL, decision, tx),
                 send_decision("Payment", PAYMENT_URL, decision, tx)]

    order["status"] = "COMMITTED" if decision == "COMMIT" else "ABORTED"
    order["decision"] = decision
    order["votes"] = {"catalog": {"vote": catalog_vote, "reason": catalog_reason},
                      "payment": {"vote": payment_vote, "reason": payment_reason}}
    order["decision_delivered_to_all"] = all(delivered)
    log.info("%s order %s status: NEW -> %s", tx, order_id, order["status"])

    return jsonify(order), (201 if decision == "COMMIT" else 409)


@app.route("/orders/<int:order_id>", methods=["GET"])
def get_order(order_id):
    order = orders.get(order_id)
    if order is None:
        return jsonify({"error": f"Order with id {order_id} not found"}), 404
    return jsonify(order), 200


@app.route("/products/<int:product_id>", methods=["GET"])
def read_product(product_id):
    """Read from the primary first; if it does not answer, retry from the replica (Lab 5)."""
    source, primary_error = "primary", None
    try:
        resp = requests.get(f"{CATALOG_URL}/products/{product_id}", timeout=PRIMARY_READ_TIMEOUT)
        if resp.status_code >= 500:
            primary_error = f"primary returned HTTP {resp.status_code}"
    except requests.exceptions.Timeout:
        primary_error = f"timeout after {PRIMARY_READ_TIMEOUT}s (the primary may be stopped, overloaded or slow)"
    except requests.exceptions.RequestException:
        primary_error = "connection refused"

    if primary_error:
        log.warning("PRIMARY READ FAILED (%s) -> retrying from the REPLICA", primary_error)
        source = "replica"
        try:
            resp = requests.get(f"{REPLICA_URL}/products/{product_id}", timeout=REPLICA_READ_TIMEOUT)
        except requests.exceptions.RequestException:
            return jsonify({"error": "Both catalogue services are unavailable.",
                            "primary_error": primary_error}), 503

    if resp.status_code != 200:
        return jsonify({"error": f"Catalog {source} answered HTTP {resp.status_code}"}), resp.status_code
    product = resp.json()
    log.info("READ product %s from %s: stock=%s version=%s", product_id, source.upper(),
             product["stock"], product["version"])
    return jsonify({"product": product, "catalog_source": source,
                    "catalog_version": product["version"], "primary_error": primary_error}), 200


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "role": "order-coordinator"}), 200


@app.errorhandler(404)
def handle_404(e):
    return jsonify({"error": "Resource not found"}), 404


@app.errorhandler(405)
def handle_405(e):
    return jsonify({"error": "Method not allowed for this endpoint"}), 405


@app.errorhandler(500)
def handle_500(e):
    return jsonify({"error": "Internal server error"}), 500


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Order Service (2PC coordinator)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5003)
    parser.add_argument("--catalog-url", default=CATALOG_URL)
    parser.add_argument("--replica-url", default=REPLICA_URL)
    parser.add_argument("--payment-url", default=PAYMENT_URL)
    args = parser.parse_args()
    CATALOG_URL = args.catalog_url.rstrip("/")
    REPLICA_URL = args.replica_url.rstrip("/")
    PAYMENT_URL = args.payment_url.rstrip("/")
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s.%(msecs)03d [%(name)s] %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    log.info("Order Service (coordinator) on port %s: Catalog Primary %s, Payment %s (replica %s for fallback reads)",
             args.port, CATALOG_URL, PAYMENT_URL, REPLICA_URL)
    app.run(host=args.host, port=args.port, debug=False, threaded=True)