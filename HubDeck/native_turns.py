"""Read native rotary input from a stock HubDeck. Never set a binding or send an input."""
from collections import deque
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time

try:
    import websocket
except ImportError:  # Optional observer; other controls must keep working.
    websocket = None


ROTARY = re.compile(r"(?:dial(?:\.\d+)?|(?:knobs|rollers)\.\d+)\Z")
PROFILE = re.compile(r"[a-zA-Z0-9_-]{1,100}\Z")
TTL = .75


def is_system_turn(binding):
    if not isinstance(binding, dict):
        return False
    p = binding.get("params") or {}
    if not isinstance(p, dict):
        return False
    action = binding.get("action")
    return ((action == "core.volume" and p.get("target", "system") == "system")
            or (action == "core.nowPlaying" and p.get("turn", "volume") == "volume"))


def binding_view(state, profiles, unassigned=None):
    """Ignore games and temporary draft previews; raw events carry no profile ID."""
    if not isinstance(state, dict) or state.get("playing") is not False or not state.get("onboarded"):
        return None
    pid = state.get("active")
    if not isinstance(pid, str) or not PROFILE.fullmatch(pid) or state.get("trying") or state.get("comparing"):
        return None
    try:
        with (profiles / (pid + ".json")).open("rb") as f:
            data = json.load(f)
        if data.get("id") != pid or not isinstance(data.get("controls"), dict):
            return None
        controls = data["controls"]
        if unassigned:
            # On Windows a stock system-volume binding would also write the mixer.
            # A missing binding or an explicitly empty action does nothing on a turn.
            b = controls.get(unassigned)
            free = unassigned not in controls or (isinstance(b, dict) and b.get("action") == "")
            return pid, frozenset([unassigned] if free else [])
        return pid, frozenset(k for k, b in controls.items() if ROTARY.fullmatch(k) and is_system_turn(b))
    except (OSError, ValueError, AttributeError):
        return None


class TurnSession:
    """Only release fresh turns bracketed by matching profile reads on this connection."""
    def __init__(self, profiles, deliver, unassigned=None):
        self.profiles, self.deliver = profiles, deliver
        self.unassigned = unassigned
        self.view = self.sent = None
        self.next_check = 0.
        self.pending = deque(maxlen=32)
        self.batch = []

    def request(self, now):
        if self.sent is not None or (not self.pending and now < self.next_check):
            return False
        self.batch, self.sent = list(self.pending), now
        self.pending.clear()
        return True

    def receive(self, msg, now):
        if not isinstance(msg, dict):
            return
        if msg.get("event") == "state" and self.sent is not None:
            new = binding_view(msg.get("state"), self.profiles, self.unassigned)
            for at, view, control, ticks in self.batch:
                if new and view == new and control in new[1] and 0 <= now - at < TTL:
                    self.deliver(at, control, ticks)
            self.view, self.batch, self.sent, self.next_check = new, [], None, now + 2
        elif msg.get("event") == "input" and msg.get("kind") == "turn":
            control, ticks = msg.get("control"), msg.get("value")
            if not isinstance(control, str) or not ROTARY.fullmatch(control) or type(ticks) is not int:
                return
            if self.view and control in self.view[1] and 0 < abs(ticks) <= 32:
                self.pending.append((now, self.view, control, ticks))
            else:
                # Learn an auto-switched profile without assigning this ambiguous turn to it.
                self.next_check = 0.


def available_listener(port):
    # HubDeck 0.2.5 has a single WS recipient named "api". Do not take a
    # possibly occupied slot. HTTP clients (including its CLI) use another port.
    if sys.platform == "win32":
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        script = (f"$r=@(Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort {int(port)} "
                  "-ErrorAction SilentlyContinue); if ($r | Where-Object State -eq Established) {exit 1}; "
                  "$l=@($r | Where-Object State -eq Listen); "
                  "if ($l.Count -eq 1 -and (Get-Process -Id $l[0].OwningProcess -ErrorAction SilentlyContinue).ProcessName "
                  "-eq 'hubdeck') {exit 0}; exit 1")
        return subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", script],
                              capture_output=True, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW).returncode == 0
    result = subprocess.run(["/usr/sbin/lsof", "-nP", "-a", f"-iTCP@127.0.0.1:{port}", "-FpcT"],
                            capture_output=True, timeout=3)
    fields = result.stdout.splitlines()
    return (result.returncode == 0 and not result.stderr and b"TST=ESTABLISHED" not in fields
            and b"TST=LISTEN" in fields and b"chubdeck" in [f.lower() for f in fields])


