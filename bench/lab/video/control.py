#!/usr/bin/env python3
"""Control the running player: control.py [--port PORT] COMMAND [VALUE], without arguments print its state.

  play  pause  toggle  next  previous  mute
  seek +30 | -10        position 95.5        select 2        volume 60 | +5 | -5
  mode fit|fill|crop    key ok|up|down|left|right|view    speed 30
"""
import argparse
import json
import sys
import urllib.error
import urllib.request

PORT = 3862


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("command", nargs="?")
    parser.add_argument("value", nargs="?")
    args = parser.parse_args(argv)
    base = f"http://127.0.0.1:{args.port}"
    body = json.dumps(dict(command=args.command, value=args.value)).encode() if args.command else None
    request = urllib.request.Request(base + ("/command" if args.command else "/state"), body,
                                     {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=5) as answer:
            state = json.load(answer)
    except urllib.error.HTTPError as error:
        sys.exit(error.read().decode())
    except OSError as error:
        sys.exit(f"The player does not answer on port {args.port}: {error}")
    print(json.dumps({k: v for k, v in state.items() if k != "player"} | {
        k: v for k, v in state["player"].items() if k != "playlist"}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
