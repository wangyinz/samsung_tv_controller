"""Interactive setup and typed commands for Samsung IP Remote."""
import argparse
import json
import os
from pathlib import Path
import shlex
import sys

from samsung_ip_remote import (InvalidValue, Remote, RemoteError, REMOTE_KEYS,
                               SETTINGS, private_ip)
from remote_service import Console


def root_dir():
    if sys.platform == "win32":
        return Path(os.environ["LOCALAPPDATA"]) / "QN990FController"
    return Path.home() / "Library/Application Support/QN990FController"


def make_remote(root, standalone=False):
    if standalone:
        # This is an independent manual CLI. Never borrow controller authorization.
        return Remote(root / "manual-ip-remote.json", "manual", lambda: True)
    return Console(root)


def commands():
    p = argparse.ArgumentParser(prog="IP Remote", description=__doc__)
    p.add_argument("--standalone", action="store_true", help="Separate, manual pairing; no background controller or HDMI association")
    sub = p.add_subparsers(dest="command")
    pair = sub.add_parser("pair", help="Request on-screen approval and verify the TV")
    pair.add_argument("address", nargs="?", type=private_ip, help="Standalone only; integrated pairing uses the controller")
    pair.add_argument("--port", type=int, choices=(1516, 1515))
    sub.add_parser("address", help="Save a missing TV LAN address in the controller (cloud only)").add_argument("address", type=private_ip)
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
    def approve(host, pin, info, state):
        print("Address:", host, "Device:", info or "TV did not report a model")
        print("Current TV state:", state)
        print("TV certificate SHA-256:", pin)
        return yes("Did you approve this exact TV and want to save this pairing?")

    if action == "forget" and not yes("Remove only this local IP Remote pairing?"):
        return {"forgotten": False}
    if action == "power" and not yes("This changes TV power, not Picture Off. Continue?"):
        return {"cancelled": True}
    if action == "pair":
        print("Use normal TV viewing with IP Remote enabled. Approve only on the intended TV.")
    if isinstance(tv, Console):
        if action == "pair" and args.address is not None:
            raise RemoteError("Pair does not need an IP. Use the controller's address setting for a cloud-only TV.")
        return tv.request(vars(args), approve)
    if action == "address":
        raise RemoteError("Use pair ADDRESS with the separate standalone profile.")
    if action == "pair":
        if not args.address:
            raise RemoteError("Standalone pairing requires a TV address.")
        return tv.pair(args.address, args.port or 1516, approve=approve)
    if action == "forget":
        tv.forget()
        return {"forgotten": True}
    if not tv.connected():
        raise RemoteError("Start the controller, connect its bound HDMI TV and restore the picture first.")
    if action == "inspect":
        return tv.inspect()
    if action == "status":
        return tv.status(args.group)
    if action == "key":
        return tv.key(args.name, args.count)
    if action in ("power", "art", "app"):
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
            return 0
        print("Samsung TV Controller", "(manual profile)" if args.standalone else "• Local controls")
        while True:
            print("\n1 Pair or replace pairing    2 Read TV status    3 Inspect controls")
            print("4 Read a setting    5 Adjust by steps    6 Set an exact value")
            print("7 Remote key    8 Forget pairing    9 Other command    0 Exit")
            if not args.standalone:
                print("10 Set controller LAN address (only for a cloud TV without an address)")
            try:
                choice = input("Choose: ").strip()
                if choice in ("", "0"):
                    return 0
                if choice == "1":
                    command = ["pair"]
                    if args.standalone:
                        command.append(input("Standalone TV LAN IPv4: ").strip())
                elif choice == "10" and not args.standalone:
                    command = ["address", input("Save TV LAN IPv4 in Samsung TV Controller: ").strip()]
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
