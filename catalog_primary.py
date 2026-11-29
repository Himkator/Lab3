import argparse
import logging
import threading
import time

import flask.cli
import requests
from flask import Flask, jsonify, request

flask.cli.show_server_banner = lambda *args, **kwargs: None

app = Flask(__name__)
log = logging.getLogger("PRIMARY")

INITIAL_PRODUCT = {"id": 1, "name": "Laptop", "price": 10000, "stock": 10, "version": 1}

products = {1: dict(INITIAL_PRODUCT)}
reservations = {} 
lock = threading.Lock()
EPOCH = 0

REPLICA_URL = "http://127.0.0.1:5002"
REPLICATION_MODE = "async"
ASYNC_DELAY = 5.0 
REPLICA_TIMEOUT = 5.0
RESPONSE_DELAY = 0.0  


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def reserved_for(product_id):
    return sum(r["quantity"] for r in reservations.values() if r["product_id"] == product_id)


def send_to_replica(snapshot, label):
    resp = requests.post(f"{REPLICA_URL}/replicate", json={**snapshot, "transaction_id": label},
                         timeout=REPLICA_TIMEOUT)
    body = resp.json()
    if resp.status_code != 200 or body.get("status") != "ACK":
        raise ValueError(f"replica answered {resp.status_code}: {body}")


def deliver_later(snapshot, epoch_at_start, label):
    time.sleep(ASYNC_DELAY)
    if epoch_at_start != EPOCH:
        log.info("%s async delivery of version %s skipped: the primary was reset meanwhile",
                 label, snapshot["version"])
        return
    try:
        send_to_replica(snapshot, label)
        log.info("%s async delivery done: version %s reached the replica (ACK received)",
                 label, snapshot["version"])
    except (requests.RequestException, ValueError) as e:
        log.error("%s async delivery of version %s FAILED: %s", label, snapshot["version"], e)


def replicate(snapshot, mode, label):
    """Send a committed change to the replica. Returns a short text for the response."""
    if mode == "async":
        threading.Thread(target=deliver_later, args=(snapshot, EPOCH, label), daemon=True).start()
        log.info("%s replication (async): version %s will be delivered to the replica in %ss",
                 label, snapshot["version"], ASYNC_DELAY)
        return f"version {snapshot['version']} will reach the replica in {ASYNC_DELAY}s"
    log.info("%s replication (sync): sending version %s to the replica and waiting for ACK",
             label, snapshot["version"])
    try:
        send_to_replica(snapshot, label)
    except (requests.RequestException, ValueError) as e:
        log.error("%s replication (sync) FAILED: %s (the change is committed on the primary)", label, e)
        return "replica did not acknowledge (committed on the primary)"
    log.info("%s replication (sync): ACK received for version %s", label, snapshot["version"])
    return f"version {snapshot['version']} acknowledged by the replica"


@app.before_request
def simulate_slow_primary():
    if request.method == "GET" and RESPONSE_DELAY > 0:
        log.info("slow mode: holding GET %s for %ss before answering", request.path, RESPONSE_DELAY)
        time.sleep(RESPONSE_DELAY)


@app.route("/prepare", methods=["POST"])
def prepare():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    tx = data.get("transaction_id")
    product_id = data.get("product_id")
    quantity = data.get("quantity")
    if not isinstance(tx, str) or not tx:
        return jsonify({"error": "Field 'transaction_id' is required"}), 400
    if not is_positive_int(product_id) or not is_positive_int(quantity):
        return jsonify({"error": "Fields 'product_id' and 'quantity' must be positive integers"}), 400

    with lock:
        if tx in reservations:
            vote, reason = "YES", "reservation already exists"
        else:
            product = products.get(product_id)
            if product is None:
                vote, reason = "NO", f"product {product_id} not found"
            else:
                available = product["stock"] - reserved_for(product_id)
                if quantity <= available:
                    reservations[tx] = {"product_id": product_id, "quantity": quantity}
                    vote, reason = "YES", f"reserved {quantity} (available was {available})"
                else:
                    vote, reason = "NO", f"insufficient stock: requested {quantity}, available {available}"

    log.info("%s PREPARE product=%s quantity=%s -> vote %s (%s)", tx, product_id, quantity, vote, reason)
    return jsonify({"transaction_id": tx, "vote": vote, "reason": reason}), 200


