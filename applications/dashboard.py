"""Loopback-only dashboard for the same retail services as applications.shop."""

import argparse
import json
import tempfile
from datetime import datetime, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from .embeddings import Encoder, sample
from .retail_common.shop import EPOCH

ASSETS = Path(__file__).resolve().parents[1] / "engine/gui"
FILES = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
}


def demo(shop):
    shop.seed()
    for i, product in enumerate([1, 6, 9, 12, 15, 21, 4, 14, 11, 7, 3, 13], 1):
        key, _ = shop.place(i, [(product, 1 + (i % 3)), (product + 1, 1)])
        if i in (1, 2, 4, 5, 7, 10):
            shop.fulfill(key, "ship")
            if i in (1, 2, 4, 7):
                shop.fulfill(key, "deliver")
        if i == 1:
            shop.request_return(key, [(1, 1)], "Different size requested")
        if i == 8:
            shop.fulfill(key, "cancel")
    shop.procure(1, [(1, 5), (9, 3)])


def snapshot(shop):
    return dict(
        customers=shop.run(
            "SELECT id,name FROM customers WHERE is_active=TRUE ORDER BY id"
        ),
        suppliers=shop.run(
            "SELECT id,name FROM suppliers WHERE is_active=TRUE ORDER BY id"
        ),
        products=shop.run("""SELECT p.id,p.name,p.sku,p.unit_price,s.quantity_available,s.quantity_reserved
                            FROM products AS p JOIN inventory_stock AS s ON s.product_id=p.id
                            WHERE p.is_active=TRUE ORDER BY p.id"""),
        orders=shop.run("""SELECT o.id,c.name,o.status,o.total_amount,o.created_at
                         FROM sales_orders AS o JOIN customers AS c ON o.customer_id=c.id ORDER BY o.id DESC"""),
        sales=shop.run(
            "SELECT order_id,product_id,quantity FROM sales_order_items ORDER BY id"
        ),
        returns=shop.run(
            "SELECT id, order_id, status, refund_amount,reason FROM returns ORDER BY id DESC"
        ),
        procurement=shop.run("""SELECT o.id,s.name,o.status,o.total_amount,o.created_at FROM purchase_orders AS o
                             JOIN suppliers AS s ON o.supplier_id=s.id ORDER BY o.id DESC"""),
        deliveries=shop.run("""SELECT order_id,product_id,quantity_ordered-quantity_received
                            FROM purchase_order_items WHERE quantity_received < quantity_ordered ORDER BY id"""),
        revenue=shop.revenue(EPOCH, datetime(2100, 1, 1, tzinfo=timezone.utc)),
        prompts=list(sample()["queries"]),
    )


def dispatch(server, body):
    shop = server.shop
    action = body["action"]
    if action == "search":
        text = body["text"].strip()
        if not text or len(text) > 400:
            raise ValueError("Enter a search phrase up to 400 characters")
        vector = sample()["queries"].get(text)
        if vector is None:
            if server.encoder is None:
                server.encoder = Encoder()
            vector = server.encoder.encode([text])[0]
        opts = {"probes": 4} if server.backend == "coredb" else {}
        return dict(
            matches=shop.search(vector, 10, Decimal(str(body["limit"])), **opts)
        )
    key = body["key"]
    if type(key) is not int or key <= 0:
        raise ValueError("Choose a valid record")
    if action in ("ship", "deliver", "cancel"):
        shop.fulfill(key, action)
    elif action in ("approve", "reject", "complete"):
        shop.resolve(key, action)
    elif action in ("purchase", "procure", "receive", "return"):
        lines = body["items"]
        if (
            not isinstance(lines, list)
            or not 1 <= len(lines) <= 64
            or any(
                not isinstance(line, list)
                or len(line) != 2
                or any(type(v) is not int or not 1 <= v <= 1000000 for v in line)
                for line in lines
            )
        ):
            raise ValueError("Use positive whole quantities")
        if action == "return":
            shop.request_return(key, lines, body.get("reason", ""))
        else:
            {"purchase": shop.place, "procure": shop.procure, "receive": shop.receive}[
                action
            ](key, lines)
    else:
        raise ValueError("Unknown action")
    return {"saved": True}


class Handler(BaseHTTPRequestHandler):
    def send(self, value, status=200, mime="application/json"):
        data = (
            value
            if isinstance(value, bytes)
            else json.dumps(value, default=str).encode()
        )
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; object-src 'none'; form-action 'self'",
        )
        self.end_headers()
        self.wfile.write(data)

    def permitted(self):
        host = f"127.0.0.1:{self.server.server_port}"
        return (
            self.headers.get("Host") == host
            and self.headers.get("Origin", f"http://{host}") == f"http://{host}"
        )

    def do_GET(self):
        if not self.permitted():
            return self.send({"error": "Local access only"}, 403)
        if self.path == "/favicon.ico":
            return self.send(b"", 204, "image/x-icon")
        if self.path in FILES:
            name, mime = FILES[self.path]
            return self.send((ASSETS / name).read_bytes(), mime=mime)
        if self.path == "/state":
            return self.send(
                dict(
                    backend=self.server.backend,
                    demo=self.server.demo,
                    **snapshot(self.server.shop),
                )
            )
        self.send({}, 404)

    def do_POST(self):
        if (
            not self.permitted()
            or self.headers.get("Content-Type") != "application/json"
        ):
            return self.send({"error": "Expected local JSON"}, 403)
        if self.path != "/action":
            return self.send({}, 404)
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 16384:
                raise ValueError("Invalid request size")
            body = json.loads(self.rfile.read(size))
            result = dispatch(self.server, body)
        except (
            ValueError,
            KeyError,
            TypeError,
            ArithmeticError,
            AttributeError,
            OverflowError,
        ) as exc:
            return self.send({"error": str(exc)}, 400)
        except Exception:
            self.log_error("Retail service request failed")
            return self.send(
                {
                    "error": "Could not finish the request. Check the order and model availability."
                },
                500,
            )
        self.send(result)


class Dashboard(HTTPServer):
    """Serial requests keep a single owning thread and SQLite connection."""

    def __init__(self, shop, backend, temporary, port):
        self.shop, self.backend, self.demo = shop, backend, temporary
        self.encoder = None
        super().__init__(("127.0.0.1", port), Handler)

    def get_request(self):
        conn, addr = super().get_request()
        conn.settimeout(5)
        return conn, addr


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=["coredb", "sqlite"], default="coredb")
    parser.add_argument(
        "--database",
        type=Path,
        help="Existing seeded store. Omit to start a disposable demo.",
    )
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.database and not args.database.is_file():
        parser.error("Seed the store first using applications.shop")
    if args.backend == "coredb":
        from .retail_on_coredb import Retail
    else:
        from .retail_on_sqlalchemy import Retail
    with (
        tempfile.TemporaryDirectory() as root,
        Retail(args.database or Path(root) / "demo.db") as shop,
    ):
        if not args.database:
            demo(shop)
        with Dashboard(shop, args.backend, not args.database, args.port) as server:
            print(f"http://127.0.0.1:{server.server_port}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()
