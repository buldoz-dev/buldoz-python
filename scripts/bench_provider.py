"""Micro-benchmark of a provider's stop as the engine sees it (not shipped, not a test).

    uv run python scripts/bench_provider.py [--repeat 10] [-- COMMAND...]

Launches the provider (default: the SDK's test plugin), then times
``PluginClient.shutdown()`` (Shutdown, then wait for the exit) against
``shutdown(wait=False)`` (Shutdown only; the exit is reaped in the
background). Prints medians in milliseconds.
"""

from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

PLUGIN = [sys.executable, str(Path(__file__).resolve().parents[1] / "packages/buldoz-provider/tests/_test_plugin.py")]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repeat", type=int, default=10)
    parser.add_argument("command", nargs="*", help="provider command (default: the test plugin)")
    args = parser.parse_args()

    from buldoz_provider.goplugin import launch

    command = args.command or PLUGIN
    for wait in (True, False):
        times = []
        for _ in range(args.repeat):
            client = launch(command, timeout=30)
            start = time.perf_counter()
            client.shutdown(wait=wait)
            times.append(time.perf_counter() - start)
            client.process.wait(timeout=30)  # outside the timing: the next launch starts clean
        print(f"shutdown(wait={wait!s:5})  {statistics.median(times) * 1000:7.1f} ms")


if __name__ == "__main__":
    main()
