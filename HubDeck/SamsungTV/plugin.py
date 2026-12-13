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
    from .protocol import PLUGIN_ID, CATALOG, PICTURE_CLICK_FIELDS, app_dir, read, write, fresh, validate
else:
    from protocol import PLUGIN_ID, CATALOG, PICTURE_CLICK_FIELDS, app_dir, read, write, fresh, validate


ROTARY = r"dial(?:\.\d+)?|(?:knobs|rollers)\.\d+"
ROTARY_CONTEXT = re.compile(rf"(?:{ROTARY})(?::(?:hold|double))?")


def decode(event):
    kind, context, action = event.get("event"), event.get("context"), event.get("action")
    if kind not in ("dialRotate", "keyDown") or not isinstance(context, str) or len(context) > 120:
        return None
    if not isinstance(action, str) or action not in CATALOG:
        return None
    if kind == "dialRotate" and not ROTARY_CONTEXT.fullmatch(context):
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
    target = settings.get("target", "tv") if action == "picture" else "tv"
    if target not in ("auto", "tv", "ip"):
        return None
    return dict(context=context, action=action, control=control, step=step, ticks=ticks, at=time.time(), target=target)


class HeldRotaries:
    """HubDeck 0.2.5 emits held turns on the base rotary context."""
    MAX_HOLD_SECONDS = 15

    def __init__(self):
        self.active = {}

    def route(self, event, now):
        context, kind = event.get("context"), event.get("event")
        if not isinstance(context, str):
            return event
        base, _, suffix = context.partition(":")
        if not ROTARY_CONTEXT.fullmatch(context):
            return event
        if kind in ("keyUp", "willAppear", "willDisappear"):
            self.active.pop(base, None)
        if kind == "keyDown" and suffix == "hold" and event.get("action") in ("picture", "desktop"):
            if decode(event):
                self.active[base] = (now + self.MAX_HOLD_SECONDS, event)
        elif kind == "dialRotate" and not suffix and base in self.active:
            deadline, hold = self.active[base]
            if now >= deadline:
                self.active.pop(base, None)
            else:
                return dict(event, context=hold["context"], action=hold["action"],
                            settings=hold.get("settings"))
        return event


class PictureClicks:
    """Keep the selected picture control for each visible rotary binding."""
    def __init__(self):
        self.selected = {}

    def reset(self, context):
        self.selected.pop(context, None)

    def apply(self, event, job):
        context = job["context"]
        if job["action"] != "picture" or ":" in context or not ROTARY_CONTEXT.fullmatch(context):
            return
        settings = event.get("settings") or {}
        controls = [job["control"]]
        for field in PICTURE_CLICK_FIELDS:
            control = settings.get(field)
            if isinstance(control, str) and control in CATALOG["picture"] and control not in controls:
                controls.append(control)
        if len(controls) == 1:
            self.reset(context)
            return
        binding = (tuple(controls), job["target"], job["step"])
        previous, index = self.selected.get(context, (None, 0))
        if previous != binding:
            index = 0
        if event["event"] == "keyDown":
            index = (index + 1) % len(controls)
        self.selected[context] = (binding, index)
        job["control"] = controls[index]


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
                        all(job.get(k) == prev.get(k)
                            for k in ("context", "view", "action", "control", "step", "target"))):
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

    def discard(self, context):
        """Drop turns which still await delivery when a control disappears."""
        with self.lock:
            self.items = deque(job for job in self.items if job["context"] != context)
            self.lock.notify_all()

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


def feedback_message(job, result):
    message = {"event": "showFeedback", "caption": str(result.get("caption", "TV"))[:90]}
    value = result.get("value")
    # HubDeck renders a numeric feedback value as a percentage. Picture
    # settings and PC offsets already have their real units in the caption.
    if job["action"] not in ("picture", "desktop") and type(value) in (int, float) and 0 <= value <= 1:
        message["value"] = value
    return message


def run():
    import websocket
    port = int(os.environ["HUBDECK_PORT"])
    if os.environ["HUBDECK_PLUGIN"] != PLUGIN_ID or not 0 < port <= 65535:
        raise ValueError("Not launched by HubDeck")
    root = app_dir()
    gestures, holds, stop = Gestures(), HeldRotaries(), threading.Event()
    clicks = PictureClicks()
    with socket.create_connection(("127.0.0.1", port), timeout=4) as sock:
        ws = websocket.WebSocket()
        ws.connect(f"ws://127.0.0.1:{port}", socket=sock, timeout=4, redirect_limit=0)
        ws.settimeout(.5)
        ws.send(json.dumps(dict(event="register", plugin=PLUGIN_ID, token=os.environ.pop("HUBDECK_TOKEN"))))
        peer = root / "hubdeck-plugin-peer.json"
        ident = dict(server=port, client=sock.getsockname()[1], pid=os.getpid())
        write(peer, ident)
        views = {}

        def worker():
            while not stop.is_set():
                job = gestures.next(stop)
                if not job:
                    continue
                if views.get(job["context"]) != job["view"]:
                    continue
                try:
                    result = request(root, job, stop)
                except OSError:
                    result = {"caption": "TV controller unavailable"}
                if stop.is_set():
                    return
                if views.get(job["context"]) != job["view"]:
                    continue
                feedback = feedback_message(job, result)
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
                try:
                    event = json.loads(raw)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(event, dict):
                    continue
                event = holds.route(event, time.monotonic())
                kind, context = event.get("event"), event.get("context")
                if kind in ("willAppear", "willDisappear") and isinstance(context, str):
                    gestures.discard(context)
                    clicks.reset(context)
                    if kind == "willAppear":
                        views[context] = uuid.uuid4().hex
                    else:
                        views.pop(context, None)
                elif job := decode(event):
                    clicks.apply(event, job)
                    job["view"] = views.setdefault(job["context"], uuid.uuid4().hex)
                    gestures.add(job)
        finally:
            stop.set()
            thread.join(1)
            if read(peer) == ident:
                peer.unlink(missing_ok=True)
            ws.close(timeout=.3)


if __name__ == "__main__":
    run()
