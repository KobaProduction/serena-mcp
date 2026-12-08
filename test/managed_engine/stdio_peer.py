#!/usr/bin/env python3
"""Disposable stdio marker peer for observable multi-project socket tests."""

import json
import os
import sys


def main() -> None:
    args = sys.argv[1:]
    folder = args[args.index("--project") + 1] if "--project" in args else None
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        value = {"project": folder, "pid": os.getpid()}
        response = {"jsonrpc": "2.0", "id": request["id"], "result": value}
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
