"""Per-user management channel. Only the controller owns the integrated TV connection."""
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
from multiprocessing import AuthenticationError
from multiprocessing.connection import Client, Listener

from samsung_ip_remote import (Pairing, PairRequired, Remote, RemoteError, VolumeAdapter,
                               binding_id, private_ip)

FAMILY = "AF_PIPE" if os.name == "nt" else "AF_UNIX"
SESSION = "controller-console.json"


def _save(path, data):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".console-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def _read(path):
    try:
        data = json.loads(path.read_bytes())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _send(conn, data):
    conn.send_bytes(json.dumps(data, allow_nan=False).encode())


def _receive(conn, timeout):
    if not conn.poll(timeout):
        raise RemoteError("Controller response timed out; the command was not retried")
    data = json.loads(conn.recv_bytes(65536))
    if not isinstance(data, dict):
        raise RemoteError("Invalid controller response")
    return data


class Console:
    """Local client: no direct TV socket, TV credentials or imported daemon."""
    def __init__(self, root):
        self.path = Path(root) / SESSION

    def request(self, command, approve):
        session = _read(self.path)
        try:
            address = session["address"]
            if not isinstance(address, str) or (
                FAMILY == "AF_PIPE" and not address.startswith("\\\\.\\pipe\\")
            ) or (FAMILY == "AF_UNIX" and not Path(address).is_absolute()):
                raise ValueError("Not a local controller address")
            with Client(address, family=FAMILY, authkey=bytes.fromhex(session["key"])) as conn:
                _send(conn, command)
                reply = _receive(conn, 120)
                if "confirm" in reply:
                    _send(conn, {"approved": bool(approve(**reply["confirm"]))})
                    reply = _receive(conn, 10)
                if "error" in reply:
                    raise RemoteError(reply["error"])
                return reply["result"]
        except (OSError, EOFError, AuthenticationError, KeyError, ValueError, TypeError, AttributeError):
            raise RemoteError("Start or update Samsung TV Controller. No direct TV connection was attempted by the console.") from None


class ControllerService:
    def __init__(self, ctrl, cfg, root, connected, logger):
        self.ctrl, self.cfg, self.root = ctrl, cfg, Path(root)
        self.connected, self.log = connected, logger
        self.binding = binding_id(cfg)
        self.session = self.root / SESSION
        self.addr_file = self.root / "controller-lan.json"
        self.pair_file = self.root / "ip-remote.json"
        self.stop = threading.Event()
        self.listener = None
        self.thread = threading.Thread(target=self.run, name="TV-ControllerConsole", daemon=True)

    def allowed(self):
        return not self.stop.is_set() and self.connected()

    def endpoint(self):
        # Never import the standalone profile, or carry an endpoint across a TV rebind.
        cfg = self.cfg
        saved = _read(self.addr_file)
        try:
            prior = Pairing.load(self.pair_file, self.binding)
        except PairRequired:
            prior = None
        address = cfg.get("tv_ip")
        if cfg.get("control_method") == "smartthings" and saved.get("binding") == self.binding:
            address = saved.get("host") or address
        if not address and prior:
            address = prior.host
        if not address and cfg.get("volume_upnp_udn"):
            address = cfg.get("volume_upnp_ip")
        if not address:
            return None, None
        host = private_ip(address)
        return host, prior.port if prior and prior.host == host else 1516

    def _attach(self, remote):
        # Swap only the transport. Do not interrupt the picture state machine,
        # volume worker, the native observer, or an in-progress HubDeck session.
        self.ctrl.ip_remote = remote
        volume = self.ctrl.volume
        if volume is not None:
            with volume._lock:
                volume.tv = VolumeAdapter(self.ctrl.tv, remote, self.log) if remote else self.ctrl.tv
                if volume._reader is not None:
                    volume._reader.ip_remote = remote
                    volume._reader.retry_at.pop("IP Remote", None)

    def dispatch(self, request, approve):
        op = request.get("command")
        if op == "address":
            if self.cfg.get("control_method") != "smartthings":
                raise RemoteError("Change the TV address in the controller's LAN settings.")
            host = private_ip(request["address"])
            _save(self.addr_file, {"binding": self.binding, "host": host})
            return {"saved": True, "message": "Use Pair to confirm this TV. Existing pairing remains active until then."}
        if op == "forget":
            Remote(self.pair_file, self.binding, self.allowed).forget()
            self._attach(None)
            return {"forgotten": True}
        if not self.allowed():
            raise RemoteError("Connect the bound HDMI TV and restore its picture first.")
        if op == "pair":
            if request.get("address") is not None:
                raise RemoteError("Use Pair without an address; the controller selects the bound TV.")
            host, port = self.endpoint()
            if not host:
                raise RemoteError("SmartThings has no local address. Keep the existing controls, or use 10 to save the TV address once in the controller.")
            selected = request.get("port") or port
            if type(selected) is not int or selected not in (1515, 1516):
                raise RemoteError("Invalid IP Remote port")
            remote = Remote(self.pair_file, self.binding, self.allowed)
            result = remote.pair(host, selected, approve=approve)
            self._attach(remote)
            return result
        remote = self.ctrl.ip_remote
        if not remote:
            raise RemoteError("Optional IP Remote is not paired. The original TV controls remain available.")
        if op == "inspect":
            return remote.inspect()
        if op == "status":
            return remote.status(request["group"])
        if op == "key":
            return remote.key(request["name"], request["count"])
        if op in ("power", "art", "app"):
            return remote.special(op, request["value"])
        if op in ("get", "set", "adjust"):
            name = request["control"]
            if op == "get":
                return {name: remote.get(name)}
            kw = {"value" if op == "set" else "delta": request["value"]}
            return {name: remote.change(name, **kw), "verified": True}
        raise RemoteError("Unknown controller command")

    def serve(self, conn):
        def approve(host, pin, info, state):
            _send(conn, {"confirm": dict(host=host, pin=pin, info=info, state=state)})
            return _receive(conn, 60).get("approved") is True
        try:
            request = _receive(conn, 5)
            reply = {"result": self.dispatch(request, approve)}
        except RemoteError as exc:
            reply = {"error": str(exc)}
        except (ValueError, TypeError, KeyError, OSError):
            reply = {"error": "Invalid request or unavailable local controller data"}
        _send(conn, reply)

    def start(self):
        key = secrets.token_bytes(32)
        self.listener = Listener(family=FAMILY, authkey=key)
        try:
            _save(self.session, dict(address=self.listener.address, key=key.hex()))
            self.thread.start()
        except Exception:
            self.close()
            raise
        return self

    def run(self):
        while not self.stop.is_set():
            try:
                with self.listener.accept() as conn:
                    if not self.stop.is_set():
                        self.serve(conn)
            except (OSError, EOFError, AuthenticationError, ValueError):
                self.stop.wait(.1)
            except Exception as exc:
                self.log.warning("Controller console error (%s)", type(exc).__name__)
                self.stop.wait(.3)

    def close(self):
        self.stop.set()
        self.session.unlink(missing_ok=True)
        if self.listener:
            self.listener.close()


def start(ctrl, cfg, root, connected, logger):
    return ControllerService(ctrl, cfg, root, connected, logger).start()
