#!/usr/bin/env python3
import argparse
import os
import signal
import subprocess
import sys
from typing import Iterable

TARGETS = [
    "/ai/server/scripts",
    "start-servers.py",
]

def pgrep(pattern: str) -> list[int]:
    try:
        out = subprocess.check_output(["pgrep", "-f", pattern], text=True)
        return [int(pid) for pid in out.strip().splitlines() if pid.strip()]
    except subprocess.CalledProcessError:
        return []

def safe_kill(pids: Iterable[int], sig=signal.SIGKILL, dry_run: bool = True):
    me = os.getpid()
    parent = os.getppid()
    for pid in pids:
        if pid in (me, parent):
            continue
        # skip any process that contains kill-zombiez in its cmdline
        try:
            cmd = subprocess.check_output(["ps", "-p", str(pid), "-o", "args="], text=True).strip()
            if "kill-zombiez" in cmd or "kill_zombiez" in cmd:
                continue
        except subprocess.CalledProcessError:
            continue
        if dry_run:
            print(f"[dry-run] would kill {pid}: {cmd}")
            continue
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            pass

def main():
    parser = argparse.ArgumentParser(
        description="SIGKILL every process whose command line contains one of: " + ", ".join(TARGETS)
    )
    parser.add_argument("--kill", action="store_true", help="Really kill. Without this flag the matches are only listed.")
    args = parser.parse_args()

    subprocess.call("clear")

    print("=" * 80)
    print(" 🧟   Killing zombiez...")
    print("=" * 80)

    for pat in TARGETS:
        safe_kill(pgrep(pat), signal.SIGKILL, dry_run=not args.kill)

    if not args.kill:
        print(" Dry run: nothing was killed. Pass --kill to really do it.")
        return

    print("=" * 80)
    print(" 🗡️🧟  All zombiez have been safely terminated... Safe to roam now 😁")
    print("=" * 80)

if __name__ == "__main__":
    main()
