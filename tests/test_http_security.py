"""HTTP baseline security tests: loopback default, no wildcard CORS, 405 OPTIONS, JSON POST limits, and security headers."""
import http.client
import inspect
import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "micropython", "blackbox"), os.path.join(ROOT, "server")]

import blackbox_server


def _req(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
    finally:
        conn.close()


def test_http_security_baseline(tmp_path):
    assert inspect.signature(blackbox_server.create_server).parameters["host"].default == "127.0.0.1"
    httpd = blackbox_server.create_server(host="127.0.0.1", port=0, db_path=str(tmp_path / "sec.db"), enable_mqtt=False)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        status, headers, _ = _req(port, "GET", "/api/health")
        assert status == 200
        assert "access-control-allow-origin" not in headers
        assert headers.get("x-content-type-options") == "nosniff"
        assert headers.get("x-frame-options") == "DENY"
        assert headers.get("referrer-policy") == "no-referrer"

        status, headers, _ = _req(port, "OPTIONS", "/api/ingest", headers={"Origin": "https://evil.example"})
        assert status == 405
        assert "access-control-allow-origin" not in headers

        status, _, _ = _req(port, "POST", "/api/clear", body=b"{}", headers={"Content-Type": "text/plain"})
        assert status == 415

        status, _, _ = _req(port, "POST", "/api/clear", body=b"[]", headers={"Content-Type": "application/json"})
        assert status == 400
    finally:
        httpd.shutdown()
        httpd.server_close()
        httpd.ctx.demo.cleanup()
        httpd.ctx.engine.close()
        thread.join()
