"""Pushes many entries in a process of its own, so that a test can stop it halfway: `python push_load.py <world file>`."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from client import PushClient


def main(path: str) -> None:
    load = json.loads(Path(path).read_text())
    client = PushClient(load["address"], load["source"], load["client"], os.environ["PUSH_SECRET"])
    path, name = load.get("call", ("/items", "items"))
    for start in range(0, len(load["items"]), load["step"]):
        for result in client.push(path, name, load["items"][start:start + load["step"]]):
            if "error" in result:
                raise SystemExit(json.dumps(result))
        print(start + load["step"], flush=True)


if __name__ == "__main__":
    main(sys.argv[1])
