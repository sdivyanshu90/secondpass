"""Dependency-free client. Queued sends are bounded and best effort."""

import http.client
import json
import queue
import threading
import urllib.request
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter
from uuid import uuid4

MAX_BODY = 512 * 1024


def encode_batch(traces):
    if not 1 <= len(traces) <= 64:
        raise ValueError("Send between 1 and 64 traces")
    data = json.dumps(
        {"traces": traces}, allow_nan=False, separators=(",", ":")
    ).encode()
    if len(data) > MAX_BODY:
        raise ValueError("Trace batch exceeds 512 KiB")
    return data


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, endpoint, ingest_key, timeout=5):
        self.endpoint = endpoint.rstrip("/")
        self._key = ingest_key
        self.timeout = timeout
        self.opener = urllib.request.build_opener(NoRedirect)

    def send(self, *traces):
        return self._post(encode_batch(traces))

    def _post(self, data):
        request = urllib.request.Request(
            self.endpoint + "/api/traces",
            data=data,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + self._key,
            },
        )
        with self.opener.open(request, timeout=self.timeout) as response:
            result = response.read(4097)
            if len(result) > 4096:
                raise ValueError("Unexpected ingestion response")
            return json.loads(result)


class BufferedClient:
    def __init__(self, client, capacity=128):
        if not 1 <= capacity <= 4096:
            raise ValueError("Invalid buffer capacity")
        self.client = client
        self._queue = queue.Queue(capacity)
        self._closed = False
        self._lock = threading.Lock()
        self.dropped = self.failed = self.sent = 0
        self._worker = threading.Thread(target=self._flush, daemon=True)
        self._worker.start()

    def submit(self, trace):
        with self._lock:
            if self._closed:
                return False
            try:
                self._queue.put_nowait(encode_batch([trace]))
            except (queue.Full, ValueError, TypeError, RecursionError):
                self.dropped += 1
                return False
            return True

    def _flush(self):
        while True:
            try:
                item = self._queue.get(timeout=0.1)
            except queue.Empty:
                with self._lock:
                    if self._closed and self._queue.empty():
                        return
                continue
            try:
                self.client._post(item)
                self.sent += 1
            except (OSError, ValueError, TypeError, http.client.HTTPException):
                self.failed += 1

    def close(self, timeout=5):
        with self._lock:
            self._closed = True
        self._worker.join(timeout)
        return not self._worker.is_alive()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class Recording:
    """Capture a completed turn and nested spans without installing a framework hook.

    Create one Recording per turn and submit its trace after all child tasks finish.
    Application code explicitly chooses which inputs, outputs and messages to include.
    """

    def __init__(
        self, agent, session, *, trace_id=None, version="unknown", model="unknown"
    ):
        self._start = perf_counter()
        self._parent = ContextVar("secondpass_parent", default=None)
        self._lock = threading.Lock()
        self._spans = []
        self._fields = {
            "id": trace_id or uuid4().hex,
            "agent": agent,
            "session": session,
            "version": version,
            "model": model,
        }
        self.dropped_spans = 0

    @contextmanager
    def span(self, name, kind, *, inputs=None, retry=0):
        start = perf_counter()
        record = {
            "id": uuid4().hex[:16],
            "parent": self._parent.get(),
            "name": name,
            "kind": kind,
            "input": inputs,
            "output": None,
            "status": "ok",
            "retry": retry,
            "offset_ms": (start - self._start) * 1000,
            "duration_ms": 0,
        }
        with self._lock:
            captured = len(self._spans) < 256
            if captured:
                self._spans.append(record)
            else:
                self.dropped_spans += 1
        token = self._parent.set(record["id"] if captured else record["parent"])
        try:
            yield record
        except TimeoutError:
            record["status"] = "timeout"
            raise
        except BaseException:
            record["status"] = "error"
            raise
        finally:
            record["duration_ms"] = (perf_counter() - start) * 1000
            self._parent.reset(token)

    def finish(self, *, messages=(), **telemetry):
        reserved = set(telemetry) & (self._fields.keys() | {"spans", "duration_ms"})
        if reserved:
            raise ValueError("Recording owns its trace identity and timing")
        with self._lock:
            return (
                self._fields
                | telemetry
                | {
                    "messages": list(messages),
                    "spans": [s.copy() for s in self._spans],
                    "duration_ms": (perf_counter() - self._start) * 1000,
                }
            )
