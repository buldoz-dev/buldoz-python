<p align="center">
  <a href="https://buldoz.dev">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset=".github/buldoz-logo-dark.svg">
      <img src=".github/buldoz-logo.svg" alt="Buldoz" width="240">
    </picture>
  </a>
</p>

<p align="center"><a href="https://buldoz.dev">buldoz.dev</a></p>

# Buldoz for Python

The Python packages of [Buldoz](https://github.com/buldoz-dev/buldoz), the
infrastructure-as-code engine: the front-end SDK programs are written with,
the Python implementation of the engine's contracts, and the provider SDK.
License: Apache-2.0 (the copied OpenTofu and go-plugin protos, and the stubs
generated from them, are MPL-2.0, see their NOTICE files).

| Path | Package | What |
|---|---|---|
| `packages/buldoz-frontend` | `buldoz` | the user-facing front-end (12) and the synth runtime it runs in (06); provider functions `ns.fn.*` and the built-in `buldoz.fn.*` (20; `_builtin_registry/` is a copy of the engine's built-in bundle, for `buldoz.testing`); `python -m buldoz.stubs` writes the `.pyi` stubs of `bdz sdk stubs` |
| `packages/buldoz-core` | `buldoz-core` | canonical JSON (RFC 8785), hashing, IR model and validation, naming, registry bundles |
| `packages/buldoz-provider` | `buldoz-provider` | the provider SDK: go-plugin client/server, tfplugin5/6 + `buldoz.v1` extension stubs, registry-driven `Extension` and plain tfplugin6 surfaces (tfplugin5 too) over a cloud operation API, declared provider functions served on both (20), the permissions capability (18, proposal), provider installer, contract kit |
| `examples/` | | example programs (S3 + SQS; a VPC component and a Lambda worker; two stacks wired by a `StackReference`), synthesized offline by the unit suite, run on Floci with `BULDOZ_EXAMPLES_FLOCI` ([examples/README.md](examples/README.md)) |
| `docs/` | | [differences from Pulumi](docs/pulumi-differences.md) for program authors, people and models; [`bdz.Command`, project providers and migration notes](docs/command.md); the [developer-experience audit](docs/dx-audit.md) |
| `conformance/` | | the engine suite's contract tests for buldoz-core (JCS, IR, registry bundles) |
| `vendor/` | | byte-for-byte copies of the engine's contracts: protos, fake registry, test vectors (`SOURCES.json`) |

## The engine and this repository

The engine repository (`buldoz-dev/buldoz`) holds the engine, the state
store, the CLI, the registry build tool, the fake provider, and the
contracts (`docs/specs/m0`: specs, JSON schemas, protos, test vectors). It
depends on this repository at a pinned commit (its `BULDOZ_PYTHON_REV`).

**Decision: contracts are canonical in buldoz; language repositories carry
copies.** This repository never pins or checks out the engine: it tests
against the protocols. What it needs of the contracts (the JSON schemas
buldoz-core ships, the protos its stubs are generated from, the fake
registry bundle, the JCS and IR vectors) is copied byte for byte, listed in
[vendor/SOURCES.json](vendor/SOURCES.json); `CONTRACTS_REV` names the buldoz
commit copied. The engine's suite checks that the copies of the commit it
pins still match its sources. A contract change goes:

1. change the spec / schema / proto / vectors in buldoz;
2. here: `uv run python scripts/sync_contracts.py --from ../buldoz` (a clean
   checkout at that commit: copies, regenerates the stubs, writes
   `CONTRACTS_REV`), adapt the packages, commit;
3. in buldoz: bump `BULDOZ_PYTHON_REV` to that commit.

The same rule holds for any other language repository.

## Development

Python 3.13 and [uv](https://docs.astral.sh/uv/):

```sh
uv sync                 # workspace + dev tools
uv run pytest           # unit tests (packages/*/tests), conformance, examples (offline)
uvx ruff check .
```

Tests that need the engine (synth through the engine's host, the frontend
golden programs, the contract kit against the fake provider) live in the
engine repository, which runs them against the pinned commit of this one.
