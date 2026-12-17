"""Install Terraform/OpenTofu providers from a registry (13-cli-config.md § Providers).

    path, pin = install("registry.opentofu.org/hashicorp/random", "3.6.3", expected=lock_pin)

Steps: registry service discovery (``/.well-known/terraform.json`` →
``providers.v1``), download metadata for the platform, download the zip,
check its SHA-256 against the metadata ``shasum``, the published
``SHA256SUMS`` file and the lock file's pin (``expected``), check the
**OpenPGP signature of ``SHA256SUMS``** against signing-key fingerprints
pinned here (``TRUSTED_SIGNING_KEYS``) or given by the project
(``signing_keys``), unpack into ``~/.cache/buldoz/providers/<zip sha256>/``.

The returned pin (``{source, version, hashes: {os_arch: "sha256:<zip>"},
executables: {os_arch: "sha256:<executable>"}}``) is what ``buldoz.lock``
records: the zip hash of **every** platform the registry lists
(``packages``, ``zh:`` hashes), so a lock written on one platform also
verifies another, and the executable's hash on the platforms where it was
unpacked.

Cache: each unpacked provider directory holds ``.buldoz-install.json``
(zip and executable hashes, written after verification). A cached copy is
used only if its executable still hashes to the manifest's value **and**,
when the lock pins it, to the lock's ``executables`` entry; a mismatch is
refused (never silently replaced). A directory without a manifest (written
by an older installer) is installed again. With both hashes pinned in the
lock, a cached copy is verified without any network call.

Signature check: ``gpg`` in a throw-away ``GNUPGHOME`` (nothing is read from
or written to the user's keyring). The registry's metadata carries the
public keys, but trust comes only from the pinned fingerprints: a key the
registry serves is accepted only if its fingerprint is pinned. Why ``gpg``
and not ``pgpy``: GnuPG is the implementation the OpenTofu/HashiCorp
signatures are made and checked with, it is present on CI images and
developer machines, and it adds no Python dependency; ``pgpy`` is
unmaintained (last release 2022) and lags ``cryptography`` deprecations.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import tempfile
import urllib.request
import zipfile
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

__all__ = [
    "TRUSTED_SIGNING_KEYS",
    "InstallError",
    "cache_root",
    "current_platform",
    "install",
    "verify_signature",
]

_USER_AGENT = "buldoz-provider-installer"
_TIMEOUT = 120
_MANIFEST = ".buldoz-install.json"

# (registry host, namespace) -> signing-key fingerprints (primary keys) trusted
# for SHA256SUMS, checked against the keys the registries publish:
# - OpenTofu signs the providers it rebuilds (hashicorp/*, opentofu/*) with
#   "OpenTofu (This key is used to sign opentofu providers)", key 0C0AF313E5FD9F80
#   (the engine's docs/plan/tf-aws.md; re-checked 2026-12-17);
# - HashiCorp signs its own providers with "HashiCorp Security", key 34365D9472D7468F
#   (https://www.hashicorp.com/security).
_OPENTOFU_KEY = "E3E6E43D84CB852EADB0051D0C0AF313E5FD9F80"
_HASHICORP_KEY = "C874011F0AB405110D02105534365D9472D7468F"
TRUSTED_SIGNING_KEYS: Mapping[tuple[str, str], tuple[str, ...]] = {
    ("registry.opentofu.org", "hashicorp"): (_OPENTOFU_KEY,),
    ("registry.opentofu.org", "opentofu"): (_OPENTOFU_KEY,),
    ("registry.terraform.io", "hashicorp"): (_HASHICORP_KEY,),
}

Fetch = Callable[[str], bytes]


class InstallError(RuntimeError):
    pass


def cache_root() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "buldoz" / "providers"


def current_platform() -> tuple[str, str]:
    system = platform.system().lower()
    machine = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(
        platform.machine().lower(), platform.machine().lower()
    )
    return system, machine


def _get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:  # noqa: S310 - https registry URLs
        return response.read()


def _split_source(source: str) -> tuple[str, str, str]:
    parts = source.split("/")
    if len(parts) != 3:
        raise InstallError(f"provider source must be <host>/<namespace>/<name>, got {source!r}")
    return parts[0], parts[1], parts[2]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fingerprint(value: str) -> str:
    return "".join(value.split()).upper()


# ---------------------------------------------------------------------------- signature


def verify_signature(data: bytes, signature: bytes, *, public_keys: Iterable[str], trusted: Iterable[str],
                     gpg: str = "gpg") -> str:
    """Check the detached OpenPGP ``signature`` of ``data`` with ``gpg`` in a
    throw-away home. ``public_keys``: ASCII-armoured keys to import (the
    registry's); ``trusted``: fingerprints accepted as signer (primary key or
    signing subkey). Returns the primary key's fingerprint; raises
    ``InstallError`` otherwise."""
    allowed = {_fingerprint(f) for f in trusted}
    if not allowed:
        raise InstallError("no trusted signing key to verify SHA256SUMS with")
    if shutil.which(gpg) is None:
        raise InstallError(f"{gpg} not found: GnuPG is needed to verify provider signatures (install gnupg)")
    with tempfile.TemporaryDirectory(prefix="buldoz-gpg-") as home:
        os.chmod(home, 0o700)
        base = [gpg, "--batch", "--no-tty", "--no-autostart", "--homedir", home]  # no agent: nothing to stop
        for key in public_keys:
            subprocess.run([*base, "--import"], input=key.encode(), capture_output=True, timeout=60, check=False)
        data_path, sig_path = Path(home) / "data", Path(home) / "data.sig"
        data_path.write_bytes(data)
        sig_path.write_bytes(signature)
        proc = subprocess.run([*base, "--status-fd", "1", "--verify", str(sig_path), str(data_path)],
                              capture_output=True, timeout=60, check=False)
    tokens = [line.split()[1:] for line in proc.stdout.decode("utf-8", "replace").splitlines()
              if line.startswith("[GNUPG:] ")]
    if any(t and t[0] in ("BADSIG", "REVKEYSIG", "ERRSIG") for t in tokens):
        raise InstallError("SHA256SUMS signature is bad, or made by a revoked or unknown key")
    for t in tokens:
        if t and t[0] == "VALIDSIG" and len(t) >= 2:
            signer, primary = _fingerprint(t[1]), _fingerprint(t[-1])
            if signer in allowed or primary in allowed:
                return primary
            raise InstallError(f"SHA256SUMS is signed by key {primary}, which is not a trusted signing key "
                               f"({', '.join(sorted(allowed))})")
    raise InstallError("SHA256SUMS signature could not be verified: "
                       + (proc.stderr.decode("utf-8", "replace").strip()[-300:] or "no valid signature"))


def _trusted_keys(host: str, namespace: str, extra: Iterable[str]) -> list[str]:
    return [*TRUSTED_SIGNING_KEYS.get((host, namespace), ()), *extra]


# ---------------------------------------------------------------------------- cache


def _read_manifest(directory: Path) -> dict[str, Any] | None:
    try:
        return json.loads((directory / _MANIFEST).read_text("utf-8"))
    except (OSError, ValueError):
        return None


def _cached(directory: Path, zip_sha: str, expected_exe: str | None) -> Path | None:
    """The verified executable of a cached install; None when there is none
    (a directory left by an older installer, without manifest, is removed);
    ``InstallError`` when the cached copy is not what it should be."""
    if not directory.exists():
        return None
    manifest = _read_manifest(directory)
    if manifest is None:
        shutil.rmtree(directory)  # unverifiable: install again, verified
        return None
    executable = directory / str(manifest.get("executable", ""))
    if manifest.get("zip_sha256") != f"sha256:{zip_sha}" or executable.parent != directory \
            or not executable.is_file():
        raise InstallError(f"cached provider {directory} does not match its install manifest (modified?): "
                           "remove the directory to install it again")
    actual = f"sha256:{_sha256_file(executable)}"
    if actual != manifest.get("executable_sha256") or (expected_exe is not None and actual != expected_exe):
        raise InstallError(f"cached provider executable {executable} hashes to {actual}, expected "
                           f"{expected_exe or manifest.get('executable_sha256')} (modified?): remove {directory}")
    return executable


# ---------------------------------------------------------------------------- install


def _platform_hashes(meta: Mapping[str, Any], key: str) -> dict[str, str]:
    """``{os_arch: "sha256:<zip>"}`` for every platform the registry lists."""
    out = {}
    for os_arch, package in (meta.get("packages") or {}).items():
        for value in package.get("hashes") or []:
            if isinstance(value, str) and value.startswith("zh:"):
                out[os_arch] = "sha256:" + value[3:].lower()
    out[key] = "sha256:" + str(meta["shasum"]).lower()
    return out


def install(source: str, version: str, *, os_arch: tuple[str, str] | None = None,
            expected: Mapping[str, Any] | None = None, signing_keys: Iterable[str] = (),
            fetch: Fetch | None = None, gpg: str = "gpg") -> tuple[Path, dict[str, Any]]:
    """Return (path of the provider executable, lock pin).

    ``expected``: the lock file's pin for this provider (``{hashes,
    executables?}``), or None when there is none: a registry answer, archive
    or cached copy that differs from it is refused. ``signing_keys``:
    fingerprints trusted for this source besides ``TRUSTED_SIGNING_KEYS``."""
    fetch = fetch or _get
    host, namespace, name = _split_source(source)
    system, arch = os_arch or current_platform()
    key = f"{system}_{arch}"
    pinned_zips: Mapping[str, str] = (expected or {}).get("hashes") or {}
    pinned_exes: Mapping[str, str] = (expected or {}).get("executables") or {}

    # Both hashes pinned and the copy in the cache: no registry call at all.
    if key in pinned_zips and key in pinned_exes:
        zip_sha = pinned_zips[key].removeprefix("sha256:")
        executable = _cached(cache_root() / zip_sha, zip_sha, pinned_exes[key])
        if executable is not None:
            return executable, {"source": source, "version": version, "hashes": dict(pinned_zips),
                                "executables": dict(pinned_exes)}

    discovery = json.loads(fetch(f"https://{host}/.well-known/terraform.json"))
    base = discovery.get("providers.v1")
    if not base:
        raise InstallError(f"{host} does not offer providers.v1")
    if base.startswith("/"):
        base = f"https://{host}{base}"
    meta = json.loads(fetch(f"{base.rstrip('/')}/{namespace}/{name}/{version}/download/{system}/{arch}"))

    expected_sha = str(meta["shasum"]).lower()
    hashes = _platform_hashes(meta, key)
    for os_arch_key, pinned in sorted(pinned_zips.items()):
        if os_arch_key in hashes and hashes[os_arch_key] != pinned:
            raise InstallError(f"{source} {version} {os_arch_key}: the registry serves {hashes[os_arch_key]}, "
                               f"buldoz.lock pins {pinned}")
    target = cache_root() / expected_sha
    executable = _cached(target, expected_sha, pinned_exes.get(key))
    if executable is None:
        executable = _download(meta, target, name, expected_sha, fetch=fetch, gpg=gpg,
                               trusted=_trusted_keys(host, namespace, signing_keys), source=source)
        executable = _cached(target, expected_sha, pinned_exes.get(key))
        assert executable is not None
    manifest = _read_manifest(target) or {}
    pin = {
        "source": source,
        "version": version,
        "hashes": dict(sorted(hashes.items())),
        "executables": dict(sorted({**pinned_exes, key: manifest["executable_sha256"]}.items())),
    }
    return executable, pin


def _download(meta: Mapping[str, Any], target: Path, name: str, expected_sha: str, *, fetch: Fetch, gpg: str,
              trusted: list[str], source: str) -> None:
    """Download, verify (hashes, signature) and unpack into ``target``."""
    if not trusted:
        host_ns = "/".join(source.split("/")[:2])
        raise InstallError(f"{source}: no signing key is pinned for {host_ns}; check the publisher's key "
                           "fingerprint and list it in the provider's `signing_keys` (13 § Providers)")
    data = fetch(meta["download_url"])
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected_sha:
        raise InstallError(f"{meta['filename']}: sha256 {actual} != registry shasum {expected_sha}")
    sums = fetch(meta["shasums_url"])
    listed = {line.split()[1]: line.split()[0].lower()
              for line in sums.decode("utf-8").splitlines() if len(line.split()) == 2}
    if listed.get(meta["filename"]) != actual:
        raise InstallError(f"{meta['filename']} is not listed with sha256 {actual} in SHA256SUMS")
    signature_url = meta.get("shasums_signature_url")
    if not signature_url:
        raise InstallError(f"{source}: the registry gives no SHA256SUMS signature")
    keys = [k.get("ascii_armor", "") for k in ((meta.get("signing_keys") or {}).get("gpg_public_keys") or [])]
    verify_signature(sums, fetch(signature_url), public_keys=keys, trusted=trusted, gpg=gpg)

    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        archive = Path(tmp) / meta["filename"]
        archive.write_bytes(data)
        unpacked = Path(tmp) / "unpacked"
        with zipfile.ZipFile(archive) as zf:
            for member in zf.namelist():  # refuse path traversal in the archive
                if member.startswith("/") or ".." in Path(member).parts:
                    raise InstallError(f"unsafe path {member!r} in {meta['filename']}")
            zf.extractall(unpacked)
        executable = _find_executable(unpacked, name)
        if executable is None:
            raise InstallError(f"no terraform-provider-{name} executable in {meta['filename']}")
        executable.chmod(executable.stat().st_mode | stat.S_IXUSR)
        (unpacked / _MANIFEST).write_text(json.dumps({
            "zip_sha256": f"sha256:{expected_sha}",
            "executable": executable.name,
            "executable_sha256": f"sha256:{_sha256_file(executable)}",
        }, sort_keys=True), "utf-8")
        try:
            unpacked.rename(target)
        except OSError:
            if not target.exists():
                raise  # else another process installed it first: _cached verifies its copy


def _find_executable(directory: Path, name: str) -> Path | None:
    if not directory.is_dir():
        return None
    for candidate in sorted(directory.iterdir()):
        if candidate.is_file() and candidate.name.startswith(f"terraform-provider-{name}"):
            return candidate
    return None
