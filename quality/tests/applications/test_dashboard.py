"""Exercise the loopback UI contract without downloading a browser or encoder."""

import json
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection

import pytest

from applications.dashboard import Dashboard, demo
from applications.retail_on_coredb import Retail as Native
from applications.retail_on_sqlalchemy import Retail as Baseline


def exchange(server, path="/state", body=None, headers=None):
    def submit():
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        try:
            if body is None:
                conn.request("GET", path, headers=headers or {})
            else:
                conn.request(
                    "POST",
                    path,
                    body=json.dumps(body),
                    headers={"Content-Type": "application/json", **(headers or {})},
                )
            response = conn.getresponse()
            data = response.read()
            if "application/json" in response.headers["Content-Type"]:
                data = json.loads(data)
            return response.status, data
        finally:
            conn.close()

    server.timeout = 4
    with ThreadPoolExecutor(1) as pool:
        response = pool.submit(submit)
        server.handle_request()
        return response.result(timeout=10)


@pytest.mark.parametrize("backend,name", [(Native, "coredb"), (Baseline, "sqlite")])
def test_dashboard_contract(tmp_path, backend, name):
    with (
        backend(tmp_path / "demo.db") as shop,
        Dashboard(shop, name, True, 0) as server,
    ):
        demo(shop)
        assert b"Retail desk" in exchange(server, "/")[1]
        assert exchange(server, "/app.js")[0] == 200
        assert exchange(server, "/style.css")[0] == 200
        status, data = exchange(server)
        assert (
            status == 200 and len(data["orders"]) == 12 and len(data["products"]) == 64
        )
        assert data["backend"] == name and data["demo"]
        phrase = data["prompts"][0]
        status, data = exchange(
            server, "/action", {"action": "search", "text": phrase, "limit": 60}
        )
        assert status == 200 and 1 in data["matches"]
        buy = {"action": "purchase", "key": 1, "items": [[1, 2]]}
        assert (
            exchange(server, "/action", buy, {"Origin": "https://example.org"})[0]
            == 403
        )
        assert (
            exchange(server, "/action", buy, {"Content-Type": "text/plain"})[0] == 403
        )
        assert exchange(server, headers={"Host": "example.org"})[0] == 403
        assert exchange(server, "/action", dict(buy, items=[[1, -2]]))[0] == 400
        assert exchange(server, "/action", buy)[0] == 200
        assert len(exchange(server)[1]["orders"]) == 13
        for action in ("ship", "deliver", "return"):
            assert (
                exchange(server, "/action", dict(buy, action=action, key=13))[0] == 200
            )
        assert exchange(server)[1]["returns"][0][1:3] == [13, "pending"]
