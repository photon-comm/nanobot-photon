"""List, approve or deny pairing codes from a shell in the container.

    nanobot-pairing list
    nanobot-pairing approve <CODE>
    nanobot-pairing deny <CODE>

The gateway reads the pairing store on every message, so changes apply at once.
"""

from __future__ import annotations

import sys
from pathlib import Path

from nanobot.config.loader import set_config_path
from nanobot.pairing import store


def main(argv: list[str]) -> int:
    set_config_path(Path.home() / ".nanobot" / "config.json")
    command = argv[0] if argv else "list"
    if command == "list":
        pending = store.list_pending()
        if not pending:
            print("No pending pairing codes.")
        for item in pending:
            print(f"{item['code']}  {item['channel']}  {item['sender_id']}")
        return 0
    if command in ("approve", "deny") and len(argv) == 2:
        code = argv[1].strip().upper()
        if command == "approve":
            approved = store.approve_code(code)
            if approved is None:
                print(f"No pending code {code}.", file=sys.stderr)
                return 1
            channel, sender = approved
            print(f"Approved {sender} on {channel}.")
            return 0
        if store.deny_code(code):
            print(f"Denied {code}.")
            return 0
        print(f"No pending code {code}.", file=sys.stderr)
        return 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
