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
        if request.get("method") == "fixture_startup_failure":
            sys.stderr.write("raw diagnostic: /private/example auth=sentinel\n")
            sys.stderr.write("SERENA_MANAGED_EVENT lsp_start_failure language=python reason=missing_executable\n")
            sys.stderr.flush()
            response = {"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32603, "message": "fixture failure"}}
            print(json.dumps(response), flush=True)
            continue
        value = {"project": folder, "pid": os.getpid()}
        response = {"jsonrpc": "2.0", "id": request["id"], "result": value}
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
