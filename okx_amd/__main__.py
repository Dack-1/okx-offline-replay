"""Generate an example or run an offline replay."""
import argparse
import json
from pathlib import Path

from .fixtures import example_document
from .offline import run_document
from .storage import write_json


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    example = sub.add_parser("example", help="generate a synthetic input snapshot")
    example.add_argument("--output", type=Path, required=True)
    run = sub.add_parser("replay", help="replay a supplied local input or the built-in example")
    run.add_argument("--input", type=Path)
    run.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "example":
            result = example_document()
        elif args.input:
            if args.input.resolve() == args.output.resolve():
                parser.error("input and output must be different files")
            if args.input.stat().st_size > 32 * 1024 * 1024:
                parser.error("input exceeds the 32 MiB limit")
            result = run_document(json.loads(args.input.read_text(encoding="utf-8")))
        else:
            result = run_document(example_document(), "SYNTHETIC")
        if args.output.exists():
            parser.error("output already exists; choose a new path")
        write_json(args.output, result)
    except (ValueError, KeyError, OSError, TypeError, ArithmeticError) as exc:
        parser.exit(2, f"input/output error: {exc}\n")
    if "states" in result:
        print(json.dumps(result["states"], sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
