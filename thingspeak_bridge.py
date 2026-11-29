"""Optionally forward the newest online RoomPulse reading to a ThingSpeak channel."""
import argparse
import getpass
import json
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


UPDATE_URL = "https://api.thingspeak.com/update"
INTERVAL_SECONDS = 20


def latest_online_reading(port):
    with urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as response:
        state = json.load(response)
    if state["device"]["online"] and state["scenario"] != "offline":
        return state["latest"]
    return None


def channel_fields(sample):
    return {"field1": sample["temperature"], "field2": sample["humidity"],
            "created_at": sample["timestamp"]}


def write_channel(key, fields):
    request = Request(UPDATE_URL, method="POST", data=urlencode(fields).encode("ascii"),
                      headers={"THINGSPEAKAPIKEY": key,
                               "Content-Type": "application/x-www-form-urlencoded"})
    with urlopen(request, timeout=8) as response:
        receipt = response.read(128).strip()
    return int(receipt) if receipt.isdigit() else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765, help="RoomPulse dashboard port (default 8765)")
    parser.add_argument("--dry-run", action="store_true", help="print one local payload and exit")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    key = None if args.dry_run else getpass.getpass("ThingSpeak channel Write API Key: ").strip()
    if not args.dry_run and not key:
        print("A channel Write API Key is required.", file=sys.stderr)
        return 1
    previous = None
    if key:
        print(f"Sampling RoomPulse every {INTERVAL_SECONDS} seconds. Press Ctrl+C to stop.")
    while True:
        try:
            reading = latest_online_reading(args.port)
        except (OSError, URLError, ValueError, KeyError) as exc:
            print(f"Could not read RoomPulse at port {args.port}. Start run.py first. ({type(exc).__name__})", file=sys.stderr)
            if args.dry_run:
                return 1
            reading = None
        if reading:
            fields = channel_fields(reading)
            if args.dry_run:
                print(json.dumps(fields))
                return 0
            identity = (reading["id"], reading["timestamp"])
            if identity != previous:
                try:
                    entry = write_channel(key, fields)
                    if entry:
                        previous = identity
                        print(f"Sample {reading['id']} saved to ThingSpeak as entry {entry}.", flush=True)
                    else:
                        print("ThingSpeak declined the update. Check your channel key and update interval.", file=sys.stderr)
                except HTTPError as exc:
                    print(f"ThingSpeak returned HTTP {exc.code}.", file=sys.stderr)
                    if exc.code in (401, 403):
                        return 1
                except (URLError, OSError, ValueError):
                    print("ThingSpeak connection failed. The local dashboard continues logging.", file=sys.stderr)
        elif args.dry_run:
            print("No online sample. Select Normal operation and wait for a reading.", file=sys.stderr)
            return 1
        time.sleep(INTERVAL_SECONDS)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print("\nBridge stopped.")
