"""Trusted single-run adapter for a disposable, exclusive Xvfb and a synthetic app.

Embed in the device supervisor. Never open a default display or run user code here.
The supervisor supplies an explicit X connection and the current registration check.
"""

import io
import json
import secrets
import socketserver
import time
from datetime import UTC, datetime
from hashlib import sha256

from PIL import Image
from Xlib import XK, X
from Xlib.ext import xtest


def digest(data):
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def require(condition):
    if not condition:
        raise ValueError("Device refused")


class Controller:
    """A single serial server, one boot nonce, one runtime session and run."""

    def __init__(self, display, profile, enabled):
        self.display = display
        self.root = display.screen().root
        self.profile = {**profile, "instance": secrets.token_hex(32)}
        self.scope = {
            k: self.profile[k] for k in ("device", "application", "window", "revision", "instance")
        }
        self.scope.update(
            binding=digest(self.profile), classification="synthetic", policy="dedicated-display-v1"
        )
        self.enabled = enabled
        self.owner = None
        self.receipts = {}
        self.attempted = set()
        self.retired = False
        focus = display.get_input_focus().focus
        require(getattr(focus, "id", None) == self.profile["window"])
        focus.change_attributes(event_mask=X.FocusChangeMask | X.StructureNotifyMask)
        display.sync()
        self.serial = 0
        self.blocked = False

    def frame(self, deadline=None):
        display = self.display
        display.sync()
        while display.pending_events():
            event = display.next_event()
            if event.type in (X.FocusOut, X.DestroyNotify, X.UnmapNotify):
                self.retired = True
        require(not self.retired)
        focus = display.get_input_focus().focus
        require(getattr(focus, "id", None) == self.profile["window"])
        top = focus
        while (parent := top.query_tree().parent).id != self.root.id:
            top = parent
        visible = [
            w.id
            for w in self.root.query_tree().children
            if w.get_attributes().map_state == X.IsViewable
        ]
        require(visible == [top.id])
        geometry = top.get_geometry()
        root = self.root.get_geometry()
        w, h = root.width, root.height
        require(
            w <= 1920
            and h <= 1080
            and root.depth == 24
            and not (geometry.x or geometry.y or geometry.border_width)
            and (geometry.width, geometry.height) == (w, h)
        )
        require(not any(display.query_keymap()) and not self.root.query_pointer().mask)
        require(self.enabled() and (deadline is None or datetime.now(UTC) < deadline))
        pixels = self.root.get_image(0, 0, w, h, X.ZPixmap, 0xFFFFFFFF)
        buf = io.BytesIO()
        Image.frombytes("RGB", (w, h), pixels.data, "raw", "BGRX").save(buf, format="PNG")
        return {
            "serial": self.serial,
            "window": focus.id,
            "held": False,
            "sha256": sha256(buf.getvalue()).hexdigest(),
        }

    def inject(self, event, deadline):
        d = self.display
        if "key" in event:
            key = event["key"]
            require(len(key) == 1 and key in "abcdefghijklmnopqrstuvwxyz0123456789")
            symbol = XK.string_to_keysym(key)
            code = d.keysym_to_keycode(symbol)
            require(code and d.keycode_to_keysym(code, 0) == symbol)
            press, release = X.KeyPress, X.KeyRelease
        else:
            bounds = self.root.get_geometry()
            x, y = event["x"], event["y"]
            require(0 <= x < bounds.width and 0 <= y < bounds.height)
            require(self.enabled() and datetime.now(UTC) < deadline)
            xtest.fake_input(d, X.MotionNotify, x=x, y=y)
            press, release, code = X.ButtonPress, X.ButtonRelease, 1
        # Resolve the key or coordinates first. Both lookups may block. Never
        # withhold release once a press has been issued, even on revocation.
        require(self.enabled() and datetime.now(UTC) < deadline)
        try:
            xtest.fake_input(d, press, code)
        finally:
            xtest.fake_input(d, release, code)
            d.sync()

    def handle(self, message):
        req = message["request"]
        run = (req["session"], req["run"])
        require(self.enabled() and req["scope"] == self.scope and self.owner in (None, run))
        operation = digest(req)
        key = req["approval"]
        deadline = None
        if message["method"] == "apply":
            deadline = datetime.fromisoformat(req["deadline"])
            require(datetime.now(UTC) < deadline)
            require(not self.blocked and key not in self.attempted and len(self.attempted) < 8)
            self.attempted.add(key)
        else:
            require(message["method"] == "lookup")
            receipt = self.receipts[key]
            require(operation == receipt["operation"])
        d = self.display
        d.grab_server()
        try:
            before = self.frame(deadline)
            require(self.enabled() and before["sha256"] in self.profile["screens"].values())
            if message["method"] == "lookup":
                require(receipt["after"] == before)
                return {**receipt, "current": before}
            control = req["control"]
            if control is not None:
                require(self.owner == run and before == req["before"])
                expected = self.profile["controls"][req["action"]]
                require(
                    digest(expected) == digest(control)
                    and before["sha256"] == self.profile["screens"][expected["source"]]
                    and req["expected"] == self.profile["screens"][expected["target"]]
                )
            else:
                require(req["action"] is None and req["before"] is None and req["expected"] is None)
            require(self.enabled() and datetime.now(UTC) < deadline)
            self.owner = run
            self.blocked = True
            if control is not None:
                self.inject(control["event"], deadline)
                self.serial += 1
        finally:
            d.ungrab_server()
            d.sync()
        after = before
        if control is not None:
            until = time.monotonic() + 1.5
            while True:
                require(self.enabled() and time.monotonic() < until)
                d.grab_server()
                try:
                    after = self.frame()
                finally:
                    d.ungrab_server()
                    d.sync()
                if after["sha256"] == req["expected"]:
                    break
                require(after["sha256"] == before["sha256"])
                time.sleep(0.02)
        require(self.enabled())
        receipt = {
            "operation": operation,
            "instance": self.profile["instance"],
            "before": before,
            "after": after,
        }
        self.receipts[key] = receipt
        self.blocked = False
        return {**receipt, "current": after}


def server(controller):
    """Bind once under a supervisor-owned directory and restrictive umask."""

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.request.settimeout(3)
            try:
                raw = self.rfile.readline(4096)
                require(raw.endswith(b"\n"))
                message = json.loads(raw)
                result = controller.handle(message)
            except (ValueError, TypeError, IndexError, KeyError, RecursionError):
                result = {"error": "refused"}
            self.wfile.write(json.dumps(result).encode() + b"\n")

    return socketserver.UnixStreamServer(controller.profile["socket"], Handler)
