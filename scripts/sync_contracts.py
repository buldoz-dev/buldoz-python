"""Copy the contracts this repository needs from a buldoz checkout, then
regenerate the protocol stubs.

    uv run python scripts/sync_contracts.py --from ../buldoz

Decision: contracts are canonical in buldoz-dev/buldoz; language
repositories carry copies. The JSON schemas, the protos and the
language-neutral test vectors live there. This repository never pins or
checks out buldoz: it keeps byte-for-byte copies of what its packages and
tests need, listed in ``vendor/SOURCES.json`` (buldoz path -> path here), and
records the buldoz commit they were copied from in ``CONTRACTS_REV``. buldoz
pins this repository (its BULDOZ_PYTHON_REV) and its suite checks that the
copies of the pinned commit still match (its
``conformance/test_python_copies.py``).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SOURCES = REPO / "vendor" / "SOURCES.json"
REV = REPO / "CONTRACTS_REV"
GEN_PROTOS = REPO / "packages" / "buldoz-provider" / "scripts" / "gen_protos.py"


def _git(checkout: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(checkout), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def _regenerate_stubs() -> int:
    spec = importlib.util.spec_from_file_location("gen_protos", GEN_PROTOS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return len(module.generate(module.OUT))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--from", dest="source", required=True, type=Path,
                        help="checkout of buldoz-dev/buldoz, clean, at the commit to copy")
    args = parser.parse_args()
    source: Path = args.source.resolve()
    try:
        rev = _git(source, "rev-parse", "HEAD")
        dirty = _git(source, "status", "--porcelain")
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"{source}: not a git checkout ({exc})", file=sys.stderr)
        return 2
    if dirty:
        print(f"{source}: uncommitted changes; copy from a commit", file=sys.stderr)
        return 2

    copies: dict[str, str] = json.loads(SOURCES.read_text("utf-8"))["copies"]
    missing = [s for s in copies if not (source / s).exists()]
    if missing:
        print(f"missing in buldoz {rev[:7]}: {', '.join(missing)}", file=sys.stderr)
        return 1
    for src_path, dest_path in copies.items():
        src, dst = source / src_path, REPO / dest_path
        if dst.is_dir():
            shutil.rmtree(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copyfile(src, dst)
    REV.write_text(rev + "\n", "utf-8")
    stubs = _regenerate_stubs()
    print(f"copied {len(copies)} path(s) from buldoz {rev[:7]}, regenerated {stubs} stub file(s)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
