"""Micro-benchmarks of buldoz-core's hot paths (not shipped, not a test).

    uv run python scripts/bench_core.py [--sizes 1000,5000] [--repeat 5] [--bundle DIR]

The IR is the engine's benchmark program (buldoz bench/program.py: a mix of
fake:Tagged / fake:Named / fake:Composite, chained, in groups of 100),
synthesized in-process with ``buldoz.testing.synth`` against the vendored fake
registry. ``--bundle`` (e.g. the buldoz-aws bundle) times ``Bundle.open``, a
first ``entry()`` of a few types in a fresh process-like state (new Bundle),
and every entry once. Prints best-of-``repeat`` milliseconds per call.
"""

from __future__ import annotations

import argparse
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

REGISTRY = Path(__file__).resolve().parents[1] / "vendor/buldoz/docs/specs/m0/fake-registry"

# Same program as buldoz bench/program.py (MAIN), without the bump/config parts.
PROGRAM = '''\
from buldoz import export, group
from buldoz.providers import fake

N = {n}
last_tagged = None
chain = None
exported = 0
for start in range(0, N, 100):
    with group(f"g{{start // 100:03d}}"):
        for i in range(start, min(start + 100, N)):
            kind = i % 20
            if kind < 9:
                res = last_tagged = fake.Tagged(f"t{{i:05d}}", size=1 + (i % 5), labels=["bench", f"k{{i % 7}}"])
            elif kind < 15:
                res = fake.Named(f"n{{i:05d}}", target=last_tagged.id,
                                 policy={{"Version": "1", "Allow": [f"r{{i}}"]}})
            elif kind == 15:
                res = fake.Composite(f"c{{i:05d}}", name=f"bench-c-{{i:05d}}", versioning="Enabled")
            else:
                target = last_tagged.id if kind == 16 else chain.arn
                res = chain = fake.Named(f"l{{i:05d}}", target=target)
            if i % 10 == 0 and exported < 100:
                export(f"e{{i:05d}}", res.id if kind < 9 else res.arn)
                exported += 1
'''


def bench_ir(n: int) -> dict:
    from buldoz.testing import synth

    with tempfile.TemporaryDirectory() as tmp:
        main = Path(tmp) / "main.py"
        main.write_text(PROGRAM.format(n=n), "utf-8")
        return synth(main, config={"fake:region": "eu-west-3", "fake:account": "000000000001"},
                     stack="bench", project="bench", registries={"fake": REGISTRY})


def best_ms(fn: Callable[[], object], repeat: int) -> float:
    times = []
    for _ in range(repeat):
        start = time.perf_counter()
        fn()
        times.append(time.perf_counter() - start)
    return min(times) * 1000


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sizes", default="1000,5000")
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--bundle", type=Path, help="a registry bundle directory")
    parser.add_argument("--types", default="aws:AWS::EC2::VPC,aws:AWS::Lambda::Function,aws:AWS::QuickSight::Dashboard")
    args = parser.parse_args()

    from buldoz_core import canonicalize
    from buldoz_core.ir import validate_ir
    from buldoz_core.jcs import canonical_str

    for n in (int(s) for s in args.sizes.split(",")):
        ir = bench_ir(n)
        assert validate_ir(ir) == [], "the bench IR must be valid"
        rows = {
            "validate_ir": lambda ir=ir: validate_ir(ir),
            "canonicalize (JCS)": lambda ir=ir: canonicalize(ir),
            "canonical_str (JCS)": lambda ir=ir: canonical_str(ir),
        }
        print(f"N={n} ({len(canonicalize(ir)) // 1024} KiB of JCS)")
        for name, fn in rows.items():
            print(f"  {name:24} {best_ms(fn, args.repeat):9.2f} ms")
    if args.bundle:
        bench_bundle(args.bundle, [t for t in args.types.split(",") if t], args.repeat)


def bench_bundle(path: Path, types: list[str], repeat: int) -> None:
    from buldoz_core.registry import Bundle

    bundle = Bundle.open(path)
    print(f"bundle {bundle.ns}@{bundle.version} ({len(bundle.types())} types)")
    print(f"  {'Bundle.open':40} {best_ms(lambda: Bundle.open(path), repeat):9.2f} ms")
    for type_name in (t for t in types if t in bundle):
        ms = best_ms(lambda t=type_name: Bundle.open(path).entry(t), repeat) - best_ms(lambda: Bundle.open(path), repeat)
        print(f"  {'entry ' + type_name:40} {ms:9.2f} ms")

    def every_entry() -> None:
        opened = Bundle.open(path)
        for type_name in opened.types():
            opened.entry(type_name)

    print(f"  {'every entry once':40} {best_ms(every_entry, 1):9.2f} ms")


if __name__ == "__main__":
    main()
