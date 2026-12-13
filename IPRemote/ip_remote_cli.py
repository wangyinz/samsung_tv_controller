"""Interactive setup and typed commands for Samsung IP Remote."""
import argparse
import json
import os
from pathlib import Path
import shlex
import sys

from samsung_ip_remote import (InvalidValue, Remote, RemoteError, REMOTE_KEYS,
                               SETTINGS, binding_id, private_ip)


def root_dir():
    if sys.platform == "win32":
        return Path(os.environ["LOCALAPPDATA"]) / "QN990FController"
    return Path.home() / "Library/Application Support/QN990FController"


def make_remote(root, standalone=False):
    if standalone:
        # This is an independent manual CLI. Never borrow controller authorization.
        return Remote(root / "manual-ip-remote.json", "manual", lambda: True)
    if not (root / "QN990FController.py").is_file():
        raise RemoteError("Install the TV controller first, or use --standalone for a separate manual pairing.")
    sys.path.insert(0, str(root))
    import QN990FController as app
    cfg = app.load_config()
    check = app.hdmi_target_connected if sys.platform == "win32" else app.hdmi_tv_connected
    def allowed():
        try:
            state = json.loads((root / "status.json").read_bytes())
            return bool(state.get("running") and state.get("state") == "awake" and check(cfg))
        except (OSError, ValueError, AttributeError):
            return False
    return Remote(root / "ip-remote.json", binding_id(cfg), allowed)


def commands():
    p = argparse.ArgumentParser(prog="IP Remote", description=__doc__)
    p.add_argument("--standalone", action="store_true", help="Separate, manual pairing; no background controller or HDMI association")
    sub = p.add_subparsers(dest="command")
    pair = sub.add_parser("pair", help="Request on-screen approval and verify the TV")
    pair.add_argument("address", type=private_ip)
    pair.add_argument("--port", type=int, choices=(1516, 1515), default=1516)
    sub.add_parser("forget", help="Remove this computer's saved IP Remote pairing")
    sub.add_parser("inspect", help="Read controls available in the current viewing mode, without setting anything")
    status = sub.add_parser("status")
    status.add_argument("group", choices=("tv", "video", "power", "device", "app", "channel", "art"), default="tv", nargs="?")
    for action in ("get", "set", "adjust"):
        mode = sub.add_parser(action)
        mode.add_argument("control", choices=tuple(SETTINGS))
        if action != "get":
            mode.add_argument("value", type=int if action == "adjust" else str)
    key = sub.add_parser("key")
    key.add_argument("name", choices=(*REMOTE_KEYS, "volumeUp", "volumeDown", "channelUp", "channelDown"))
    key.add_argument("--count", type=int, default=1)
    for action in ("power", "art", "app"):
        mode = sub.add_parser(action)
        mode.add_argument("value", choices=None if action == "app" else ("on", "off"))
    sub.add_parser("controls", help="List known controls and conservative limits offline")
    return p


def yes(prompt):
    return input(prompt + " [y/N] ").strip().casefold() in ("y", "yes")


def execute(tv, args):
    action = args.command
    if action == "controls":
        return {k: list(v.choices) if v.choices else [v.low, v.high] for k, v in SETTINGS.items()}
    if action == "pair":
        if not tv.connected():
            raise RemoteError("Connect the bound HDMI TV and restore its picture first.")
        print("Use normal TV viewing. Enable IP Remote and Power On with Mobile in Network > Expert Settings.")
        print("Approve the incoming controller on the intended TV. Leave other TV screens untouched.")
        def approve(host, pin, info, state):
            print("Address:", host, "Device:", info or "TV did not report a model")
            print("Current TV state:", state)
            print("TV certificate SHA-256:", pin)
            return yes("Did you approve this exact TV and want to save this pairing?")
        return tv.pair(args.address, args.port, approve=approve)
    if action == "forget":
        if yes("Remove only this local IP Remote pairing?"):
            tv.forget()
            return {"forgotten": True}
        return {"forgotten": False}
    if not tv.connected():
        raise RemoteError("Start the controller, connect its bound HDMI TV and restore the picture first.")
    if action == "inspect":
        return tv.inspect()
    if action == "status":
        return tv.status(args.group)
    if action == "key":
        return tv.key(args.name, args.count)
    if action in ("power", "art", "app"):
        if action == "power" and not yes("This changes TV power, not Picture Off. Continue?"):
            return {"cancelled": True}
        return tv.special(action, args.value)
    name = args.control
    if action == "get":
        return {name: tv.get(name)}
    change = {"value": args.value} if action == "set" else {"delta": args.value}
    return {name: tv.change(name, **change), "verified": True}


def main(argv=None):
    parser = commands()
    args = parser.parse_args(argv)
    if args.command == "controls":
        print(json.dumps(execute(None, args), indent=2))
        return 0
    try:
        tv = make_remote(root_dir(), args.standalone)
        if args.command:
            result = execute(tv, args)
            print(json.dumps(result, indent=2))
            if args.command in ("pair", "forget") and not args.standalone:
                print("Restart Samsung TV Controller to reload the pairing.")
            return 0
        print("Samsung TV • IP Remote", "(manual profile)" if args.standalone else "(bound HDMI TV)")
        while True:
            print("\n1 Pair or replace pairing    2 Read TV status    3 Inspect controls")
            print("4 Read a setting    5 Adjust by steps    6 Set an exact value")
            print("7 Remote key    8 Forget pairing    9 Other command    0 Exit")
            try:
                choice = input("Choose: ").strip()
                if choice in ("", "0"):
                    return 0
                if choice == "1":
                    address = input("TV LAN IPv4: ").strip()
                    port = input("Port [1516; use 1515 for older TVs]: ").strip() or "1516"
                    command = ["pair", address, "--port", port]
                elif choice in ("2", "3", "8"):
                    command = [{"2":"status", "3":"inspect", "8":"forget"}[choice]]
                elif choice in ("4", "5", "6"):
                    print(", ".join(SETTINGS))
                    name = input("Control: ").strip()
                    if name not in SETTINGS:
                        raise InvalidValue("Unknown control")
                    spec = SETTINGS[name]
                    command = [{"4":"get", "5":"adjust", "6":"set"}[choice], name]
                    if choice == "5":
                        command.append(input("Signed steps (e.g. -1): ").strip())
                    if choice == "6":
                        print("Options:" if spec.choices else "Limits:", spec.choices or (spec.low, spec.high))
                        command.append(input("Value: ").strip())
                elif choice == "7":
                    print(", ".join(REMOTE_KEYS))
                    command = ["key", input("Key: ").strip()]
                elif choice == "9":
                    command = shlex.split(input("Command (e.g. status video or --help): "))
                else:
                    continue
                sub = parser.parse_args(command)
                if not sub.command:
                    continue
                print(json.dumps(execute(tv, sub), indent=2))
                if sub.command in ("pair", "forget") and not args.standalone:
                    print("Restart Samsung TV Controller to reload the pairing.")
            except SystemExit:
                continue
            except (RemoteError, OSError, ValueError) as exc:
                print("IP Remote:", exc, file=sys.stderr)
    except (EOFError, KeyboardInterrupt):
        return 130
    except (RemoteError, ValueError, OSError, ImportError) as exc:
        print("IP Remote:", exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
