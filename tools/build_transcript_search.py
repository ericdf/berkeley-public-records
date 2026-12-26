#!/usr/bin/env python3
"""Build the transcript search site (tools/transcript_search/) from this checkout.

  tools/build_transcript_search.py OUT [--report FILE] [--live-manifest FILE]

OUT is replaced. The build reads committed files only and fails on any fingerprint mismatch,
missing transcript or parser error; see tools/transcript_search/build.py.
"""
import argparse, json, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from transcript_search.build import BuildError, build  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("out")
    ap.add_argument("--report")
    ap.add_argument("--live-manifest", help="the deployed site's manifest.json, to report changes")
    a = ap.parse_args()
    live = None
    if a.live_manifest and os.path.exists(a.live_manifest):
        with open(a.live_manifest, encoding="utf-8") as f:
            live = json.load(f)
    try:
        report = build(os.path.dirname(HERE), a.out, live)
    except BuildError as e:
        print(f"build failed: {e}", file=sys.stderr)
        return 1
    if a.report:
        with open(a.report, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
            f.write("\n")
    c = report["coverage"]
    print(f"{c['transcripts']} transcripts, {c['words']:,} words, {c['first_date']} to {c['last_date']}; "
          f"{report['bytes']['total']:,} bytes; build {report['build']}; {len(report['warnings'])} warnings")
    return 0


if __name__ == "__main__":
    sys.exit(main())
