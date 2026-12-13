"""HubDeck native plugin. TV connections and authorization stay in the controller."""
from collections import deque
import json
import os
import re
import socket
import threading
import time
import uuid

if __package__:
    from .protocol import PLUGIN_ID, CATALOG, app_dir, read, write, fresh, validate
else:
    from protocol import PLUGIN_ID, CATALOG, app_dir, read, write, fresh, validate


def decode(event):
    kind, context, action = event.get("event"), event.get("context"), event.get("action")
    if kind not in ("dialRotate", "keyDown") or not isinstance(context, str) or len(context) > 120:
        return None
    if not isinstance(action, str) or action not in CATALOG:
        return None
    if kind == "dialRotate" and not re.fullmatch(r"dial(?:\.\d+)?|(?:knobs|rollers)\.\d+", context):
        return None
    settings = event.get("settings") or {}
    if not isinstance(settings, dict):
        return None
    control = settings.get("control", next(iter(CATALOG[action])))
    step = settings.get("step", 1)
    if isinstance(step, float) and step.is_integer():
        step = int(step)
    ticks = event.get("ticks") if kind == "dialRotate" else 0
    if (kind == "dialRotate" and not ticks) or not validate(action, control, ticks, step):
        return None
    target = settings.get("target", "auto") if action == "picture" else "auto"
    if target not in ("auto", "tv"):
        return None
    return dict(context=context, action=action, control=control, step=step, ticks=ticks, at=time.time(), target=target)


class Gestures:
    """Merge nearby turns only on the same control. A press is never a cancelled turn."""
    def __init__(self):
        self.items = deque()
        self.lock = threading.Condition()

    def add(self, job):
        with self.lock:
            if self.items and job["ticks"]:
                prev = self.items[-1]
                if (prev["ticks"] and 0 <= job["at"] - prev["at"] < .14
                        and job["at"] - prev["first"] < .45 and
                        all(job[k] == prev[k] for k in ("context", "action", "control", "step", "target"))):
                    job["ticks"] = max(-32, min(32, job["ticks"] + prev["ticks"]))
                    job["first"] = prev["first"]
                    self.items.pop()
                    if not job["ticks"]:
                        self.lock.notify()
                        return
            if len(self.items) < 16:
                job.setdefault("first", job["at"])
                self.items.append(job)
                self.lock.notify()

    def next(self, stop):
        with self.lock:
            while not stop.is_set():
                if not self.items:
                    self.lock.wait(.25)
                    continue
                job = self.items[0]
                if not fresh(job["at"], 2):
                    self.items.popleft()
                    continue
                if len(self.items) == 1 and job["ticks"]:
                    wait = min(job["first"] + .45, job["at"] + .14) - time.time()
                    if wait > 0:
                        self.lock.wait(wait)
                        continue
                return self.items.popleft()


def request(root, job, stop):
    info = read(root / "plugin-session.json")
    if not info.get("session") or not fresh(info.get("at"), 12):
        return {"caption": "Start TV controller"}
    rid = uuid.uuid4().hex
    write(root / "plugin-request.json", dict(job, session=info["session"], id=rid))
    deadline = time.monotonic() + 10
    while not stop.wait(.05) and time.monotonic() < deadline:
        reply = read(root / "plugin-result.json")
        if reply.get("session") == info["session"] and reply.get("id") == rid:
            return reply
        if read(root / "plugin-session.json").get("session") != info["session"]:
            return {"caption": "Controller restarted"}
    return {"caption": "No reply • not retried"}


def run():
    import websocket
    port = int(os.environ["HUBDECK_PORT"])
    if os.environ["HUBDECK_PLUGIN"] != PLUGIN_ID or not 0 < port <= 65535:
        raise ValueError("Not launched by HubDeck")
    root = app_dir()
    gestures, stop = Gestures(), threading.Event()
    with socket.create_connection(("127.0.0.1", port), timeout=4) as sock:
        ws = websocket.WebSocket()
        ws.connect(f"ws://127.0.0.1:{port}", socket=sock, timeout=4, redirect_limit=0)
        ws.settimeout(.5)
        ws.send(json.dumps(dict(event="register", plugin=PLUGIN_ID, token=os.environ.pop("HUBDECK_TOKEN"))))
        peer = root / "hubdeck-plugin-peer.json"
        ident = dict(server=port, client=sock.getsockname()[1], pid=os.getpid())
        write(peer, ident)

        def worker():
            while not stop.is_set():
                job = gestures.next(stop)
                if not job:
                    continue
                try:
                    result = request(root, job, stop)
                except OSError:
                    result = {"caption": "TV controller unavailable"}
                if stop.is_set():
                    return
                feedback = {"event": "showFeedback", "caption": str(result.get("caption", "TV"))[:90]}
                if type(result.get("value")) in (int, float) and 0 <= result["value"] <= 1:
                    feedback["value"] = result["value"]
                try:
                    ws.send(json.dumps(feedback))
                except (OSError, websocket.WebSocketException):
                    stop.set()

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        try:
            while not stop.is_set():
                try:
                    raw = ws.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                if not raw:
                    break
                if len(raw) > 65536:
                    continue
                event = json.loads(raw)
                if isinstance(event, dict) and (job := decode(event)):
                    gestures.add(job)
        finally:
            stop.set()
            thread.join(1)
            if read(peer) == ident:
                peer.unlink(missing_ok=True)
            ws.close(timeout=.3)


if __name__ == "__main__":
    run()
