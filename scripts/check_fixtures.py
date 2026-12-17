#!/usr/bin/env python3
"""Converts every fixture to CII and UBL, validates all with KoSIT and prints the result.

    python scripts/check_fixtures.py [--out DIR] [scenario ...]
"""

from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

import cases  # noqa: E402
from stripe_xrechnung import kosit, render_xml  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("scenarios", nargs="*")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    documents: dict[str, bytes] = {}
    failed = False
    for name in args.scenarios or cases.names():
        for syntax in ("cii", "ubl"):
            try:
                documents[f"{name}-{syntax}.xml"] = render_xml(cases.convert(name, syntax), syntax)
            except Exception as e:  # noqa: BLE001
                failed = True
                print(f"CONVERT FAILED {name} {syntax}: {type(e).__name__}: {e}")
                if syntax == "cii":
                    traceback.print_exc(limit=3)
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        for file, content in documents.items():
            (args.out / file).write_bytes(content)
    for file, result in sorted(kosit.validate(documents, ROOT / ".validator").items()):
        ok = result.acceptable and not result.errors
        failed |= not ok
        print(f"{'ok  ' if ok else 'FAIL'} {file}" + ("" if ok else f" errors={result.errors}")
              + (f" warnings={result.warnings}" if result.warnings else ""))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
