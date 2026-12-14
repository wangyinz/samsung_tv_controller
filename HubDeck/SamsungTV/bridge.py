"""Runs in the TV daemon. Only bounded, named actions cross the plugin boundary."""
import json
import os
from pathlib import Path
import re
import threading
import time
from urllib.parse import quote
import uuid

from .desktop import Desktop
from .picture import hardware, Unsupported, UnknownWrite
from .protocol import BUTTONS, DESKTOP, HARDWARE, IP_MODES, MODES, ROCKER, fresh, read, validate, write

KEYS = {"muteToggle": "KEY_MUTE", "menu": "KEY_MENU", "tools": "KEY_TOOLS",
        "home": "KEY_HOME", "enter": "KEY_ENTER", "exit": "KEY_EXIT", "back": "KEY_RETURN",
        "guide": "KEY_GUIDE", "info": "KEY_INFO", "list": "KEY_CH_LIST", "source": "KEY_SOURCE",
        "up": "KEY_UP", "down": "KEY_DOWN", "left": "KEY_LEFT", "right": "KEY_RIGHT"}
MEDIA = {"play": "KEY_PLAY", "pause": "KEY_PAUSE", "stop": "KEY_STOP", "previous": "KEY_REWIND",
         "next": "KEY_FF", "rewind": "KEY_REWIND", "fastForward": "KEY_FF",
         "channelUp": "KEY_CHUP", "channelDown": "KEY_CHDOWN"}
CYCLES = {
    "picture": ("samsungvd.pictureMode", "supportedPictureModes", "pictureMode", "setPictureMode"),
    "sound": ("samsungvd.soundMode", "supportedSoundModes", "soundMode", "setSoundMode"),
    "source": ("samsungvd.mediaInputSource", "supportedInputSourcesMap", "inputSource", "setInputSource"),
}
PAIRS = {"channel": ("channelDown", "channelUp"), "horizontal": ("left", "right"),
         "vertical": ("down", "up"), "tracks": ("previous", "next"), "seek": ("rewind", "fastForward")}


def feedback(text):
    return {"caption": text}


