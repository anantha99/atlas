"""Allow running the replay harness via `python -m harness`."""

from __future__ import annotations

import sys

from .runner import bench_main

if __name__ == "__main__":
    bench_main(sys.argv[1:])
