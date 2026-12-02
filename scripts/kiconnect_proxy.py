#!/usr/bin/env python3
"""OpenAI-compatible proxy that pools several KIConnect keys and rotates on quota.

OpenHands receives one stable OPENAI_BASE_URL and never learns that more than one
key exists. All key selection, lock state and retrying happens here.

Locking is driven purely by what upstream returns - there is no local request
counting, so the pool cannot drift out of sync with the provider's own accounting.

Two different 429s must not be confused:
  * "too many concurrent requests" is KIConnect's concurrency cap (3 per key).
    Transient - briefly back off and reuse the same key.
  * quota / message-limit language means the key's window is spent.
    Lock it for --lock-seconds and move to the next key.

A request whose path starts with /run/<run id> belongs to that run: the time it spends waiting
for a key (a pool where every key is busy or locked, or a concurrency back-off) is added to the
run's total, which GET /_waits/<run id> returns. Waiting for a key is not time an agent spends
working, so the harness keeps it off the agent's clock (key_wait_clock.py).

With --provider openrouter the same proxy fronts OpenRouter with one key: --provider-order pins the
endpoints allowed to serve every request, a rate limit or an endpoint outage is waited out (off the
agent's clock) instead of locking the key, and only a 402 (no credits) locks it.

The proxy is the only destination an agent's locked container can reach (sandbox.py), so it
forwards model calls and nothing else. A gateway can offer more than the model API (endpoints that
fetch a URL, request fields that make the gateway or the model search the web or call tools
server-side), and either would let an agent fetch the upstream fix through this one open route.
Refused paths and stripped fields are logged. An agent can also send requests of its own, so
--allow-model refuses any model but the lane's (on OpenRouter a model id can itself switch web
search on, and a `models` list reroutes the request).

With --usage-log PATH every chat-completions or completions call that was forwarded appends one JSON line to PATH
(run id, model, upstream status, latency and the token counts of the reply), so an agent's token use can be added up.
"""

import argparse
import datetime
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM_DEFAULT = "https://chat.kiconnect.nrw/api/v1"

# Genuine window exhaustion -> lock the key.
QUOTA_PATTERNS = (
    r"\b(?:usage|weekly|session|rate|message)\s*limit\b",
    r"\blimit\s+(?:reached|exceeded|will\s+reset)\b",
    r"\bquota\b",
    r"\bout of\b[^\n]{0,40}\b(?:usage|credit|message)",
    r"\brate[-\s]limited\b",
    r"\btoo many requests\b",
)
# Concurrency cap -> short retry on the SAME key, never a lock.
CONCURRENCY_PATTERNS = (
    r"too many concurrent",
    r"concurrent request",
)
# A key the provider rejects outright (401 / "invalid_api_key" /
# "incorrect api key"). Waiting or retrying the same key never helps;
# rotate to the next one. A bad key must not burn the whole pool budget.
AUTH_PATTERNS = (
    r"invalid_api_key",
    r"invalid api key",
    r"incorrect api key",
    r"api key (?:is )?(?:invalid|missing|required)",
    r"no api key",
)

RUN_PATH_RE = re.compile(r"^/run/([A-Za-z0-9_.-]{1,128})(/.*)?$")

# The model API, by method; any other path is refused, not forwarded.
FORWARDED = {"POST": ("/chat/completions", "/completions", "/responses"), "GET": ("/models",)}
# Request fields that make the gateway or the provider act on their own (web search, retrieval, files,
# server-side tool servers); and the only tool types an agent may declare, both executed by the agent.
SERVER_SIDE_FIELDS = ("features", "tool_ids", "tool_servers", "files", "filter_ids", "web_search_options",
                      "plugins")
CLIENT_TOOL_TYPES = ("function", "custom")
# The calls --usage-log records: their replies carry a `usage` object.
USAGE_PATHS = ("/chat/completions", "/completions")

QUOTA_RE = re.compile("|".join(QUOTA_PATTERNS), re.IGNORECASE)
CONCURRENCY_RE = re.compile("|".join(CONCURRENCY_PATTERNS), re.IGNORECASE)
AUTH_RE = re.compile("|".join(AUTH_PATTERNS), re.IGNORECASE)