@app.route("/commit", methods=["POST"])
def commit():
    data = request.get_json(silent=True)
    tx = data.get("transaction_id") if isinstance(data, dict) else None
    with lock:
        res = reservations.pop(tx, None)
        if res is None:
            log.warning("%s COMMIT received but there is no reservation", tx)
            return jsonify({"error": f"No reservation for transaction {tx}"}), 404
        product = products[res["product_id"]]
        old = product["stock"]
        product["stock"] -= res["quantity"]
        product["version"] += 1
        snapshot = dict(product)
    log.info("%s COMMIT applied: stock %s -> %s (version %s)", tx, old, snapshot["stock"], snapshot["version"])
    replication = replicate(snapshot, REPLICATION_MODE, tx)
    return jsonify({"transaction_id": tx, "status": "COMMITTED", "stock": snapshot["stock"],
                    "version": snapshot["version"], "replication": replication}), 200


@app.route("/abort", methods=["POST"])
def abort():
    data = request.get_json(silent=True)
    tx = data.get("transaction_id") if isinstance(data, dict) else None
    with lock:
        res = reservations.pop(tx, None)
    if res is None:
        log.info("%s ABORT received: no reservation to release (stock unchanged)", tx)
    else:
        log.info("%s ABORT: reservation of %s released (stock unchanged, nothing replicated)", tx, res["quantity"])
    return jsonify({"transaction_id": tx, "status": "ABORTED", "released": res is not None}), 200

@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "role": "primary"}), 200


@app.route("/products/<int:product_id>", methods=["GET"])
def get_product(product_id):
    product = products.get(product_id)
    if product is None:
        return jsonify({"error": f"Product with id {product_id} not found"}), 404
    reserved = reserved_for(product_id)
    log.info("READ product %s -> stock=%s price=%s version=%s (reserved %s)",
             product_id, product["stock"], product["price"], product["version"], reserved)
    return jsonify({**product, "reserved": reserved, "available": product["stock"] - reserved}), 200


@app.route("/products/<int:product_id>", methods=["PUT"])
def update_product(product_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    mode = data.get("mode", "async")
    if mode not in ("async", "sync"):
        return jsonify({"error": "Field 'mode' must be 'async' or 'sync'"}), 400
    changes = {}
    for field in ("price", "stock"):
        if field in data:
            if not is_number(data[field]) or data[field] < 0:
                return jsonify({"error": f"Field '{field}' must be a number >= 0"}), 400
            changes[field] = data[field]
    if not changes:
        return jsonify({"error": "Provide at least one of: price, stock"}), 400

    with lock:
        product = products.get(product_id)
        if product is None:
            return jsonify({"error": f"Product with id {product_id} not found"}), 404
        product.update(changes)
        product["version"] += 1
        snapshot = dict(product)
    log.info("UPDATE (%s) stored on primary: %s -> version %s", mode, changes, snapshot["version"])
    replication = replicate(snapshot, mode, "update")
    return jsonify({"status": "SUCCESS", "mode": mode, "product": snapshot, "replication": replication}), 200


@app.route("/admin/delay", methods=["POST"])
def set_delay():
    global RESPONSE_DELAY
    data = request.get_json(silent=True)
    seconds = data.get("seconds") if isinstance(data, dict) else None
    if not is_number(seconds) or seconds < 0:
        return jsonify({"error": "Body must be {\"seconds\": <number >= 0>}"}), 400
    RESPONSE_DELAY = float(seconds)
    log.info("response delay set to %ss", RESPONSE_DELAY)
    return jsonify({"response_delay_seconds": RESPONSE_DELAY}), 200


@app.route("/reset", methods=["POST"])
def reset():
    global EPOCH
    with lock:
        products[1] = dict(INITIAL_PRODUCT)
        reservations.clear()
        EPOCH += 1
    log.info("RESET: stock=10, price=10000, version=1, no reservations")
    return jsonify({"status": "reset"}), 200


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
    parser = argparse.ArgumentParser(description="Catalog Primary (2PC participant)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5001)
    parser.add_argument("--replica-url", default=REPLICA_URL)
    parser.add_argument("--replication-mode", choices=["async", "sync"], default=REPLICATION_MODE,
                        help="how a COMMIT is replicated to the replica (default async)")
    parser.add_argument("--async-delay", type=float, default=ASYNC_DELAY,
                        help="seconds before an async update reaches the replica (default 5)")
    parser.add_argument("--response-delay", type=float, default=0.0,
                        help="artificial delay for GET requests in seconds (default 0)")
    args = parser.parse_args()

    REPLICA_URL = args.replica_url.rstrip("/")
    REPLICATION_MODE = args.replication_mode
    ASYNC_DELAY = args.async_delay
    RESPONSE_DELAY = args.response_delay

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s.%(msecs)03d [%(name)s] %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    log.info("Catalog Primary on port %s (product 1: stock=10, price=10000, version=1; replica %s, %s replication, delay %ss)",
             args.port, REPLICA_URL, REPLICATION_MODE, ASYNC_DELAY)
    app.run(host=args.host, port=args.port, debug=False, threaded=True)