class NativeTurns:
    def __init__(self, hub_dir, enabled_file, deliver, stop, logger):
        self.hub = Path(hub_dir)
        self.enabled, self.deliver, self.stop, self.log = enabled_file, deliver, stop, logger

    def mode(self):
        try:
            selection = self.enabled.read_text().strip()
        except OSError:
            return None
        if sys.platform == "darwin" and selection == "stock-volume":
            return selection
        if sys.platform == "win32" and ROTARY.fullmatch(selection):
            return selection
        return None

    def _listen(self, port, token, mode):
        # Open the socket ourselves: no proxy, redirects or non-loopback credentials.
        with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
            ws = websocket.WebSocket()
            try:
                ws.connect(f"ws://127.0.0.1:{port}", socket=sock, timeout=2, redirect_limit=0)
                ws.settimeout(.25)
                ws.send(json.dumps({"event": "register", "plugin": "api", "token": token}))
                session = TurnSession(self.hub / "profiles", self.deliver,
                                      None if mode == "stock-volume" else mode)
                ready = yielded = False
                last_wall = time.time()
                while not self.stop.is_set() and self.mode() == mode:
                    now, wall = time.monotonic(), time.time()
                    if not 0 <= wall - last_wall <= 3:
                        return  # Drop socket buffers across sleep or a stalled observer.
                    last_wall = wall
                    if not yielded and session.sent is not None and now - session.sent > 2:
                        # A newer API client may have taken the slot. Do not re-register
                        # or close its upstream recipient by closing our socket immediately.
                        yielded = True
                        self.log.info("HubDeck native turns paused: no reply from the API recipient")
                    if not yielded and session.request(now):
                        ws.send('{"event":"getState"}')
                    try:
                        raw = ws.recv()
                    except websocket.WebSocketTimeoutException:
                        continue
                    if not raw:
                        return
                    if yielded or not isinstance(raw, str) or len(raw) > 1024 * 1024:
                        continue
                    msg = json.loads(raw)
                    if isinstance(msg, dict) and msg.get("event") == "error":
                        raise ValueError("HubDeck refused API registration")
                    session.receive(msg, time.monotonic())
                    if not ready and session.view:
                        ready = True
                        self.log.info("HubDeck native turn observer ready: %s; %d eligible rotaries",
                                      mode, len(session.view[1]))
            finally:
                ws.close(timeout=.3)

    def run(self):
        if websocket is None:
            self.log.warning("HubDeck native observer requires websocket-client in the controller runtime")
            return
        warned = None
        while not self.stop.is_set():
            try:
                mode = self.mode()
                if mode and (self.hub / "api-port").is_file():
                    port = int((self.hub / "api-port").read_text().strip())
                    if not 0 < port < 65536:
                        raise ValueError("Invalid HubDeck port")
                    if available_listener(port):
                        token = (self.hub / "api-token").read_text().strip()
                        if len(token) < 16:
                            raise ValueError("HubDeck API not ready")
                        self._listen(port, token, mode)
                        warned = None
                    elif warned != "busy":
                        warned = "busy"
                        self.log.info("HubDeck native turns waiting for an available local WebSocket")
            except (OSError, ValueError, websocket.WebSocketException, subprocess.SubprocessError) as exc:
                if warned != type(exc).__name__:
                    warned = type(exc).__name__
                    self.log.info("HubDeck native turns unavailable (%s); will retry", warned)
            self.stop.wait(10)