# --provider openrouter. One key, billed per token: a 429 is a short rate limit (wait and retry, never a
# lock), 402 means no credits left. While every endpoint a request allows is down, OpenRouter answers 404
# "No allowed providers are available", which is an outage to wait out like a 5xx.
OPENROUTER_UPSTREAM = "https://openrouter.ai/api/v1"
NO_PROVIDER_RE = re.compile(r"no allowed providers", re.IGNORECASE)
# A 403 for a key whose own spending limit is reached: like a 402, only more credit helps.
KEY_LIMIT_RE = re.compile(r"key limit|limit exceeded", re.IGNORECASE)
# What the agent is told while OpenRouter has no credits; cli_failures reads "no key available" as a spent quota.
NO_CREDITS_MESSAGE = "no key available: OpenRouter has no credits left for this key"
# Request fields that let an OpenRouter request be served by another model than the one it names.
OPENROUTER_ROUTING_FIELDS = ("models", "route")
SERVED_BY_RE = re.compile(r'"provider"\s*:\s*"([^"]+)"')


# Newer GPT-5.x models reject the legacy parameter name outright, and litellm
# still sends it. Rewriting it here keeps OpenHands unmodified.
RENAMED_PARAMS = {"max_tokens": "max_completion_tokens"}


def adapt_chat_request(payload, model):
    """Normalise a chat-completions body for the newer GPT-5.x parameter names."""
    changed = False
    for old_name, new_name in RENAMED_PARAMS.items():
        if old_name in payload and new_name not in payload:
            payload[new_name] = payload.pop(old_name)
            changed = True
    return payload, changed


# --- /responses adapter -----------------------------------------------------
# Some models (codex family) reject /chat/completions outright and only serve
# POST /responses, which uses a different request AND response shape. litellm
# and OpenHands only speak chat-completions, so the translation happens here.
# Shapes below were taken from live responses on this endpoint, not from docs.
RESPONSES_MODEL_RE = re.compile(r"codex", re.IGNORECASE)
MIN_OUTPUT_TOKENS = 16


def needs_responses_api(model):
    return bool(model) and bool(RESPONSES_MODEL_RE.search(model))


def chat_to_responses(payload):
    """Translate a chat-completions body into a /responses body."""
    out = {"model": payload.get("model")}
    items = []
    for message in payload.get("messages", []):
        role = message.get("role")
        content = message.get("content")
        if role == "tool":
            # A tool result is its own item type keyed by the original call id.
            items.append({
                "type": "function_call_output",
                "call_id": message.get("tool_call_id"),
                "output": content if isinstance(content, str) else json.dumps(content),
            })
            continue
        for call in message.get("tool_calls") or []:
            fn = call.get("function", {})
            items.append({
                "type": "function_call",
                "call_id": call.get("id"),
                "name": fn.get("name"),
                "arguments": fn.get("arguments", "{}"),
            })
        if content:
            if not isinstance(content, str):
                content = json.dumps(content)
            items.append({"role": role, "content": content})
    out["input"] = items

    tools = []
    for tool in payload.get("tools") or []:
        fn = tool.get("function", tool)
        # /responses wants the function fields flat, not nested under "function".
        tools.append({
            "type": "function",
            "name": fn.get("name"),
            "description": fn.get("description", ""),
            "parameters": fn.get("parameters", {"type": "object", "properties": {}}),
        })
    if tools:
        out["tools"] = tools
    if payload.get("tool_choice") is not None:
        out["tool_choice"] = payload["tool_choice"]

    limit = payload.get("max_completion_tokens") or payload.get("max_tokens")
    if limit:
        # /responses rejects anything below 16 outright; clamp rather than let a
        # small caller-supplied cap fail the whole request.
        out["max_output_tokens"] = max(int(limit), MIN_OUTPUT_TOKENS)
    for passthrough in ("temperature", "top_p", "metadata"):
        if payload.get(passthrough) is not None:
            out[passthrough] = payload[passthrough]
    return out


