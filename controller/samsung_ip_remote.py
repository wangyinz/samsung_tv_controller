"""Samsung consumer IP Remote. Standard library only; no SmartThings credentials."""
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import http.client
from http.client import HTTPSConnection
import ipaddress
import json
import os
from pathlib import Path
import re
import ssl
import tempfile
import threading
import time


class RemoteError(RuntimeError):
    """The message is safe for logs; request and response bodies are not."""


class Unavailable(RemoteError):
    """The request was not sent. A different reader/transport may be used."""


class PairRequired(Unavailable):
    pass


class Offline(Unavailable):
    """Transport failed before a write could have reached the TV."""


class Rejected(RemoteError):
    def __init__(self, code):
        self.code = code
        messages = {-32001: "Unsupported on this model", -32601: "Unavailable in this mode or model",
                    -32002: "TV refused this setting", -32003: "Invalid in current mode",
                    -32602: "TV rejected the parameter", -32004: "Batch requests not supported"}
        super().__init__(f"{messages.get(code, 'TV rejected command')} ({code})")


class Unconfirmed(RemoteError):
    """A write may have taken effect. Never replay it or fall through to another path."""


class InvalidValue(RemoteError):
    pass


def private_ip(address):
    ip = ipaddress.IPv4Address(address)
    if not any(ip in ipaddress.ip_network(net) for net in ("192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12")):
        raise ValueError("Enter the TV's private LAN IPv4 address")
    return str(ip)


