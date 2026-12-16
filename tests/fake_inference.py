"""A keyed gateway in front of a scripted inference service. Synthetic replies only."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock, Thread


def _refused(reason, param):
    """The inference service's 400 for a request field it cannot honour."""
    error = {"message": reason, "type": "invalid_request_error", "param": param}
    error.update(code="unsupported_field", polyagent={"reasons": [reason]})
    return 400, {"error": error}


# Its answers to `strict: true` on a tool definition and to `parallel_tool_calls: false`.
STRICT_REASON = (
    "tools[0].function.strict: true is not supported: no engine run has shown it honoured"
)
STRICT_REJECTED = _refused(STRICT_REASON, "tools[0].function.strict")
PARALLEL_REASON = "chat template: parallel_tool_calls false is not honoured"
PARALLEL_REJECTED = _refused(PARALLEL_REASON, "tools")


def chunk(delta=None, finish=None, **extra):
    return {"choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}], **extra}


def sse(*chunks, done=True):
    body = "".join("data: " + json.dumps(c, ensure_ascii=False) + "\n\n" for c in chunks)
    return body + ("data: [DONE]\n\n" if done else "")


def _usage(usage):
    return [{"choices": [], "usage": usage}] if usage else []


def text(answer, *, usage=None):
    return sse(
        chunk({"role": "assistant", "content": answer}), chunk(finish="stop"), *_usage(usage)
    )


def tool_call(
    arguments,
    *,
    name="read_document",
    call_id="call-1",
    finish="tool_calls",
    content=None,
    usage=None,
    pieces=1,
):
    """Stream one call with its arguments split into `pieces` fragments."""
    size = max(1, -(-len(arguments) // pieces))
    fragments = [arguments[i : i + size] for i in range(0, len(arguments), size)] or [""]
    first = {"index": 0, "id": call_id, "type": "function", "function": {"name": name}}
    deltas = [{"role": "assistant", "content": content, "tool_calls": [first]}]
    deltas += [{"tool_calls": [{"index": 0, "function": {"arguments": f}}]} for f in fragments]
    return sse(*(chunk(d) for d in deltas), chunk(finish=finish), *_usage(usage))


class FakeInference:
    """Answers GET models and streaming chat completions on loopback port 0.

    Each scripted reply is an SSE body or a (status, JSON body) pair. Request bodies
    of chat completions and their Authorization headers are recorded in order. With
    key None it plays the inference service itself, which accepts any request.
    """

    def __init__(self, key, model="local-agent", replies=(), *, path="/v1/chat/completions"):
        self.key, self.model = key, model
        self.replies = list(replies)
        self.requests = []
        self.auth = []
        self.model_auth = []
        self.discovery = []
        self.lock = Lock()
        self.held, self.release = Event(), Event()
        self._hold = False
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body, media="application/json"):
                data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", media)
                    self.send_header("Content-Length", str(len(data)))
                    if media == "text/event-stream" or status in (429, 503):
                        for name, value in getattr(fake, "route_headers", ()):
                            self.send_header(name, value)
                    self.end_headers()
                    if media == "text/event-stream" and getattr(fake, "cut", 0):
                        self.wfile.write(data[: fake.cut])
                        self.wfile.flush()
                        fake.held.set()
                        fake.release.wait(30)
                        data = data[fake.cut :]
                    self.wfile.write(data)
                except OSError:
                    pass  # The client was killed while the request was held.

            def authorized(self):
                if fake.key is None or self.headers.get_all("Authorization") == [
                    f"Bearer {fake.key}"
                ]:
                    return True
                self.reply(401, {"error": {"message": "authentication required"}})
                return False

            def do_GET(self):
                if self.path == "/v1/model/info" and hasattr(fake, "deployments"):
                    fake.discovery.append("Authorization" in self.headers)
                    if self.authorized():
                        self.reply(200, {"data": fake.deployments})
                    return
                if self.path != "/v1/models":
                    return self.reply(404, {"error": {"message": "not found"}})
                fake.model_auth.append("Authorization" in self.headers)
                if getattr(fake, "hold_list", False):
                    fake.held.set()
                    fake.release.wait(10)
                if self.authorized():
                    self.reply(200, {"object": "list", "data": [{"id": fake.model}]})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                if self.path != path:
                    return self.reply(404, {"error": {"message": "not found"}})
                if not self.authorized():
                    return
                with fake.lock:
                    fake.requests.append(json.loads(body))
                    fake.auth.append(self.headers.get("Authorization"))
                    scripted = fake.replies.pop(0) if fake.replies else None
                    hold, fake._hold = fake._hold, False
                if hold and not getattr(fake, "cut", 0):
                    fake.held.set()
                    fake.release.wait(30)
                if scripted is None:
                    self.reply(500, {"error": {"message": "no scripted reply"}})
                elif isinstance(scripted, tuple):
                    self.reply(*scripted)
                else:
                    self.reply(200, scripted, "text/event-stream")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        self._thread = Thread(target=self.server.serve_forever, daemon=True)

    def hold(self):
        """Keep the next chat request open after recording it, until `release` is set."""
        with self.lock:
            self.held.clear()
            self.release.clear()
            self._hold = True

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)