def responses_to_chat(data, requested_model):
    """Translate a /responses body back into a chat.completion body."""
    text_parts = []
    tool_calls = []
    for item in data.get("output") or []:
        kind = item.get("type")
        if kind == "message":
            for chunk in item.get("content") or []:
                if chunk.get("type") in ("output_text", "text") and chunk.get("text"):
                    text_parts.append(chunk["text"])
        elif kind == "function_call":
            tool_calls.append({
                "id": item.get("call_id") or item.get("id"),
                "type": "function",
                "function": {
                    "name": item.get("name"),
                    "arguments": item.get("arguments", "{}"),
                },
            })
        # "reasoning" items carry no user-visible content; intentionally dropped.

    message = {"role": "assistant", "content": "".join(text_parts) or None}
    if tool_calls:
        message["tool_calls"] = tool_calls

    usage = data.get("usage") or {}
    prompt_tokens = usage.get("input_tokens", 0)
    completion_tokens = usage.get("output_tokens", 0)
    return {
        "id": data.get("id", ""),
        "object": "chat.completion",
        "created": data.get("created_at", int(time.time())),
        "model": requested_model or data.get("model", ""),
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": "tool_calls" if tool_calls else "stop",
            "logprobs": None,
        }],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": usage.get("total_tokens", prompt_tokens + completion_tokens),
        },
    }


def classify(status, body_text):
    """Return 'quota', 'concurrency', 'auth', 'ok' or 'error' for upstream."""
    if 200 <= status < 300:
        return "ok"
    if CONCURRENCY_RE.search(body_text):
        return "concurrency"
    if status == 401 or AUTH_RE.search(body_text):
        return "auth"
    if status in (429, 402, 403) or QUOTA_RE.search(body_text):
        if QUOTA_RE.search(body_text) or status in (402, 403):
            return "quota"
        # A bare 429 with no usable text: treat as concurrency, the safer guess -
        # a wrong lock costs 2h, a wrong retry costs seconds.
        return "concurrency"
    return "error"


def classify_openrouter(status, body_text):
    """Return 'ok', 'quota' (no credits), 'auth', 'transient' (rate limit or outage: wait and retry) or 'error'."""
    if 200 <= status < 300:
        return "ok"
    if status == 402 or (status == 403 and KEY_LIMIT_RE.search(body_text)):
        return "quota"
    if status == 401:
        return "auth"
    if status in (408, 429) or status >= 500 or (status == 404 and NO_PROVIDER_RE.search(body_text)):
        return "transient"
    return "error"


def counts_usage(path):
    """Whether path (without its /run/<id> prefix) is a chat-completions or completions call."""
    return path.replace("/v1", "", 1).split("?", 1)[0].rstrip("/") in USAGE_PATHS


def parse_usage(text):
    """The `usage` object of a reply: a plain JSON body's own, else the last server-sent-events chunk that has one."""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        return data["usage"] if isinstance(data.get("usage"), dict) else None
    usage = None
    for line in text.split("\n"):
        line = line.strip()
        if not line.startswith("data:"):
            continue
        try:
            chunk = json.loads(line[5:])
        except ValueError:
            continue   # [DONE]
        if isinstance(chunk, dict) and isinstance(chunk.get("usage"), dict):
            usage = chunk["usage"]
    return usage


def usage_counts(usage):
    """prompt, completion, cached and reasoning token counts of a `usage` object, null where it has none."""
    usage = usage if isinstance(usage, dict) else {}

    def pick(*names):
        for name in names:
            if usage.get(name) is not None:
                return usage[name]
        return None

    def detail(group, key):
        for name in group:
            if isinstance(usage.get(name), dict) and usage[name].get(key) is not None:
                return usage[name][key]
        return None

    return {
        "prompt_tokens": pick("prompt_tokens", "input_tokens"),
        "completion_tokens": pick("completion_tokens", "output_tokens"),
        "cached_tokens": detail(("prompt_tokens_details", "input_tokens_details"), "cached_tokens"),
        "reasoning_tokens": detail(("completion_tokens_details", "output_tokens_details"), "reasoning_tokens"),
    }


