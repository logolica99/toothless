#!/usr/bin/env python3
"""Owner-controlled toggles for the user-scoped protected worker supervisor."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from nanobot.personal_agent.worker_supervisor import policy_path, read_policy, request_worker_start, write_policy


def main() -> int:
    parser = argparse.ArgumentParser(description="Set protected worker availability policy")
    parser.add_argument("--always-on", choices=("enable", "disable"))
    parser.add_argument("--maintenance", choices=("enter", "exit"))
    options = parser.parse_args()
    if options.always_on is None and options.maintenance is None:
        parser.error("choose --always-on or --maintenance")
    path = policy_path()
    current = read_policy(path)
    always_on = current["always_on"] if options.always_on is None else options.always_on == "enable"
    maintenance = current["maintenance"] if options.maintenance is None else options.maintenance == "enter"
    write_policy(path, always_on=always_on, maintenance=maintenance)
    if options.maintenance == "exit" and always_on:
        try:
            result = asyncio.run(request_worker_start("always_on"))
        except (OSError, asyncio.TimeoutError, ValueError):
            result = {"accepted": False, "reason": "supervisor_unavailable"}
        print(json.dumps({"policy": {"always_on": always_on, "maintenance": maintenance}, "wake": result}, separators=(",", ":")))
    else:
        print(json.dumps({"policy": {"always_on": always_on, "maintenance": maintenance}}, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