def binding_id(config):
    """Never let a previous local pairing silently follow a rebind or a different cloud TV."""
    physical = config.get("tv_hdmi_edid_sha256")
    if not physical:
        target = config.get("hdmi_target")
        if not isinstance(target, dict):
            raise Unavailable("Bind the HDMI TV first")
        fields = ("path", "manufacturer", "product")
        if any(type(target.get(k)) not in (str, int) for k in fields):
            raise Unavailable("Bind the HDMI TV first")
        physical = [str(target[k]).casefold() for k in fields]
    if not physical or (isinstance(physical, list) and not all(physical)):
        raise Unavailable("Bind the HDMI TV first")
    address = config.get("smartthings_device_id") if config.get("control_method") == "smartthings" else config.get("tv_ip")
    return hashlib.sha256(json.dumps([physical, address], sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Pairing:
    host: str
    port: int
    pin: str
    token: str = field(repr=False)
    binding: str = field(repr=False)

    def __post_init__(self):
        if not isinstance(self.host, str) or private_ip(self.host) != self.host or self.port not in (1515, 1516):
            raise ValueError("Invalid TV address or port")
        if (not re.fullmatch("[0-9a-f]{64}", self.pin) or not isinstance(self.token, str)
                or not 1 <= len(self.token.strip()) <= 4096 or not self.binding):
            raise ValueError("Incomplete local pairing")

    @classmethod
    def load(cls, path, binding):
        try:
            value = cls(**json.loads(path.read_bytes()))
        except (TypeError, ValueError, OSError):
            raise PairRequired("Pair IP Remote first") from None
        if value.binding != binding:
            raise PairRequired("TV binding changed; pair IP Remote again")
        return value

    def save(self, path):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".ip-remote-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(vars(self), handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)


# The TV typically permits only one request at a time. Serialize the full
# read/adjust/write/verify sequence across this daemon and the local CLI.
_PROCESS_LOCK = threading.Lock()


@contextmanager
def exclusive(path, timeout=4):
    deadline = time.monotonic() + timeout
    if not _PROCESS_LOCK.acquire(timeout=timeout):
        raise Unavailable("IP Remote busy")
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with path.open("a+b") as handle:
            if os.name == "nt":
                import msvcrt
                if handle.tell() == 0:
                    handle.write(b"x")
                    handle.flush()
                handle.seek(0)
                def lock():
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                def lock():
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            while True:
                try:
                    lock()
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise Unavailable("Another local TV request is still running") from None
                    time.sleep(.04)
            yield
    finally:
        _PROCESS_LOCK.release()


def decode(raw, paired):
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError):
        raise RemoteError("Invalid IP Remote response") from None
    if not isinstance(data, dict):
        raise RemoteError("Invalid IP Remote envelope")
    error = data.get("error")
    if error is None and "result" not in data and "code" in data:
        error = data
    if error is not None:
        code = error.get("code") if isinstance(error, dict) else None
        if type(code) is not int:
            raise RemoteError("Unknown IP Remote error")
        if code == -32010 or (code == -32700 and paired):
            raise PairRequired("TV refused local authorization; run Pair again")
        raise Rejected(code)
    if (data.get("id", 1) not in (1, "1") or data.get("jsonrpc", "2.0") != "2.0"
            or "result" not in data):
        raise RemoteError("Unmatched IP Remote response")
    return data["result"]


class Transport:
    def __init__(self, host, port, pairing=None):
        self.host = private_ip(host)
        if port not in (1515, 1516):
            raise ValueError("IP Remote port must be 1516 or 1515")
        self.port, self.pairing = port, pairing
        # Samsung panels use self-signed certificates. Trust the peer approved on
        # screen at first pairing, then pin its exact DER certificate before any POST.
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.context.check_hostname = False
        self.context.verify_mode = ssl.CERT_NONE

    def call(self, method, params=None, *, allowed, timeout=2.5):
        pairing = method == "createAccessToken"
        if not pairing and self.pairing is None:
            raise PairRequired("IP Remote not paired")
        if not allowed():
            raise Unavailable("TV is no longer eligible")
        connection = HTTPSConnection(self.host, self.port, timeout=timeout, context=self.context)
        connection.auto_open = 0
        sent = False
        try:
            connection.connect()
            cert = connection.sock.getpeercert(binary_form=True)
            if not cert:
                raise PairRequired("Missing TV certificate")
            pin = hashlib.sha256(cert).hexdigest()
            body = {"jsonrpc": "2.0", "id": 1, "method": method}
            if not pairing:
                if self.pairing.pin != pin or (self.host, self.port) != (self.pairing.host, self.pairing.port):
                    raise PairRequired("TV certificate or address changed; verify the TV and pair again")
                body["params"] = {**(params or {}), "AccessToken": self.pairing.token}
            if not allowed():
                raise Unavailable("TV is no longer eligible")
            sent = True
            connection.request("POST", "/", json.dumps(body, allow_nan=False).encode(), {
                "Content-Type": "application/json", "Accept": "application/json", "Connection": "close"})
            response = connection.getresponse()
            if response.status in (401, 403):
                raise PairRequired("TV authorization denied; pair again")
            if response.status != 200:
                raise RemoteError(f"IP Remote returned HTTP {response.status}")
            raw = response.read(65537)
            if len(raw) > 65536:
                raise RemoteError("IP Remote response too large")
            result = decode(raw, not pairing)
            if pairing:
                token = result.get("AccessToken") if isinstance(result, dict) else None
                if not isinstance(token, str) or not token.strip():
                    raise PairRequired("No pairing approval received")
                return pin, token
            return result
        except (Unavailable, Rejected):
            raise
        except (OSError, http.client.HTTPException, RemoteError) as exc:
            if params and sent:
                raise Unconfirmed("IP Remote write unconfirmed; not retried") from None
            if isinstance(exc, RemoteError):
                raise
            raise Offline(f"TV connection failed ({type(exc).__name__})") from None
        finally:
            connection.close()


@dataclass(frozen=True)
class Setting:
    field: str
    low: int = 0
    high: int = 0
    choices: tuple = ()
    method: str = ""

    @property
    def rpc(self):
        return self.method or self.field + "Control"

    def value(self, raw, *, writing=False):
        if self.choices:
            if not isinstance(raw, str) or not raw.strip() or len(raw) > 100 or not raw.isprintable():
                raise InvalidValue("Missing or unknown mode")
            for option in self.choices:
                if raw.casefold() == option.casefold():
                    return option
            if not writing:
                return raw  # Model-specific readout, not permission to send it.
            raise InvalidValue("Expected one of: " + ", ".join(self.choices))
        if isinstance(raw, str) and re.fullmatch(r"-?[0-9]{1,4}", raw):
            raw = int(raw)
        if type(raw) is not int or not self.low <= raw <= self.high:
            raise InvalidValue(f"Expected an integer from {self.low} to {self.high}")
        return raw


# Use the TV's modern *menu* names. Older protocol terminology is misleading.
# Bounds are conservative consumer-TV limits, not advertised capabilities.
SETTINGS = {
    "brightness": Setting("backlight", 0, 50),
    "contrast": Setting("contrast", 0, 50),
    "sharpness": Setting("sharpness", 0, 20),
    "color": Setting("color", 0, 50),
    "tint": Setting("tint", -15, 15),
    "shadowDetail": Setting("brightness", -5, 5),
    "gammaBT1886": Setting("gamma.BT1886", -3, 3),
    "volume": Setting("volume", 0, 100, method="directVolumeControl"),
    "mute": Setting("mute", choices=("muteOff", "muteOn")),
    "colorTone": Setting("colorTone", choices=("Cool", "Standard", "Warm1", "Warm2")),
    "contrastEnhancer": Setting("contrastEnhancer", choices=("Off", "Low", "High")),
    "peakBrightness": Setting("peakBrightness", choices=("Off", "Medium", "High")),
    "hdrToneMapping": Setting("HDRToneMapping", choices=("Static", "Active")),
    "motion": Setting("autoMotionPlus", choices=("Off", "Auto", "Custom")),
    "applyPictureSettings": Setting("applyPictureSettings", choices=("CurrentSource", "AllSources")),
    "speaker": Setting("speakerSelect", choices=("Internal", "External", "AudioOut/Optical")),
    "picture": Setting("pictureMode", choices=("Standard", "Movie", "FilmmakerMode", "Dynamic", "Eco",
                                                 "Entertainment", "StandardPC", "StandardPCHDR", "DynamicPCHDR")),
    "sound": Setting("soundMode", choices=("Standard", "Amplify", "AdaptiveSound", "Game")),
    "source": Setting("inputSource", choices=("TV", "HDMI1", "HDMI2", "HDMI3", "HDMI4", "HDMI5")),
    **{key: Setting(key, choices=("Off", "On")) for key in
       ("autoHDRRemastering", "brightnessOptimization", "motionLighting", "autoPowerSaving", "energySavingSolution")},
}
VIDEO_FIELDS = ("brightness", "contrast", "sharpness", "color", "tint")
TV_FIELDS = ("pictureMode", "soundMode", "inputSource", "speakerSelect", "volume", "mute")
REMOTE_KEYS = {
    "up": "cursorUp", "down": "cursorDn", "left": "cursorLeft", "right": "cursorRight",
    "enter": "enter", "back": "return", "exit": "exit", "menu": "menu", "home": "firstScreen",
    "play": "play", "pause": "pause", "stop": "stop", "rewind": "rewind", "fastForward": "fastforward",
    "caption": "caption", "dash": "dash", "red": "red", "green": "green", "yellow": "yellow", "blue": "blue",
    **{str(n): f"number{n}" for n in range(10)},
}


def filtered(result, fields):
    if not isinstance(result, dict):
        raise RemoteError("Invalid TV state")
    return {key: result[key] for key in fields if key in result and type(result[key]) in (str, int, bool)
            and len(str(result[key])) <= 128 and str(result[key]).isprintable()}


class Remote:
    """One endpoint, one pairing, and a serialized lane for CLI, mixer and plugin."""

    def __init__(self, path, binding, connected, *, transport=None):
        self.path, self.binding, self.connected = Path(path), binding, connected
        self.lock_path = self.path.with_suffix(".lock")
        self._transport = transport
        self._injected = transport is not None
        self._generation = None
        self.retry_after = 0.

    def pair(self, host, port=1516, *, approve):
        host = private_ip(host)
        with exclusive(self.lock_path):
            wire = Transport(host, port)
            pin, token = wire.call("createAccessToken", allowed=self.connected, timeout=40)
            candidate = Pairing(host, port, pin, token, self.binding)
            wire.pairing = candidate
            state = filtered(wire.call("getTVStates", allowed=self.connected), TV_FIELDS)
            if not state:
                raise RemoteError("Pairing returned no TV state; existing pairing kept")
            try:
                info = filtered(wire.call("getDeviceInformation", allowed=self.connected), ("modelID", "FWVersion"))
            except (Rejected, Unavailable):
                info = {}
            if not approve(host, pin, info, state) or not self.connected():
                raise RemoteError("Pairing not saved")
            candidate.save(self.path)
            self._generation = None
            self.retry_after = 0.
            return {"paired": True, "host": host, "port": port, **info}

    def forget(self):
        with exclusive(self.lock_path):
            self.path.unlink(missing_ok=True)
            self._generation = None
            self._transport = None

    @contextmanager
    def transaction(self, guard, timeout=4):
        with exclusive(self.lock_path, timeout):
            if not self._injected:
                try:
                    stat = self.path.stat()
                except OSError:
                    raise PairRequired("IP Remote pairing missing") from None
                gen = stat.st_ino, stat.st_mtime_ns, stat.st_size
                if gen != self._generation:
                    pairing = Pairing.load(self.path, self.binding)
                    self._transport = Transport(pairing.host, pairing.port, pairing)
                    self._generation = gen
                    self.retry_after = 0.
            if time.monotonic() < self.retry_after:
                raise Offline("IP Remote offline")
            def allowed():
                return self.connected() and guard()
            def call(method, params=None):
                if not allowed():
                    raise Unavailable("TV is no longer eligible")
                try:
                    return self._transport.call(method, params, allowed=allowed)
                except Offline:
                    # A blocked LAN should cost one timeout, not one per detent.
                    self.retry_after = time.monotonic() + 15
                    raise
            yield call

    def status(self, group="tv", *, guard=lambda: True):
        method, keys = {
            "tv": ("getTVStates", TV_FIELDS), "video": ("getVideoStates", VIDEO_FIELDS),
            "device": ("getDeviceInformation", ("modelID", "FWVersion")),
            "power": ("powerControl", ("power",)), "art": ("artModeControl", ("artMode",)),
            "channel": ("directChannelControl", ("atvDtv", "airCable", "channelNum")),
            "app": ("directAccessControl", ("applicationName",)),
        }[group]
        with self.transaction(guard) as call:
            return filtered(call(method), keys)

    @staticmethod
    def _read(call, spec):
        try:
            reply = call(spec.rpc)
        except Rejected as exc:
            if exc.code not in (-32601, -32001, -32003):
                raise
            reply = None
            if spec.field not in VIDEO_FIELDS + TV_FIELDS:
                raise
        value = reply.get(spec.field) if isinstance(reply, dict) else None
        if value is None and spec.field in VIDEO_FIELDS + TV_FIELDS:
            reply = call("getVideoStates" if spec.field in VIDEO_FIELDS else "getTVStates")
            value = reply.get(spec.field) if isinstance(reply, dict) else None
        return spec.value(value)

    def get(self, name, *, guard=lambda: True, timeout=4):
        with self.transaction(guard, timeout) as call:
            return self._read(call, SETTINGS[name])

    def change(self, name, *, value=None, delta=None, guard=lambda: True, expected=None, floor=None):
        """Set or adjust a readable value. Verify by a new GET, never by the setter echo."""
        spec = SETTINGS[name]
        if (value is None) == (delta is None):
            raise InvalidValue("Specify one value or one signed step count")
        if delta is not None and (spec.choices or type(delta) is not int or abs(delta) > 100):
            raise InvalidValue("Use a bounded integer step for a numeric control")
        if value is not None:
            value = spec.value(value, writing=True)
        with self.transaction(guard) as call:
            current = self._read(call, spec)
            if expected is not None and current != expected:
                raise InvalidValue("TV setting changed; preview again")
            target = value if delta is None else min(spec.high, max(spec.low, current + delta))
            if floor is not None and delta is not None and delta < 0:
                # A stale baseline must never raise the current TV volume on a decrease.
                target = max(target, min(current, floor))
            if target == current:
                return current
            call(spec.rpc, {spec.field: target})
            try:
                for delay in (.10, .35):
                    time.sleep(delay)
                    actual = self._read(call, spec)
                    if actual == target:
                        return actual
            except (RemoteError, OSError) as exc:
                raise Unconfirmed("Write sent; readback unavailable") from exc
            raise Unconfirmed(f"TV reports {actual}, requested {target}; not retried")

    def key(self, action, count=1, *, guard=lambda: True):
        if type(count) is not int or not 1 <= count <= 10:
            raise InvalidValue("Use one to ten key presses")
        if action in REMOTE_KEYS:
            method, params = "remoteKeyControl", {"remoteKey": REMOTE_KEYS[action]}
        elif action in ("channelUp", "channelDown", "volumeUp", "volumeDown"):
            method = ("channel" if action.startswith("channel") else "volume") + "UpDnControl"
            params = {"control": action.replace("Down", "Dn")}
        else:
            raise InvalidValue("Unknown remote key")
        with self.transaction(guard) as call:
            for index in range(count):
                try:
                    call(method, params)
                except (RemoteError, OSError) as exc:
                    if index:
                        raise Unconfirmed("Partial key sequence; not replayed") from exc
                    raise
        return {"sent": count, "key": action}

    def special(self, name, value, *, guard=lambda: True):
        """Explicit CLI-only commands, not Picture Off substitutes or startup actions."""
        if name == "app" and isinstance(value, str) and value.isprintable() and 0 < len(value) <= 80:
            method, params = "directAccessControl", {"applicationName": value}
        elif name == "power" and value in ("on", "off"):
            method, params = "powerControl", {"power": "powerOn" if value == "on" else "powerOff"}
        elif name == "art" and value in ("on", "off"):
            method, params = "artModeControl", {"artMode": "artModeOn" if value == "on" else "artModeOff"}
        else:
            raise InvalidValue("Invalid application or state")
        with self.transaction(guard) as call:
            call(method, params)
        return {"sent": name, "value": value, "verified": False}

    def inspect(self):
        """Read known getters only. A valid read is not evidence of write support."""
        found = {}
        for name, spec in SETTINGS.items():
            try:
                item = {"value": self.get(name)}
                if spec.choices:
                    item["candidates"] = list(spec.choices)
                else:
                    item["limits"] = [spec.low, spec.high]
                found[name] = item
            except (PairRequired, Unavailable):
                raise
            except RemoteError as exc:
                found[name] = {"error": str(exc)}
        return found


def configured(directory, config, connected, logger):
    path = Path(directory) / "ip-remote.json"
    if not path.is_file():
        return None
    try:
        binding = binding_id(config)
        Pairing.load(path, binding)
    except RemoteError as exc:
        logger.warning("IP Remote inactive: %s", exc)
        return None
    logger.info("IP Remote enabled for the bound HDMI TV")
    return Remote(path, binding, connected)


class VolumeAdapter:
    """Only the mixer uses this adapter; the picture hotkey keeps its original client."""
    ip_mixer = True

    def __init__(self, primary, remote, logger):
        self.primary, self.remote, self.log = primary, remote, logger

    def authorization_required(self):
        # The cloud's authorization state is unrelated to local pairing.
        return False

    def set_volume(self, value):
        return self.set_routed_volume(value, lambda: True)

    def set_routed_volume(self, value, current):
        return self.commit(value, None, None, current)[0]

    def send_volume_steps(self, steps, current):
        return self.commit(None, None, steps, current)[0]

    def commit(self, target, start, steps, current, *, floor=0):
        """Only an explicit slider target is absolute. Rebase keyboard batches on the TV."""
        try:
            if steps is not None or start is not None:
                delta = steps if steps is not None else target - start
                level = self.remote.change("volume", delta=max(-100, min(100, delta)), guard=current,
                                           floor=floor if steps is None else 0)
            else:
                level = self.remote.change("volume", value=target, guard=current)
            return True, level
        except (Unavailable, Rejected) as exc:
            self.log.info("IP Remote volume unavailable (%s); checking original client", exc)
        except (OSError, RemoteError) as exc:
            self.log.warning("IP Remote volume not confirmed (%s); no replay", type(exc).__name__)
            return False, None
        if not current() or not self.remote.connected():
            return False, None
        if steps is None:
            setter = getattr(self.primary, "set_routed_volume", None)
            if setter:
                return setter(target, current), None
            setter = getattr(self.primary, "set_volume", None)
            if setter:
                return setter(target), None
            if start is None:
                return False, None
            steps = target - start
        fallback = getattr(self.primary, "send_volume_steps", None)
        if fallback:
            return fallback(steps, current), None
        key = "KEY_VOLUP" if steps > 0 else "KEY_VOLDOWN"
        return (all(current() and self.remote.connected() and self.primary.send(key, plugin_guard=current)
                    for _ in range(min(abs(steps), 100))), None)
