"""ServiceNow client against a local stub server that misbehaves on purpose."""

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from arb.itsm import ItsmError, ServiceNow


class Stub:
    def __init__(self):
        self.tokens_issued = 0
        self.valid = set()
        self.rows = {}
        self.fail_next_posts = 0  # 503s before a POST succeeds
        self.save_then_timeout = False  # save the row but answer 504
        self.revoke_next = False
        self.calls = []


def start(stub):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, data, headers=None):
            body = json.dumps(data).encode()
            self.send_response(code)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def authed(self):
            tok = self.headers.get("Authorization", "").removeprefix("Bearer ")
            if stub.revoke_next:
                stub.revoke_next = False
                stub.valid.discard(tok)
            return tok in stub.valid

        def body(self):
            return self.rfile.read(int(self.headers.get("Content-Length", 0)))

        def do_POST(self):  # noqa: N802
            stub.calls.append(("POST", self.path))
            if self.path == "/oauth_token.do":
                form = urllib.parse.parse_qs(self.body().decode())
                if form.get("client_secret") != ["s3cret"]:
                    return self.reply(401, {"error": "invalid_client"})
                stub.tokens_issued += 1
                tok = f"tok{stub.tokens_issued}"
                stub.valid.add(tok)
                return self.reply(200, {"access_token": tok, "expires_in": 1800})
            if not self.authed():
                return self.reply(401, {})
            data = json.loads(self.body())
            if stub.fail_next_posts:
                stub.fail_next_posts -= 1
                return self.reply(503, {}, {"Retry-After": "0"})
            sys_id = f"s{len(stub.rows) + 1}"
            stub.rows[sys_id] = {**data, "sys_id": sys_id, "number": f"REQ{len(stub.rows) + 1:07d}"}
            if stub.save_then_timeout:
                stub.save_then_timeout = False
                return self.reply(504, {})
            return self.reply(201, {"result": stub.rows[sys_id]})

        def do_GET(self):  # noqa: N802
            stub.calls.append(("GET", self.path))
            if not self.authed():
                return self.reply(401, {})
            url = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(url.query)
            if "sysparm_query" in q:
                key = q["sysparm_query"][0].split("=", 1)[1]
                return self.reply(200, {"result": [r for r in stub.rows.values() if r["correlation_id"] == key]})
            sys_id = url.path.rsplit("/", 1)[1]
            return self.reply(200, {"result": stub.rows.get(sys_id, {})})

        def do_PATCH(self):  # noqa: N802
            if not self.authed():
                return self.reply(401, {})
            sys_id = urllib.parse.urlparse(self.path).path.rsplit("/", 1)[1]
            stub.rows[sys_id].update(json.loads(self.body()))
            return self.reply(200, {"result": stub.rows[sys_id]})

    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def snow():
    stub = Stub()
    server = start(stub)
    client = ServiceNow(f"http://127.0.0.1:{server.server_port}", "arb-bot", "s3cret", sleep=lambda s: None)
    yield client, stub
    server.shutdown()
    server.server_close()


def test_create_is_idempotent(snow):
    client, stub = snow
    first = client.create("sc_request", "arb-k1", {"short_description": "s"})
    assert client.create("sc_request", "arb-k1", {"short_description": "s"}) == first
    assert len(stub.rows) == 1
    assert stub.tokens_issued == 1  # token cached


def test_retries_503_without_duplicates(snow):
    client, stub = snow
    stub.fail_next_posts = 2
    client.create("sc_request", "arb-k2", {"short_description": "s"})
    assert len(stub.rows) == 1


def test_saved_but_timed_out_create_is_found_not_repeated(snow):
    client, stub = snow
    stub.save_then_timeout = True
    number, sys_id = client.create("sc_request", "arb-k3", {"short_description": "s"})
    assert len(stub.rows) == 1 and stub.rows[sys_id]["number"] == number


def test_rotated_token_is_refreshed_once(snow):
    client, stub = snow
    _, sys_id = client.create("sc_request", "arb-k4", {"short_description": "s"})
    stub.revoke_next = True
    client.update("sc_request", sys_id, {"request_state": "in_process"})
    assert stub.tokens_issued == 2
    assert client.get("sc_request", sys_id)["request_state"] == "in_process"


def test_bad_secret_fails_closed(snow):
    client, stub = snow
    client.client_secret = "wrong"
    with pytest.raises(ItsmError):
        client.create("sc_request", "arb-k5", {"short_description": "s"})
    assert stub.rows == {}


def test_create_asks_servicenow_to_resolve_group_names(snow):
    client, stub = snow
    client.create("sc_task", "renew-x-2027-01-01", {"assignment_group": "Database Engineering"})
    assert any(m == "POST" and "sysparm_input_display_value=true" in p for m, p in stub.calls)


def test_plain_http_refused():
    with pytest.raises(ItsmError):
        ServiceNow("http://instance.example.test", "a", "b")
