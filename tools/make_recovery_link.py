#!/usr/bin/env python3
"""Make a recovery link for one household (docs/RECOVERY.md).

    python3 tools/make_recovery_link.py --page https://<you>.github.io/fridge-album/tools/recovery/ \
        --api https://... --token ... --album fridge@... --household "Grandma"

Values can also come from FRIDGE_API / FRIDGE_TOKEN / FRIDGE_ALBUM.
The link carries them in the #fragment, which browsers never send
to a server (GitHub Pages included). Treat the link like the token:
send it only to that household. Prefer a per-device token
(tools/provision.py --per-device-token) so a leaked link can be
revoked on its own. This script prints the link and nothing else;
it does not read server/.device-token or any other secret file.
"""

import argparse
import os
import sys
from urllib.parse import quote


def recovery_link(page: str, api: str, token: str, album: str = "", households=()) -> str:
    """Same format protocol.js parseRecoveryFragment() reads."""
    parts = []
    for k, v in (("api", api), ("token", token), ("album", album)):
        if v:
            parts.append(f"{k}={quote(v, safe='')}")
    for h in households:
        if h:
            parts.append(f"household={quote(h, safe='')}")
    return page.split("#", 1)[0] + "#" + "&".join(parts)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Make a Fridge Album recovery link.")
    ap.add_argument("--page", required=True, help="URL of your published recovery page")
    ap.add_argument("--api", default=os.environ.get("FRIDGE_API", ""))
    ap.add_argument("--token", default=os.environ.get("FRIDGE_TOKEN", ""))
    ap.add_argument("--album", default=os.environ.get("FRIDGE_ALBUM", ""))
    ap.add_argument("--household", action="append", default=[])
    a = ap.parse_args(argv)
    if not a.api or not a.token:
        print("Need --api and --token (or FRIDGE_API / FRIDGE_TOKEN).", file=sys.stderr)
        return 2
    print(recovery_link(a.page, a.api, a.token, a.album, a.household))
    return 0


if __name__ == "__main__":
    sys.exit(main())
