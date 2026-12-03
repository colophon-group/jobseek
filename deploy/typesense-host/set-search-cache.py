#!/usr/bin/env python3
"""Change only the running Typesense search response cache capacity."""

from __future__ import annotations

import argparse
import configparser
import http.client
import json
import stat
from pathlib import Path


def set_capacity(config_file: Path, port: int, capacity: int) -> None:
    metadata = config_file.lstat()
    if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o600:
        raise ValueError("Typesense configuration must be a protected regular file")
    config = configparser.ConfigParser(interpolation=None)
    with config_file.open(encoding="utf-8") as source:
        config.read_file(source)
    server = config["server"]
    if server.getint("cache-num-entries", 1000) != 1000:
        raise ValueError("Typesense startup cache capacity differs from the default")
    key = server["api-key"]
    if not key or any(character.isspace() for character in key):
        raise ValueError("Typesense bootstrap credential is invalid")

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", "/health")
        response = conn.getresponse()
        health = response.read(4097)
        if response.status != 200 or len(health) > 4096 or json.loads(health) != {"ok": True}:
            raise ValueError("Typesense is not healthy")

        conn.request(
            "POST",
            "/config",
            body=json.dumps({"cache-num-entries": capacity}),
            headers={"Content-Type": "application/json", "X-TYPESENSE-API-KEY": key},
        )
        response = conn.getresponse()
        result = response.read(4097)
        if response.status != 201 or len(result) > 4096 or json.loads(result) != {"success": True}:
            raise ValueError("Typesense did not acknowledge the cache capacity")
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("capacity", type=int, choices=(256, 1000))
    parser.add_argument("--port", type=int, default=8108)
    args = parser.parse_args()
    try:
        set_capacity(args.config, args.port, args.capacity)
    except (OSError, ValueError, KeyError, configparser.Error, http.client.HTTPException):
        parser.exit(1, "Failed to confirm the Typesense cache capacity change\n")
    print(f"Typesense acknowledged search cache capacity {args.capacity}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