class Bridge:
    def __init__(self, ctrl, cfg, api, root, connected, off, operation_lock):
        self.ctrl, self.cfg, self.tv, self.api = ctrl, cfg, ctrl.tv, api
        self.root, self.connected, self.off, self.lock = Path(root), connected, off, operation_lock
        self.cloud = cfg["control_method"] == "smartthings"
        self.session = uuid.uuid4().hex
        self.desktop = Desktop(cfg, api)
        self.choices = {}
        self.last_ids = set()
        self.last_stamp = 0.
        self.request_version = None
        self.end = threading.Event()
        self.enabled = self.root / "hubdeck-plugin.enabled"
        self.thread = threading.Thread(target=self.run, name="TV-HubDeck", daemon=True)

    @property
    def ip(self):
        # The running controller can pair, replace or forget the transport.
        return getattr(self.ctrl, "ip_remote", None)

    def alive(self):
        return not self.end.is_set() and self.enabled.is_file()

    def _cloud_path(self):
        return "/devices/" + quote(self.cfg["smartthings_device_id"], safe="")

    def _status(self):
        with self.tv._lock:
            raw = self.tv._run(api_request=("GET", self._cloud_path() + "/status", None), timeout=4)
        return json.loads(raw)["components"]["main"]

    def _command(self, cap, method, args, count, allowed):
        if not 1 <= count <= 10:
            raise ValueError("Invalid command count")
        tv = self.tv
        with tv._lock:
            if not allowed():
                raise RuntimeError("Connection changed")
            tv._ensure_command_budget(count)
            commands = [dict(component="main", capability=cap, command=method, arguments=args)
                        for _ in range(count)]
            tv._plugin_guard = allowed
            try:
                tv._command_times.extend([time.monotonic()] * count)
                raw = tv._run(api_request=("POST", self._cloud_path() + "/commands",
                                           {"commands": commands}), timeout=5)
                return tv._command_receipt(raw, f"HubDeck {cap}.{method} x{count}", count)
            finally:
                tv._plugin_guard = None

    def _remote(self, action, count, allowed):
        if self.ip:
            from samsung_ip_remote import REMOTE_KEYS, Rejected, Unavailable
            try:
                if action in ("mute", "unmute", "muteToggle"):
                    old = self.ip.get("mute", guard=allowed)
                    mute = action == "mute" or (action == "muteToggle" and old == "muteOff")
                    if old not in ("muteOn", "muteOff"):
                        raise Unsupported("Mute state unavailable")
                    return self.ip.change("mute", value="muteOn" if mute else "muteOff",
                                          expected=old, guard=allowed)
                if action in REMOTE_KEYS or action in ("channelDown", "channelUp"):
                    return self.ip.key(action, count, guard=allowed)
            except (Unavailable, Rejected):
                # No write was accepted. Partial bursts and uncertain writes
                # raise Unconfirmed instead, and must not enter the fallback.
                if not allowed():
                    raise
        if not self.cloud:
            key = KEYS.get(action) or MEDIA.get(action)
            if not key:
                raise Unsupported("Requires SmartThings")
            for _ in range(count):
                if not allowed() or not self.tv.send(key, plugin_guard=allowed):
                    raise UnknownWrite("TV did not confirm")
            return "Sent"
        if action in KEYS:
            payload = {"x.com.samsung.tv.keyvalue": KEYS[action], "x.com.samsung.tv.keystatus": "pressAndRelease"}
            return self._command("execute", "execute", [self.tv.REMOTE_RESOURCE, payload], count, allowed)
        if action in ("mute", "unmute"):
            return self._command("audioMute", action, [], 1, allowed)
        if action in ("previous", "next"):
            return self._command("mediaTrackControl", action + "Track", [], count, allowed)
        if action in ("channelDown", "channelUp"):
            return self._command("tvChannel", action, [], count, allowed)
        if action in MEDIA:
            return self._command("mediaPlayback", action, [], count, allowed)
        raise Unsupported("Not available")

    def _ip_mode(self, context, control, ticks, allowed):
        if not self.ip:
            raise Unsupported("Pair IP Remote first")
        from samsung_ip_remote import SETTINGS
        options = SETTINGS[control].choices
        key = ("ip", context, control)
        prior, old, at = self.choices.get(key, (None, None, 0))
        valid = prior in options and fresh(at, 8)
        if ticks:
            if not valid:
                old = self.ip.get(control, guard=allowed)
            start = prior if valid else old
            index = options.index(start) if start in options else (-1 if ticks > 0 else 0)
            selected = options[(index + ticks) % len(options)]
            self.choices[key] = selected, old, time.time()
            return feedback(f"Press: {selected}")
        self.choices.pop(key, None)
        if valid:
            result = self.ip.change(control, value=prior, expected=old, guard=allowed)
        else:
            result = self.ip.get(control, guard=allowed)
        return feedback(f"{IP_MODES[control]}: {result}")

    def _ip_color_temperature(self, delta, allowed):
        from samsung_ip_remote import InvalidValue, SETTINGS, Unavailable

        try:
            current = self.ip.get("colorTone", guard=allowed)
        except InvalidValue as exc:
            raise Unavailable("Color tone readback unavailable") from exc
        if delta:
            choices = SETTINGS["colorTone"].choices
            if current not in choices:
                raise Unsupported(f"Color temperature {current} · preset unavailable")
            index = choices.index(current)
            selected = choices[min(len(choices) - 1, max(0, index + delta))]
            if selected != current:
                current = self.ip.change("colorTone", value=selected, expected=current, guard=allowed)
        return feedback(f"Color temperature {current} · IP")

    def _picture(self, control, delta, allowed, target):
        if target == "ip" and not self.ip:
            raise Unsupported("IP Remote unpaired • open TV controller settings")
        ip_error = None
        if self.ip:
            from samsung_ip_remote import SETTINGS, Unavailable, Rejected
            if control in SETTINGS or control == "colorTemperature":
                try:
                    if control == "colorTemperature":
                        return self._ip_color_temperature(delta, allowed)
                    spec = SETTINGS[control]
                    level = (self.ip.change(control, delta=delta, guard=allowed) if delta
                             else self.ip.get(control, guard=allowed))
                    return {"caption": f"{HARDWARE[control]} {level} · IP",
                            "value": (level - spec.low) / (spec.high - spec.low)}
                except Rejected as exc:
                    if exc.code not in (-32601, -32001):
                        # Do not try to work around a picture-mode lock.
                        raise Unsupported(str(exc)) from exc
                    ip_error = str(exc)
                except Unavailable as exc:
                    ip_error = str(exc)
        if target == "ip":
            raise Unsupported(f"IP Remote unavailable • {ip_error}" if ip_error
                              else "Control unavailable via IP Remote")
        if control in ("color", "tint", "shadowDetail", "gammaBT1886"):
            raise Unsupported(f"IP Remote unavailable • {ip_error}" if ip_error
                              else "Pair IP Remote for this TV control")
        if not allowed():
            raise Unsupported("TV unavailable")
        try:
            return hardware(self.cfg, self.api, self.root, control, delta, allowed)
        except Unsupported as exc:
            # hardware() only raises Unsupported before a write. An ambiguous
            # write/failed readback must never change a second target.
            if target != "auto" or control not in DESKTOP or not allowed():
                if ip_error:
                    raise Unsupported(f"IP Remote unavailable • {ip_error}") from exc
                if not self.ip:
                    raise Unsupported("TV control unavailable • pair IP Remote") from exc
                raise
            return self.desktop.apply(control, delta, allowed)

    def _mode(self, context, control, ticks, allowed):
        # A selection belongs to the provider whose options were previewed.
        # Never reinterpret an index on the other provider mid-gesture.
        self.choices = {key: preview for key, preview in self.choices.items()
                        if fresh(preview[-1], 8)}
        local = ("ip", context, control)
        cloud = (context, control)
        pending_local = local in self.choices and fresh(self.choices[local][-1], 8)
        pending_cloud = cloud in self.choices and fresh(self.choices[cloud][-1], 8)
        if self.ip and not pending_cloud:
            from samsung_ip_remote import Unavailable, Rejected
            try:
                return self._ip_mode(context, control, ticks, allowed)
            except (Unavailable, Rejected) as exc:
                if (isinstance(exc, Rejected) and exc.code not in (-32601, -32001)) or not self.cloud or control not in CYCLES:
                    raise Unsupported(str(exc)) from exc
        if pending_local:
            self.choices.pop(local, None)
            if not ticks:
                return feedback("Route changed • preview again")
        if not self.cloud or control not in CYCLES:
            raise Unsupported("Requires IP Remote")
        if not allowed():
            raise Unsupported("TV unavailable")
        cap, choices, current, command = CYCLES[control]
        status = self._status()
        disabled = status.get("custom.disabledCapabilities", {}).get("disabledCapabilities", {}).get("value") or []
        group = status.get(cap) or {}
        options = group.get(choices, {}).get("value") or []
        if not isinstance(options, list) or cap in disabled:
            raise Unsupported("Mode unavailable")
        values = {}
        for item in options:
            value = item.get("id") if isinstance(item, dict) else item
            if isinstance(value, str) and 0 < len(value) <= 100:
                values[value] = str(item.get("name") or value)[:40] if isinstance(item, dict) else value
        if not values:
            raise Unsupported("No modes reported")
        items = list(values)
        selected = group.get(current, {}).get("value")
        token = (context, control)
        prior, at = self.choices.get(token, (None, 0))
        pending = prior in values and fresh(at, 8)
        if ticks:
            first = prior if pending else selected
            index = items.index(first) if first in items else (-1 if ticks > 0 else 0)
            pick = items[(index + ticks) % len(items)]
            self.choices[token] = (pick, time.time())
            return feedback(f"Press: {values[pick]}")
        self.choices.pop(token, None)
        if not pending:
            return feedback(f"{MODES[control]}: {values.get(selected, 'turn to choose')}")
        self._command(cap, command, [prior], 1, allowed)
        return feedback(f"Sent: {values[prior]}")

    def _volume_turn(self, ticks, allowed):
        if not self.lock.acquire(blocking=False):
            return feedback("TV busy")
        try:
            if not allowed():
                return feedback("TV unavailable")
            volume = self.ctrl.volume
            marker = volume.plugin_steps(ticks) if volume else None
        finally:
            self.lock.release()
        if not marker:
            return feedback("TV volume busy")
        # The volume reader also uses the operation lock to check eligibility.
        # Leave it free while the existing volume worker completes the batch.
        session = getattr(volume, "_menu_session", None)
        if self.cloud and not self.ip and isinstance(session, str):
            return dict(caption=f"TV volume {ticks:+d}", volume_session=session, generation=marker[1] + 1)
        level = volume.plugin_level_after(marker) if isinstance(marker, tuple) else None
        if not allowed():
            return feedback("TV unavailable")
        if type(level) is int and 0 <= level <= 100:
            return dict(caption=f"TV volume {level}", value=level / 100)
        return feedback(f"TV volume {ticks:+d} • level unavailable")

    def execute(self, job):
        action, control, ticks, step = (job.get(k) for k in ("action", "control", "ticks", "step"))
        context = job.get("context")
        if (not validate(action, control, ticks, step) or not isinstance(context, str) or len(context) > 120
                or not fresh(job.get("at"), 2)):
            return feedback("Expired or invalid gesture")
        if not self.alive() or not self.connected():
            self.choices.clear()
            return feedback("TV HDMI disconnected")
        if action == "button" and control == "status":
            return feedback("Picture Off active" if self.off() else "TV linked • " +
                            ("IP Remote + " if self.ip else "") + self.cfg["control_method"])
        if action == "button" and control in ("blank", "wake"):
            if (control == "blank") == self.off():
                return feedback("Already requested")
            if self.lock.locked():
                return feedback("TV busy")
            ok = self.ctrl.blank("hubdeck") if control == "blank" else self.ctrl.wake("hubdeck", source="HubDeck")
            return feedback(BUTTONS[control] + (" sent" if ok else " unavailable"))
        if self.off():
            self.choices.clear()
            return feedback("Restore picture first")

        def allowed():
            return self.alive() and fresh(job["at"], 7) and not self.off() and self.connected()

        if action == "rocker" and control == "volume" and ticks:
            return self._volume_turn(ticks, allowed)
        if not self.lock.acquire(blocking=False):
            return feedback("TV busy")
        try:
            if not allowed():
                return feedback("TV unavailable")
            delta = min(32, max(-32, ticks * step))
            if action == "picture":
                target = job.get("target", "tv")
                if target not in ("auto", "tv", "ip"):
                    return feedback("Invalid picture target")
                return self._picture(control, delta, allowed, target)
            if action == "desktop" or control == "reset":
                return self.desktop.apply(control, delta, allowed)
            if action in ("mode", "ipMode"):
                view = job.get("view")
                if isinstance(view, str) and re.fullmatch("[0-9a-f]{32}", view):
                    # A profile may reuse the same physical control ID.
                    # Apply previews made in this appearance of the control only.
                    context = (context, view)
                return self._mode(context, control, ticks, allowed)
            if action == "rocker":
                if not ticks:
                    key = {"volume": "muteToggle", "channel": "list", "tracks": "pause",
                           "seek": "play"}.get(control, "enter")
                    self._remote(key, 1, allowed)
                    return feedback(BUTTONS[key] + " sent")
                key = PAIRS[control][int(ticks > 0)]
                count = min(abs(ticks), 10)
                self._remote(key, count, allowed)
                return feedback(f"{ROCKER[control]} {count if ticks > 0 else -count:+d}")
            self._remote(control, 1, allowed)
            return feedback(BUTTONS[control] + " sent")
        finally:
            self.lock.release()

    def poll(self):
        request = self.root / "plugin-request.json"
        stat = request.stat()
        version = stat.st_ino, stat.st_mtime_ns
        if version == self.request_version:
            return
        self.request_version = version
        job = read(request)
        rid = job.get("id")
        if (job.get("session") != self.session or not isinstance(rid, str)
                or not re.fullmatch("[0-9a-f]{32}", rid) or rid in self.last_ids):
            return
        try:
            if not fresh(job.get("at"), 2) or job["at"] < self.last_stamp:
                result = feedback("Expired gesture")
            else:
                if job["at"] > self.last_stamp:
                    self.last_ids.clear()
                self.last_stamp = job["at"]
                self.last_ids.add(rid)
                result = self.execute(job)
        except Unsupported as exc:
            result = feedback(str(exc)[:80])
        except Exception as exc:
            self.api.logger.warning("HubDeck action unconfirmed (%s); not replaying", type(exc).__name__)
            result = feedback("TV did not confirm")
        self.api.logger.info("HubDeck plugin: %s", result["caption"])
        write(self.root / "plugin-result.json", dict(result, session=self.session, id=rid))

    def run(self):
        next_beat = 0.
        path = self.root / "plugin-session.json"
        try:
            while not self.end.is_set():
                if not self.enabled.is_file():
                    if read(path).get("session") == self.session:
                        path.unlink(missing_ok=True)
                    self.choices.clear()
                    self.last_ids.clear()
                    self.last_stamp = 0.
                    self.session = uuid.uuid4().hex
                    next_beat = 0.
                    self.end.wait(2)
                    continue
                try:
                    if time.monotonic() >= next_beat:
                        write(path, dict(session=self.session, pid=os.getpid(), at=time.time()))
                        next_beat = time.monotonic() + 4
                    if (self.root / "plugin-request.json").is_file():
                        self.poll()
                except OSError:
                    self.end.wait(1)
                self.end.wait(.05)
        finally:
            if read(path).get("session") == self.session:
                path.unlink(missing_ok=True)

    def close(self):
        self.end.set()
        self.thread.join(2)
        if self.desktop.base is not None and self.connected() and not self.thread.is_alive():
            try:
                self.desktop.apply("reset", 0, self.connected)
            except Exception:
                self.api.logger.warning("Could not restore computer picture on shutdown")


def start(ctrl, config, api, root, connected, off, lock):
    bridge = Bridge(ctrl, config, api, root, connected, off, lock)
    bridge.thread.start()
    return bridge
