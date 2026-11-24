"""Log in the operator's private official slots. Credentials stay in memory."""

import argparse
import getpass
import time

from wayvia.provider.official import OfficialSlot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("slots", nargs="+", type=int)
    args = parser.parse_args()
    account = password = None
    for number in args.slots:
        slot = OfficialSlot("/run/wayvia-route-relays", number)
        state = slot.action("state")
        if not state["logged_in"]:
            if password is None:
                account = getpass.getpass("Provider account: ")
                password = getpass.getpass("Provider password: ")
            state = slot.action("login", {"email": account, "password": password})
        if not state["running"]:
            # Each retry starts a fresh official operation after its predecessor completed.
            for attempt in range(3):
                try:
                    state = slot.action("start")
                    break
                except OSError:
                    if attempt == 2:
                        raise
                    time.sleep(3)
        if state["mode"] != "global":
            state = slot.action("mode", {"mode": "global"})
        slot.choices(state)
        print(f"Slot {number} ready", flush=True)


if __name__ == "__main__":
    main()
