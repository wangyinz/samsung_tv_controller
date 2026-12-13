"""Verified hardware settings. Probe on explicit gestures only; never guess a range."""
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import urljoin

from .protocol import HARDWARE

# VESA MCCS continuous controls, and names understood by the pinned m1ddc.
VCP = {"brightness": (0x10, "luminance"), "contrast": (0x12, "contrast"),
       "red": (0x16, "red"), "green": (0x18, "green"), "blue": (0x1a, "blue"),
       "sharpness": (0x87, None)}
UPNP = {"brightness": "Brightness", "contrast": "Contrast", "sharpness": "Sharpness",
        "colorTemperature": "ColorTemperature", "red": "RedVideoGain", "green": "GreenVideoGain",
        "blue": "BlueVideoGain", "blackRed": "RedVideoBlackLevel",
        "blackGreen": "GreenVideoBlackLevel", "blackBlue": "BlueVideoBlackLevel"}


class Unsupported(ValueError):
    pass


class UnknownWrite(RuntimeError):
    pass


def adjust(name, value, low, high, step, ticks, write, reread, allowed):
    if not 0 <= low <= value <= high <= 65535 or not 0 < step <= high - low or (value - low) % step:
        raise Unsupported("Invalid control range")
    target = min(high - (high - low) % step, max(low, value + ticks * step))
    if target != value:
        if not allowed():
            raise RuntimeError("TV connection changed")
        # No fallback or automatic retry after any write, even when readback times out.
        try:
            write(target)
            value = reread()
            if value != target:
                raise UnknownWrite("TV did not confirm setting")
        except Exception as exc:
            raise UnknownWrite("Setting unconfirmed") from exc
    return {"caption": f"{name} {value} / {high}", "value": (value - low) / (high - low)}


def mac_ddc(cfg, api, root, control, ticks, allowed):
    name = VCP[control][1]
    if not name:
        raise Unsupported("No such m1ddc control")
    from volume_readback import helper_number
    tools = [root / "m1ddc", Path("/opt/homebrew/bin/m1ddc"), Path("/usr/local/bin/m1ddc")]
    tool = next((str(f) for f in tools if f.is_file()), None)
    if not tool:
        raise Unsupported("Install m1ddc")
    displays = [x for x in api.available_hdmi_tv_bindings() if x["edid_sha256"] == cfg["tv_hdmi_edid_sha256"]]
    if len(displays) != 1:
        raise Unsupported("No unique TV")
    args = [tool, "display", "basic={vendor}:{product}:{serial}".format(**displays[0])]
    maximum = helper_number(args + ["max", name], 2)
    def get():
        return helper_number(args + ["get", name], 2)
    def set_level(n):
        subprocess.run(args + ["set", name, str(n)], check=True, capture_output=True, timeout=2)
        time.sleep(.08)
    return adjust(HARDWARE[control], get(), 0, maximum, 1, ticks, set_level, get, allowed)