class KeyPool:
    """Pools API keys, locking them per (key, model).

    KIConnect meters message limits per model - nano allows 100/hour while
    codex allows 30/2h - so exhausting one model on a key says nothing about
    the others. Locking the whole key would idle it needlessly. The concurrency
    cap is different: that one is account-wide, so in-flight counts stay
    per-key.
    """

    def __init__(self, keys, lock_seconds, state_file, max_concurrent=3):
        self._lock = threading.Condition()
        self._keys = list(keys)
        self._locked_until = {}            # (key, model) -> unix ts
        self._inflight = {k: 0 for k in self._keys}
        self._lock_seconds = lock_seconds
        self._state_file = state_file
        self._max_concurrent = max_concurrent
        self._load()

    def _label(self, key):
        return key.split(":")[0][:8]

    def _load(self):
        if not self._state_file or not os.path.exists(self._state_file):
            return
        try:
            with open(self._state_file) as fh:
                saved = json.load(fh)
            by_label = {self._label(k): k for k in self._keys}
            for entry, until in saved.items():
                label, _, model = entry.partition("|")
                key = by_label.get(label)
                if key and until > time.time():
                    self._locked_until[(key, model)] = until
                    log(f"restored lock on {label}/{model or '*'} "
                        f"({int(until - time.time())}s remaining)")
        except Exception as exc:
            log(f"could not read state file: {exc}")

    def _save(self):
        if not self._state_file:
            return
        try:
            tmp = self._state_file + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(
                    {f"{self._label(k)}|{m}": v
                     for (k, m), v in self._locked_until.items()}, fh
                )
            os.replace(tmp, self._state_file)
        except Exception as exc:
            log(f"could not write state file: {exc}")

    def acquire(self, model="", timeout=None):
        """Block until a key is usable for `model`, then reserve a slot on it."""
        deadline = None if timeout is None else time.time() + timeout
        with self._lock:
            while True:
                now = time.time()
                candidates = [
                    k
                    for k in self._keys
                    if self._locked_until.get((k, model), 0.0) <= now
                    and self._inflight[k] < self._max_concurrent
                ]
                if candidates:
                    # Prefer the least busy key so load spreads across the pool.
                    key = min(candidates, key=lambda k: self._inflight[k])
                    self._inflight[key] += 1
                    return key
                waits = [
                    self._locked_until[(k, model)] - now
                    for k in self._keys
                    if self._locked_until.get((k, model), 0.0) > now
                ]
                if len(waits) == len(self._keys):
                    log(f"all {len(self._keys)} keys locked for {model}; "
                        f"soonest frees in {int(min(waits))}s")
                remaining = None if deadline is None else deadline - time.time()
                if remaining is not None and remaining <= 0:
                    raise TimeoutError("no key became available in time")
                self._lock.wait(timeout=min(5.0, remaining or 5.0))

    def release(self, key):
        with self._lock:
            self._inflight[key] = max(0, self._inflight[key] - 1)
            self._lock.notify_all()

    def locked_for(self, model=""):
        """Seconds until a key is usable for `model` again when every key is locked for it, else 0."""
        now = time.time()
        with self._lock:
            waits = [self._locked_until.get((k, model), 0.0) - now for k in self._keys]
        return int(min(waits)) if waits and min(waits) > 0 else 0

    def lock_out(self, key, model="", reason="quota exhausted"):
        with self._lock:
            self._locked_until[(key, model)] = time.time() + self._lock_seconds
            self._save()
            log(f"LOCKED {self._label(key)} for model {model or '*'} "
                f"({self._lock_seconds}s, {reason})")
            self._lock.notify_all()

    def status(self):
        now = time.time()
        with self._lock:
            out = {}
            for k in self._keys:
                locks = {
                    m: max(0, int(t - now))
                    for (kk, m), t in self._locked_until.items()
                    if kk is k and t > now
                }
                out[self._label(k)] = {"inflight": self._inflight[k],
                                       "locked": locks}
            return out


