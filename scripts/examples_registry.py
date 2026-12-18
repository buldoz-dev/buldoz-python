"""Write ``examples/_registry/aws``: a registry bundle holding only the AWS
types the example programs use, copied entry for entry (same entry hashes)
from a full bundle, so ``examples/test_examples.py`` synthesizes the
examples offline in this repository's CI, where the AWS bundle (built in
buldoz-aws, ~30 MB) is not available.

    uv run python scripts/examples_registry.py --from <buldoz-aws bundle dir>

Run it after changing an example or moving to a newer AWS registry; the
examples test also runs against a full bundle with ``BULDOZ_AWS_BUNDLE``.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "examples"))

import harness  # noqa: E402

from buldoz_core.registry import Bundle, write_bundle  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--from", dest="source", required=True, type=Path, help="a full AWS registry bundle")
    args = parser.parse_args(argv)
    full = Bundle.open(args.source)
    used: set[str] = set()
    for name in harness.PROGRAMS:
        ir = harness.synth(name, args.source)
        used |= {node["type"] for node in ir["resources"]}
    out = harness.SUBSET
    shutil.rmtree(out, ignore_errors=True)
    root = write_bundle(out, ns=full.ns, version=full.version, entries=[full.entry(t) for t in sorted(used)],
                        layers=full.manifest.get("layers"))
    print(f"{out.relative_to(REPO)}: {len(used)} types of aws {full.version} ({full.root}) -> {root}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
