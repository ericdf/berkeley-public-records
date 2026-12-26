#!/usr/bin/env python3
"""Check a built transcript search site before deploying it (tools/transcript_search/gates.py).

  tools/check_transcript_search.py SITE [--live-manifest FILE]

Needs node. Exits non-zero, saying why, if any check fails.
"""
import argparse, json, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from transcript_search.gates import GateError, check  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("site")
    ap.add_argument("--live-manifest")
    a = ap.parse_args()
    live = None
    if a.live_manifest and os.path.exists(a.live_manifest):
        with open(a.live_manifest, encoding="utf-8") as f:
            live = json.load(f)
    try:
        counts = check(os.path.dirname(HERE), a.site, live)
    except GateError as e:
        print(f"CHECK FAILED: {e}", file=sys.stderr)
        return 1
    for q, n in counts.items():
        print(f"  {n:6d}  {q}")
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