class RunWaits:
    """Per run, the time at least one of its requests was waiting for a key. Overlapping waits count
    once: the run is waiting, however many of its requests are."""

    def __init__(self):
        self._lock = threading.Lock()
        self._waiting = {}
        self._since = {}
        self._total = {}

    def begin(self, run):
        if not run:
            return
        with self._lock:
            if self._waiting.get(run, 0) == 0:
                self._since[run] = time.monotonic()
            self._waiting[run] = self._waiting.get(run, 0) + 1

    def end(self, run):
        if not run:
            return
        with self._lock:
            self._waiting[run] -= 1
            if self._waiting[run] == 0:
                self._total[run] = self._total.get(run, 0.0) + time.monotonic() - self._since.pop(run)

    def seconds(self, run):
        with self._lock:
            total = self._total.get(run, 0.0)
            if self._waiting.get(run, 0):
                total += time.monotonic() - self._since[run]
            return total


def split_run(path):
    """(run id or None, path without the /run/<id> prefix)."""
    m = RUN_PATH_RE.match(path)
    if not m:
        return None, path
    return m.group(1), m.group(2) or "/"


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] proxy: {msg}", flush=True)


class Handler(BaseHTTPRequestHandler):
    pool = None
    waits = RunWaits()
    upstream = UPSTREAM_DEFAULT
    max_attempts = 12
    provider = "kiconnect"
    provider_order = ()       # openrouter: the only endpoints a request may be served by, in order
    allowed_models = frozenset()   # when set, a model call for any other model is refused
    retry_seconds = 1800      # openrouter: how long one request waits out rate limits and outages
    usage_log = None          # --usage-log: the file every forwarded model call appends a line to
    usage_lock = threading.Lock()
    _usage_call = None        # set when a model call is forwarded (not refused): what its --usage-log line records

    def log_message(self, *args):
        pass  # our own logging only

    def do_GET(self):
        _, path = split_run(self.path)  # a run-scoped client asks the same endpoints
        if path.startswith("/_waits/"):
            run = path[len("/_waits/"):].strip("/")
            payload = json.dumps({"run": run, "seconds": round(self.waits.seconds(run), 3)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if path.rstrip("/") == "/_pool":
            payload = json.dumps(self.pool.status(), indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if path.rstrip("/") in ("", "/v1"):
            # the base URL itself: what sandbox.verify asks to see the proxy is reachable
            payload = json.dumps({"proxy": self.provider}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        self._proxy(b"")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self._proxy(self.rfile.read(length) if length else b"")

    def _proxy(self, body):
        self._usage_call = None
        run, path = split_run(self.path)
        suffix = path.replace("/v1", "", 1)
        if suffix.split("?", 1)[0].rstrip("/") not in FORWARDED.get(self.command, ()):
            log(f"refused {self.command} {self.path}: not a model API call")
            self._fail(403, "this proxy forwards model API calls only")
            return
        body, translate_back, requested_model = self._adapt_body(body)
        if self.allowed_models and self.command == "POST" and requested_model not in self.allowed_models:
            # the agent can reach this proxy with its own requests, so the lane's model is enforced here
            log(f"refused a request for model {requested_model!r}: not this lane's model")
            self._fail(403, "this proxy forwards its lane's model only")
            return
        if translate_back:
            # chat-completions in, /responses out; the reply is converted back
            # so the caller never sees the difference.
            suffix = "/responses"
        target = self.upstream.rstrip("/") + suffix
        started = time.monotonic()
        if self.usage_log and self.command == "POST" and counts_usage(path):
            self._usage_call = {"run_id": run, "path": path.split("?", 1)[0], "model": requested_model or None,
                                "started": started}
        attempt = 0
        transient = 0
        while attempt < self.max_attempts:
            attempt += 1
            if self.provider == "openrouter" and self.pool.locked_for(requested_model or ""):
                # Credits come back only when someone adds them: the agent is answered at once instead of
                # being held for the lock, and its lane waits (cli_failures, the orchestrator).
                self._fail(402, f"{NO_CREDITS_MESSAGE}; next try in "
                                f"{self.pool.locked_for(requested_model or '')}s")
                return
            self.waits.begin(run)
            try:
                key = self.pool.acquire(model=requested_model or "")
            except TimeoutError:
                self._fail(503, "no key available")
                return
            finally:
                self.waits.end(run)
            try:
                status, text, headers = self._forward(target, body, key)
            finally:
                self.pool.release(key)

            if translate_back and 200 <= status < 300:
                try:
                    text = json.dumps(responses_to_chat(json.loads(text), requested_model))
                except Exception as exc:
                    log(f"could not translate /responses reply: {exc}")

            if self.provider == "openrouter":
                verdict = classify_openrouter(status, text)
                if verdict == "ok":
                    served = SERVED_BY_RE.search(text[:20000])
                    log(f"{requested_model} served by {served.group(1) if served else 'an unnamed endpoint'}")
                if verdict == "transient" and time.monotonic() - started < self.retry_seconds:
                    # the provider's capacity, not the agent's work: waited out off the agent's clock
                    attempt -= 1
                    transient += 1
                    wait = min(60, 2 ** min(transient, 6))
                    log(f"{status} for {requested_model}; retry in {wait}s")
                    self.waits.begin(run)
                    try:
                        time.sleep(wait)
                    finally:
                        self.waits.end(run)
                    continue
                if verdict == "transient":
                    verdict = "error"
                if verdict == "quota":
                    self.pool.lock_out(key, requested_model or "", f"no credits ({status})")
                    self._fail(402, f"{NO_CREDITS_MESSAGE} ({status} upstream)")
                    return
            else:
                verdict = classify(status, text)
            if verdict == "quota":
                self.pool.lock_out(key, requested_model or "")
                continue                       # straight to another key
            if verdict == "auth":
                # Upstream rejects this key (401 / invalid_api_key). A retry
                # of the same key can never succeed; lock it out and rotate.
                self.pool.lock_out(key, requested_model or "", "key rejected upstream")
                continue
            if verdict == "concurrency":
                wait = min(30, 2 ** min(attempt, 4))
                log(f"concurrency cap on {key.split(':')[0][:8]}; retry in {wait}s")
                self.waits.begin(run)
                try:
                    time.sleep(wait)
                finally:
                    self.waits.end(run)
                continue
            self._respond(status, text, headers)
            return
        self._fail(503, f"exhausted {self.max_attempts} attempts across key pool")

    def _adapt_body(self, body):
        """Normalise the outgoing body.

        Returns (body, translate_response_back, requested_model).
        """
        if not body:
            return body, False, None
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return body, False, None
        if not isinstance(payload, dict):
            return body, False, None

        model = payload.get("model", "")
        is_chat = "chat/completions" in self.path

        stripped = [field for field in SERVER_SIDE_FIELDS if payload.pop(field, None) is not None]
        if self.provider == "openrouter":
            stripped += [field for field in OPENROUTER_ROUTING_FIELDS if payload.pop(field, None) is not None]
        tools = payload.get("tools")
        if isinstance(tools, list):
            kept = [t for t in tools if isinstance(t, dict) and t.get("type", "function") in CLIENT_TOOL_TYPES]
            if len(kept) != len(tools):
                stripped.append(f"{len(tools) - len(kept)} server-side tool(s)")
                payload["tools"] = kept
        if stripped:
            log(f"stripped from a request for {model}: {', '.join(stripped)}")

        # Some OpenAI-compatible gateways (vllm behind a strict OpenAI-style
        # validator) reject non-string message content ("$.messages[N].content:
        # Invalid format for input"): tool-call history arrives with content
        # null or as a multimodal array, even empty ("[]"). Normalise to plain
        # strings before forwarding; array content that actually carries image
        # parts is left untouched so vision models keep working.
        mutated = bool(stripped)
        for message in payload.get("messages") or []:
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if content is None:
                message["content"] = ""
                mutated = True
            elif isinstance(content, list):
                has_image = any(
                    isinstance(part, dict)
                    and part.get("type") not in ("text", None)
                    for part in content
                )
                if not has_image:
                    message["content"] = "".join(
                        part.get("text", "") for part in content
                        if isinstance(part, dict)
                    )
                    mutated = True

        if self.usage_log and payload.get("stream") and counts_usage(split_run(self.path)[1]):
            # a server reports usage in a stream only when the request asks for it
            options = payload.get("stream_options")
            if not (isinstance(options, dict) and options.get("include_usage")):
                payload["stream_options"] = {**(options if isinstance(options, dict) else {}), "include_usage": True}
                mutated = True

        if self.provider == "openrouter":
            if self.provider_order:
                # the request may be served by the listed endpoints only, whatever it asked for itself
                order = list(self.provider_order)
                payload["provider"] = {"order": order, "only": order, "allow_fallbacks": True}
                mutated = True
            return (json.dumps(payload).encode("utf-8") if mutated else body), False, model

        if is_chat and needs_responses_api(model):
            payload.pop("stream", None)   # SSE is not emulated; force one-shot
            converted = chat_to_responses(payload)
            log(f"translating chat -> /responses for {model}")
            return json.dumps(converted).encode("utf-8"), True, model

        payload, changed = adapt_chat_request(payload, model)
        if changed or mutated:
            if changed:
                log(f"rewrote max_tokens -> max_completion_tokens for {model}")
            return json.dumps(payload).encode("utf-8"), False, model
        return body, False, model

    def _forward(self, target, body, key):
        req = urllib.request.Request(target, data=body or None, method=self.command)
        for name, value in self.headers.items():
            if name.lower() in ("host", "authorization", "content-length", "connection"):
                continue
            req.add_header(name, value)
        req.add_header("Authorization", f"Bearer {key}")
        if body:
            req.add_header("Content-Length", str(len(body)))
        # One line per upstream call: the client's own Authorization header
        # (truncated) alongside the pool key actually used. When a client
        # version sends its key through instead of trusting the rewrite, this
        # makes the mismatch immediately visible.
        client_auth = (self.headers.get("Authorization") or "").replace("Bearer ", "")[:8]
        pool_label = self.pool._label(key)
        # KICONNECT_PROXY_DEBUG=1: capture the full request/response exchange
        # for offline diagnosis (bodies can be hundreds of KB).
        dbg = None
        if os.getenv("KICONNECT_PROXY_DEBUG"):
            try:
                import datetime
                stamp = datetime.datetime.now().strftime("%H%M%S%f")
                dbg_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       "proxy_debug")
                os.makedirs(dbg_dir, exist_ok=True)
                with open(os.path.join(dbg_dir, f"{stamp}.req.json"), "wb") as fh:
                    fh.write(body or b"")
                dbg = (f"{stamp}.resp.txt", dbg_dir)
            except Exception as exc:
                log(f"debug capture failed: {exc}")
        try:
            with urllib.request.urlopen(req, timeout=900) as resp:
                text = resp.read().decode("utf-8", "replace")
                log(f"{self.command} {self.path} -> {resp.status} "
                    f"(client key {client_auth}... -> pool key {pool_label}...)")
                if dbg:
                    with open(os.path.join(dbg[1], dbg[0]), "w") as fh:
                        fh.write(text)
                return resp.status, text, dict(resp.headers)
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            log(f"{self.command} {self.path} -> {exc.code} "
                f"(client key {client_auth}... -> pool key {pool_label}...) "
                f"{text[:120]!r}")
            if dbg:
                with open(os.path.join(dbg[1], dbg[0]), "w") as fh:
                    fh.write(f"HTTP {exc.code}\n{text}")
            return exc.code, text, dict(exc.headers)
        except Exception as exc:
            log(f"{self.command} {self.path} -> upstream error: {exc}")
            return 502, f"proxy upstream error: {exc}", {}

    def _record_usage(self, status, text):
        """Append this request's line to the usage log; it never fails the request. Latency is the whole time the
        client waited, key waits and retries included."""
        call, self._usage_call = self._usage_call, None
        if call is None:
            return
        try:
            usage = parse_usage(text) if text is not None and 200 <= status < 300 else None
            line = json.dumps({
                "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds"),
                "run_id": call["run_id"],
                "path": call["path"],
                "model": call["model"],
                "status": status,
                "latency_seconds": round(time.monotonic() - call["started"], 3),
                **usage_counts(usage),
            })
            with self.usage_lock, open(self.usage_log, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception as exc:
            log(f"could not write the usage log: {exc}")

    def _respond(self, status, text, headers):
        self._record_usage(status, text)
        payload = text.encode("utf-8")
        self.send_response(status)
        ctype = headers.get("Content-Type", "application/json")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _fail(self, status, message):
        self._record_usage(status, None)
        payload = json.dumps({"error": {"message": message, "type": "proxy_error"}}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8817)
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--provider", choices=("kiconnect", "openrouter"), default="kiconnect")
    ap.add_argument("--upstream", default=None,
                    help="default: KICONNECT_UPSTREAM or KIConnect's API; OpenRouter's API with --provider openrouter")
    ap.add_argument("--provider-order", action="append", default=[],
                    help="openrouter: an endpoint allowed to serve the requests (repeatable, in order of "
                         "preference); no other endpoint is used")
    ap.add_argument("--allow-model", action="append", default=[],
                    help="a model id the proxy forwards (repeatable); requests for any other model are "
                         "refused. Default: any model")
    ap.add_argument("--retry-seconds", type=int, default=1800,
                    help="openrouter: how long one request waits out rate limits and outages")
    ap.add_argument("--lock-seconds", type=int, default=7200, help="lock duration after quota exhaustion")
    ap.add_argument("--max-concurrent", type=int, default=3, help="per-key concurrent request cap")
    ap.add_argument("--state-file", default="kiconnect_pool_state.json")
    ap.add_argument("--usage-log", default=None,
                    help="append one JSON line per forwarded chat-completions or completions call to this file: "
                         "run id, model, status, latency and token counts. Default: none")
    ap.add_argument("--key", action="append", default=[],
                    help="repeatable; else KICONNECT_KEY1/2 (OPENROUTER_API_KEY with --provider openrouter) from env")
    args = ap.parse_args()

    keys = list(args.key)
    env_keys = ("OPENROUTER_API_KEY",) if args.provider == "openrouter" else \
        ("KICONNECT_KEY1", "KICONNECT_KEY2", "KICONNECT_API_KEY")
    if not keys:
        for var in env_keys:
            val = os.getenv(var)
            if val and val not in keys:
                keys.append(val)
    if not keys:
        sys.exit(f"no keys: pass --key or set {' / '.join(env_keys)}")
    upstream = args.upstream or (OPENROUTER_UPSTREAM if args.provider == "openrouter"
                                 else os.getenv("KICONNECT_UPSTREAM", UPSTREAM_DEFAULT))

    Handler.pool = KeyPool(keys, args.lock_seconds, args.state_file, args.max_concurrent)
    Handler.upstream = upstream
    Handler.provider = args.provider
    Handler.provider_order = tuple(e.strip() for item in args.provider_order for e in item.split(",") if e.strip())
    Handler.allowed_models = frozenset(m.strip() for item in args.allow_model for m in item.split(",") if m.strip())
    Handler.retry_seconds = args.retry_seconds
    Handler.usage_log = args.usage_log
    if args.usage_log:
        # a path that cannot be written stops the proxy now, not after a run's records are lost
        os.makedirs(os.path.dirname(os.path.abspath(args.usage_log)), exist_ok=True)
        open(args.usage_log, "a", encoding="utf-8").close()
    log(f"listening on {args.bind}:{args.port} -> {upstream} ({args.provider})")
    log(f"{len(keys)} key(s): {', '.join(k.split(':')[0][:8] for k in keys)}")
    log(f"lock={args.lock_seconds}s  max_concurrent={args.max_concurrent}/key")
    if Handler.provider_order:
        log(f"endpoints: {', '.join(Handler.provider_order)} only")
    if Handler.allowed_models:
        log(f"models: {', '.join(sorted(Handler.allowed_models))} only")
    if Handler.usage_log:
        log(f"usage log: {Handler.usage_log}")
    ThreadingHTTPServer((args.bind, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
