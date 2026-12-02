"""kiconnect_proxy.py --usage-log: one JSON line per forwarded chat-completions or completions call."""

import http.client
import io
import json
import socket
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import support  # noqa: F401

import kiconnect_proxy as proxy

MODEL = "gpt-oss-120b"
JSON_REPLY = {
    "id": "x", "object": "chat.completion",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150,
              "prompt_tokens_details": {"cached_tokens": 100},
              "completion_tokens_details": {"reasoning_tokens": 12}},
}
SSE_REPLY = (
    'data: {"choices":[{"delta":{"content":"h"}}],"usage":null}\n\n'
    'data: {"choices":[{"delta":{"content":"i"}}],"usage":null}\n\n'
    ': keep-alive\n\n'
    'data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":2,'
    '"completion_tokens_details":{"reasoning_tokens":1}}}\n\n'
    'data: [DONE]\n\n'
)


class FakeResponse:
    def __init__(self, body, status=200, content_type="application/json"):
        self.body = body.encode() if isinstance(body, str) else body
        self.status = status
        self.headers = {"Content-Type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


def http_error(status, body):
    return urllib.error.HTTPError("http://upstream", status, "err", http.client.HTTPMessage(),
                                  io.BytesIO(body.encode()))


class UsageLogTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log_path = Path(tmp.name) / "usage.jsonl"
        for name, value in {"pool": proxy.KeyPool(["key1:secret"], 60, None), "usage_log": str(self.log_path),
                            "provider": "kiconnect", "allowed_models": frozenset()}.items():
            patcher = mock.patch.object(proxy.Handler, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(proxy, "log")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.forwarded = []   # the bodies the proxy sent upstream

    def upstream(self, *outcomes):
        """urlopen answers each call with the next outcome: a FakeResponse, or an exception to raise."""
        queue = list(outcomes)

        def fake_urlopen(req, timeout=None):
            self.forwarded.append(req.data)
            outcome = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        patcher = mock.patch.object(proxy.urllib.request, "urlopen", fake_urlopen)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, method, path, body=None):
        """One request through a real Handler over a socket pair; returns (status, response body bytes)."""
        data = json.dumps(body).encode() if isinstance(body, dict) else (body or b"")
        server, client = socket.socketpair()
        client.settimeout(10)
        client.sendall(f"{method} {path} HTTP/1.1\r\nHost: proxy\r\nContent-Type: application/json\r\n"
                       f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data)
        proxy.Handler(server, ("127.0.0.1", 0), None)
        server.close()
        raw = b""
        while chunk := client.recv(65536):
            raw += chunk
        client.close()
        head, _, payload = raw.partition(b"\r\n\r\n")
        return int(head.split(b" ", 2)[1]), payload

    def lines(self):
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text().splitlines()]

    def test_json_reply_is_logged_and_relayed_unchanged(self):
        self.upstream(FakeResponse(json.dumps(JSON_REPLY)))
        status, payload = self.call("POST", "/run/task-a1-abc123/v1/chat/completions",
                                    {"model": MODEL, "messages": [{"role": "user", "content": "x"}]})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload), JSON_REPLY)
        (line,) = self.lines()
        self.assertEqual({k: line[k] for k in ("run_id", "path", "model", "status", "prompt_tokens",
                                                "completion_tokens", "cached_tokens", "reasoning_tokens")},
                         {"run_id": "task-a1-abc123", "path": "/v1/chat/completions", "model": MODEL,
                          "status": 200, "prompt_tokens": 120, "completion_tokens": 30, "cached_tokens": 100,
                          "reasoning_tokens": 12})
        self.assertTrue(line["ts"].endswith("+00:00"))
        self.assertGreaterEqual(line["latency_seconds"], 0)

    def test_without_a_run_prefix_run_id_is_null(self):
        self.upstream(FakeResponse(json.dumps(JSON_REPLY)))
        self.call("POST", "/v1/chat/completions", {"model": MODEL, "messages": []})
        self.assertIsNone(self.lines()[0]["run_id"])

    def test_completions_path_is_logged(self):
        self.upstream(FakeResponse(json.dumps(JSON_REPLY)))
        self.call("POST", "/v1/completions", {"model": MODEL, "prompt": "x"})
        self.assertEqual(self.lines()[0]["path"], "/v1/completions")

    def test_stream_asks_for_usage_and_reads_the_last_chunk_that_has_it(self):
        self.upstream(FakeResponse(SSE_REPLY, content_type="text/event-stream"))
        status, payload = self.call("POST", "/run/r1/v1/chat/completions",
                                    {"model": MODEL, "messages": [], "stream": True})
        self.assertEqual(json.loads(self.forwarded[0])["stream_options"], {"include_usage": True})
        self.assertEqual((status, payload.decode()), (200, SSE_REPLY))
        line = self.lines()[0]
        self.assertEqual((line["prompt_tokens"], line["completion_tokens"], line["cached_tokens"],
                          line["reasoning_tokens"]), (7, 2, None, 1))

    def test_stream_options_the_client_set_are_kept_and_completed(self):
        self.upstream(FakeResponse(SSE_REPLY, content_type="text/event-stream"))
        self.call("POST", "/v1/chat/completions",
                  {"model": MODEL, "messages": [], "stream": True, "stream_options": {"x": 1}})
        self.assertEqual(json.loads(self.forwarded[0])["stream_options"], {"x": 1, "include_usage": True})

    def test_a_request_that_already_asks_is_forwarded_byte_for_byte(self):
        self.upstream(FakeResponse(SSE_REPLY, content_type="text/event-stream"))
        body = json.dumps({"model": MODEL, "messages": [], "stream": True,
                           "stream_options": {"include_usage": True}}, indent=1).encode()
        self.call("POST", "/v1/chat/completions", body)
        self.assertEqual(self.forwarded[0], body)

    def test_without_the_option_nothing_is_changed_or_written(self):
        self.upstream(FakeResponse(SSE_REPLY, content_type="text/event-stream"))
        body = json.dumps({"model": MODEL, "messages": [], "stream": True}).encode()
        with mock.patch.object(proxy.Handler, "usage_log", None):
            self.call("POST", "/v1/chat/completions", body)
        self.assertEqual(self.forwarded[0], body)
        self.assertEqual(self.lines(), [])

    def test_upstream_errors_get_a_line_with_null_tokens(self):
        for outcome, expected in ((http_error(500, '{"error":"boom"}'), 500),
                                  (OSError("connection reset"), 502)):
            with self.subTest(expected=expected):
                self.log_path.write_text("")
                self.upstream(outcome)
                status, _ = self.call("POST", "/run/r2/v1/chat/completions", {"model": MODEL, "messages": []})
                self.assertEqual(status, expected)
                (line,) = self.lines()
                self.assertEqual(line["status"], expected)
                for key in ("prompt_tokens", "completion_tokens", "cached_tokens", "reasoning_tokens"):
                    self.assertIsNone(line[key])

    def test_a_reply_without_usage_has_null_tokens(self):
        self.upstream(FakeResponse(json.dumps({"choices": []})))
        self.call("POST", "/v1/chat/completions", {"model": MODEL, "messages": []})
        line = self.lines()[0]
        self.assertEqual((line["status"], line["prompt_tokens"]), (200, None))

    def test_other_calls_are_not_logged(self):
        self.upstream(FakeResponse("{}"))
        self.call("POST", "/v1/responses", {"model": MODEL, "input": []})
        self.call("GET", "/v1/models")
        self.call("GET", "/v1/files")   # refused by the path filter
        self.assertEqual(self.lines(), [])

    def test_a_refused_model_is_not_a_proxied_request(self):
        self.upstream(FakeResponse("{}"))
        with mock.patch.object(proxy.Handler, "allowed_models", frozenset({"other"})):
            status, _ = self.call("POST", "/v1/chat/completions", {"model": MODEL, "messages": []})
        self.assertEqual((status, self.forwarded, self.lines()), (403, [], []))

    def test_an_unwritable_log_does_not_fail_the_request(self):
        self.upstream(FakeResponse(json.dumps(JSON_REPLY)))
        with mock.patch.object(proxy.Handler, "usage_log", str(self.log_path.parent / "missing" / "u.jsonl")):
            status, payload = self.call("POST", "/v1/chat/completions", {"model": MODEL, "messages": []})
        self.assertEqual((status, json.loads(payload)), (200, JSON_REPLY))

    def test_concurrent_requests_write_whole_lines(self):
        self.upstream(FakeResponse(json.dumps(JSON_REPLY)))
        threads = [threading.Thread(target=self.call, args=("POST", f"/run/r{i}/v1/chat/completions",
                                                            {"model": MODEL, "messages": []})) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(line["run_id"] for line in self.lines()), sorted(f"r{i}" for i in range(12)))


class ParseUsageTest(unittest.TestCase):
    def test_shapes(self):
        self.assertEqual(proxy.parse_usage('{"usage": {"prompt_tokens": 1}}'), {"prompt_tokens": 1})
        self.assertIsNone(proxy.parse_usage('{"usage": null}'))
        self.assertIsNone(proxy.parse_usage("not json at all"))
        self.assertIsNone(proxy.parse_usage('data: {"choices": []}\n\ndata: [DONE]\n'))

    def test_counts_fall_back_to_the_responses_names(self):
        counts = proxy.usage_counts({"input_tokens": 5, "output_tokens": 6,
                                     "input_tokens_details": {"cached_tokens": 2},
                                     "output_tokens_details": {"reasoning_tokens": 3}})
        self.assertEqual(counts, {"prompt_tokens": 5, "completion_tokens": 6, "cached_tokens": 2,
                                  "reasoning_tokens": 3})


if __name__ == "__main__":
    unittest.main()
