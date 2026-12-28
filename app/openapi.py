"""Writes openapi.json, or with --check fails if the committed file does not match the code."""

import json
import pathlib
import sys

from .api import create_app
from .config import Settings

FILE = pathlib.Path("openapi.json")


def main() -> int:
    # _env_file=None: the result must not depend on somebody's local .env
    text = json.dumps(create_app(Settings(_env_file=None)).openapi(), indent=2, ensure_ascii=False) + "\n"  # type: ignore[call-arg]
    if "--check" in sys.argv:
        if not FILE.exists() or FILE.read_text() != text:
            print("openapi.json is out of date, run: make openapi", file=sys.stderr)
            return 1
        return 0
    FILE.write_text(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
