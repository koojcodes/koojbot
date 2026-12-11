"""Start the active paper profiles in one process.

Examples:
    python -m velocity.scripts.run_all
    python -m velocity.scripts.run_all --once
    python -m velocity.scripts.run_all --interval 60 --state-dir ~/.velocity
"""

from __future__ import annotations

import sys
from typing import List, Sequence


def main(argv: Sequence[str] = None) -> int:
    from velocity.__main__ import main as velocity_main

    incoming: List[str] = list(sys.argv[1:] if argv is None else argv)
    once = "--once" in incoming
    incoming = [arg for arg in incoming if arg != "--once"]
    mode = "--once" if once else "--paper"
    return velocity_main(["run", "--profile", "all", mode] + incoming)


if __name__ == "__main__":
    sys.exit(main())
