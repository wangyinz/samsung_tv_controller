"""Reverse an existing HubDeck horizontal Scroll binding in the active profile."""
import argparse
import http.client
import os
from pathlib import Path
import re
import sys

from configure import Profiles, one_profile, rotary_id


def reverse(api, roller):
    control = rotary_id(roller)
    if not re.fullmatch(r"rollers\.\d+", control):
        raise ValueError("Choose a Roller, for example Roller 1.")

    profile = one_profile(api.request("profiles"))
    pid = profile["id"]
    binding = api.profile(pid)["controls"].get(control)
    if not isinstance(binding, dict) or binding.get("action") != "core.scroll":
        raise ValueError("Assign the HubDeck Scroll action to this Roller first.")
    params = binding.get("params")
    if not isinstance(params, dict) or params.get("axis") != "horizontal":
        raise ValueError("Choose the Horizontal axis for this Roller's Scroll action first.")
    amount = params.get("amount", 3)
    if type(amount) not in (int, float) or not 1 <= abs(amount) <= 10 or int(amount) != amount:
        raise ValueError("Set Lines per detent to a whole number from 1 to 10 in HubDeck.")

    new_amount = -int(amount)
    updated = dict(binding, params=dict(params, amount=new_amount))
    if api.profile(pid)["controls"].get(control) != binding or api.request("profiles").get("active") != pid:
        raise ValueError("The profile or Roller binding changed. Try again.")
    api.set(pid, control, updated)
    return profile["name"], new_amount


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roller", nargs="?", default="Roller 1", help='e.g. "Roller 1" or rollers.0')
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Use this utility on Windows.")
    try:
        hub_dir = Path(os.environ["APPDATA"]) / "dev.hubdeck.app"
        profile, amount = reverse(Profiles(hub_dir), args.roller)
    except (OSError, KeyError, ValueError, http.client.HTTPException) as exc:
        print(f"HubDeck Scroll: {exc}", file=sys.stderr)
        return 1
    direction = "reversed" if amount < 0 else "standard"
    print(f"{profile} / {args.roller} now uses {direction} horizontal scroll ({abs(amount)} lines per detent).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
