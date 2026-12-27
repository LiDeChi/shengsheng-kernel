"""Package entrypoint enabling ``python3 -m mind_harness``."""

import sys

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