def upnp(cfg, control, ticks, allowed):
    from volume_readback import lan_host, RC, SOAP, endpoint, xml_request
    host = cfg.get("volume_upnp_ip") or cfg.get("tv_ip")
    url, udn = cfg.get("volume_upnp_description"), cfg.get("volume_upnp_udn")
    if not (host and url and udn):
        raise Unsupported("No bound renderer")
    host = lan_host(host)
    device = xml_request(url, host)
    base = device.findtext("{*}URLBase") or url
    endpoint(base, host)
    matches = []
    for renderer in device.iterfind(".//{*}device"):
        if ((renderer.findtext("{*}UDN") or "").strip().casefold() != udn.casefold()
                or not (renderer.findtext("{*}deviceType") or "").startswith("urn:schemas-upnp-org:device:MediaRenderer:")
                or "samsung" not in (renderer.findtext("{*}manufacturer") or "").lower()):
            continue
        for svc in renderer.findall("{*}serviceList/{*}service"):
            kind = svc.findtext("{*}serviceType") or ""
            if re.fullmatch(re.escape(RC) + r"[1-9]\d*", kind):
                matches.append((kind, svc))
    if len(matches) != 1:
        raise Unsupported("No unique bound renderer")
    kind, svc = matches[0]
    def field(key):
        path = svc.findtext("{*}" + key)
        if not path:
            raise Unsupported("Incomplete renderer description")
        result = urljoin(base, path)
        endpoint(result, host)
        return result
    schema = xml_request(field("SCPDURL"), host)
    path, prop = field("controlURL"), UPNP[control]
    actions = {a.findtext("{*}name") for a in schema.findall("{*}actionList/{*}action")}
    if not {"Get" + prop, "Set" + prop} <= actions:
        raise Unsupported("Unsupported picture control")
    ranges = [v.find("{*}allowedValueRange") for v in schema.findall("{*}serviceStateTable/{*}stateVariable")
              if v.findtext("{*}name") == prop]
    if len(ranges) != 1 or ranges[0] is None:
        raise Unsupported("No reported range")
    def command(value=None):
        action = ("Get" if value is None else "Set") + prop
        arg = "" if value is None else f"<Desired{prop}>{value}</Desired{prop}>"
        envelope = (f'<s:Envelope xmlns:s="{SOAP}"><s:Body><u:{action} xmlns:u="{kind}">'
                    f'<InstanceID>0</InstanceID>{arg}</u:{action}></s:Body></s:Envelope>')
        result = xml_request(path, host, envelope.encode(), kind + "#" + action)
        node = result.find(f"{{{SOAP}}}Body/{{{kind}}}{action}Response")
        if node is None:
            raise Unsupported("Missing renderer response")
        if value is None:
            return int(node.findtext("{*}Current" + prop, ""))
    bounds = [int(ranges[0].findtext("{*}" + k, default)) for k, default in
              (("minimum", ""), ("maximum", ""), ("step", "1"))]
    return adjust(HARDWARE[control], command(), *bounds, ticks, command, command, allowed)


def windows_ddc(cfg, api, control, ticks, allowed):
    # The original controller already isolates slow monitor calls in a child.
    args = [sys.executable, "-B", str(Path(api.__file__).resolve()), "--plugin-ddc", control, str(ticks)]
    if not allowed():
        raise RuntimeError("HDMI lost")
    try:
        result = subprocess.run(args, timeout=6, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired as exc:
        raise UnknownWrite("DDC timeout") from exc
    if result.returncode == 7:
        raise Unsupported("No hardware reply")
    if result.returncode:
        raise UnknownWrite("DDC update unconfirmed")
    try:
        return json.loads(result.stdout)
    except ValueError as exc:
        raise UnknownWrite("DDC reply lost") from exc


def windows_child(config, api, control, steps, allowed):
    if control not in VCP or abs(steps) > 32 or not allowed():
        return 7
    try:
        def operate(current, maximum, setter, getter):
            return adjust(HARDWARE[control], current, 0, maximum, 1, steps, setter, getter, allowed)
        print(json.dumps(api.native_ddc_feature(config, VCP[control][0], operate)))
        return 0
    except UnknownWrite:
        return 8
    except (ValueError, OSError):
        return 7


def hardware(cfg, api, root, control, ticks, allowed):
    if control in VCP and cfg.get("picture_ddc", True):
        try:
            if sys.platform == "darwin":
                return mac_ddc(cfg, api, root, control, ticks, allowed)
            return windows_ddc(cfg, api, control, ticks, allowed)
        except (ValueError, OSError, subprocess.TimeoutExpired):
            pass  # Read failed before any possible write.
    try:
        return upnp(cfg, control, ticks, allowed)
    except (OSError, ValueError) as exc:
        raise Unsupported(f"{HARDWARE[control]}: no TV control") from exc
