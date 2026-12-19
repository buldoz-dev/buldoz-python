"""Install Terraform/OpenTofu providers from a registry (13-cli-config.md § Providers).

    path, pin = install("registry.opentofu.org/hashicorp/random", "3.6.3", expected=lock_pin)

Steps: registry service discovery (``/.well-known/terraform.json`` →
``providers.v1``), download metadata for the platform, the release's
``SHA256SUMS`` and its **OpenPGP signature**, checked against signing-key
fingerprints pinned here (``TRUSTED_SIGNING_KEYS``) or given by the project
(``signing_keys``); then every hash comes from that signed file: the
metadata ``shasum`` and its ``packages`` (``zh:``) must agree with it, and
the lock file's pin (``expected``) too, **before** anything is downloaded;
download the zip, check its SHA-256, unpack into
``~/.cache/buldoz/providers/<zip sha256>/``.

The returned pin (``{source, version, protocols, hashes: {os_arch:
"sha256:<zip>"}, executables: {os_arch: "sha256:<executable>"}}``) is what
``buldoz.lock`` records: the zip hash of **every** platform the signed
``SHA256SUMS`` lists, so a lock written on one platform also verifies
another, and the executable's hash on the platforms where it was unpacked.

Cache: each unpacked provider directory holds ``.buldoz-install.json`` (zip
and executable hashes, protocols, and a ``stamp`` of the executable's
size, mtime, ctime and inode), written after verification; the directory
and its files are then made read-only. A cached copy is used when its
manifest names the zip, its executable's hash equals the lock's
``executables`` pin (when the lock has one) and its ``stat`` still matches
the stamp: **no per-run hash** of the executable (815 MB for hashicorp/aws,
0.64 s). A stamp mismatch (a copied or restored cache, a write, a chmod:
ctime cannot be set back) re-hashes it once against the manifest and
stamps it again; a hash mismatch is refused (never silently replaced).
``verify_installed`` always re-hashes (``bdz lock verify``). A directory
without a manifest (written by an older installer) is installed again.
With this platform's zip pinned in the lock and its copy in the cache, no
registry call is made. ``prune`` removes the copies no lock keeps.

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
import re
import shutil
import stat
import subprocess
import tempfile
import time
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
    "prune",
    "resolve",
    "verify_installed",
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


_HEX = re.compile(r"[0-9a-f]{64}")
_OS_ARCH = re.compile(r"[a-z][a-z0-9]*_[a-z0-9]+")
_STALE_TEMP_S = 24 * 3600  # an install's staging directory older than this is left over (prune)


def _zip_hex(value: str) -> str:
    """``sha256:<hex>`` → ``<hex>``; anything else (it names a cache
    directory) is refused."""
    hex_ = str(value).removeprefix("sha256:").lower()
    if not _HEX.fullmatch(hex_):
        raise InstallError(f"not a sha256 hash: {value!r}")
    return hex_


def _read_manifest(directory: Path) -> dict[str, Any] | None:
    try:
        return json.loads((directory / _MANIFEST).read_text("utf-8"))
    except (OSError, ValueError):
        return None


def _stamp(st: os.stat_result) -> dict[str, int]:
    """What says "not touched since it was hashed": a write changes size or
    mtime, a ``touch``/chmod/copy/rename-over changes ctime or the inode, and
    ctime cannot be set back without root."""
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns, "ino": st.st_ino}


def _writable(directory: Path) -> None:
    """Make a sealed directory tree removable again."""
    for root, dirs, _ in os.walk(directory):
        os.chmod(root, 0o755)
        for name in dirs:
            path = os.path.join(root, name)
            if not os.path.islink(path):
                os.chmod(path, 0o755)


def _remove(directory: Path) -> None:
    try:
        _writable(directory)
    except OSError:
        pass
    shutil.rmtree(directory)


def _write_manifest(directory: Path, manifest: Mapping[str, Any]) -> None:
    """Replace the manifest atomically (the directory is made writable for
    the rename, then read-only again)."""
    mode = stat.S_IMODE(directory.stat().st_mode)
    os.chmod(directory, mode | stat.S_IWUSR)
    try:
        fd, tmp = tempfile.mkstemp(prefix=".manifest-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(manifest, sort_keys=True))
            os.chmod(tmp, 0o444)
            os.replace(tmp, directory / _MANIFEST)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    finally:
        os.chmod(directory, mode)


def _seal(directory: Path, manifest: Mapping[str, Any]) -> None:
    """Make an installed copy read-only (files ``0444``, the executable
    ``0555``, directories ``0555``) and stamp its executable."""
    executable = directory / str(manifest["executable"])
    for root, dirs, files in os.walk(directory, topdown=False):
        for name in files:
            path = Path(root) / name
            if not path.is_symlink():
                path.chmod(0o555 if path == executable else 0o444)
        for name in dirs:
            path = Path(root) / name
            if not path.is_symlink():
                path.chmod(0o555)
    os.chmod(directory, 0o555)
    _write_manifest(directory, {**manifest, "stamp": _stamp(executable.stat())})


def _cached(directory: Path, zip_sha: str, expected_exe: str | None, *, rehash: bool = False,
            ) -> tuple[Path, dict[str, Any]] | None:
    """The verified executable of a cached install and its manifest; None
    when there is none (a directory left by an older installer, without
    manifest, is removed); ``InstallError`` when the cached copy is not what
    it should be. The executable is hashed only when its stamp no longer
    matches (or ``rehash``)."""
    if not directory.exists():
        return None
    manifest = _read_manifest(directory)
    if manifest is None:
        _remove(directory)  # unverifiable: install again, verified
        return None
    executable = directory / str(manifest.get("executable", ""))
    if manifest.get("zip_sha256") != f"sha256:{zip_sha}" or executable.parent != directory \
            or not executable.is_file():
        raise InstallError(f"cached provider {directory} does not match its install manifest (modified?): "
                           "remove the directory to install it again")
    recorded = manifest.get("executable_sha256")
    if expected_exe is not None and recorded != expected_exe:
        raise InstallError(f"cached provider {directory}: its install manifest records {recorded}, buldoz.lock "
                           f"pins {expected_exe} (modified?): remove {directory}")
    st = executable.stat()
    if rehash or manifest.get("stamp") != _stamp(st):
        actual = f"sha256:{_sha256_file(executable)}"
        if actual != recorded:
            raise InstallError(f"cached provider executable {executable} hashes to {actual}, expected "
                               f"{recorded} (modified?): remove {directory}")
        try:  # hashed again: stamp it (a restored cache pays the hash once)
            _seal(directory, manifest)
            manifest = _read_manifest(directory) or manifest
        except OSError:
            pass  # not ours or read-only: hashed on every use, still correct
    return executable, manifest


def verify_installed(zip_hash: str, expected_exe: str | None = None) -> Path | None:
    """Re-hash the cached copy of the archive ``zip_hash`` (``sha256:<hex>``)
    against its manifest and, if given, the lock's executable hash
    (``bdz lock verify``). None when it is not installed."""
    hex_ = _zip_hex(zip_hash)
    found = _cached(cache_root() / hex_, hex_, expected_exe, rehash=True)
    return found[0] if found else None


def prune(keep: Iterable[str], *, dry_run: bool = False, now: float | None = None) -> list[dict[str, Any]]:
    """Remove the cached providers whose zip hash is not in ``keep``
    (``sha256:<hex>`` values: every hash of the locks to keep), and staging
    directories of installs that did not finish a day ago. Returns
    ``[{path, zip_sha256, bytes}]`` of what was (``dry_run``: would be)
    removed; other entries of the cache directory are left alone."""
    kept = {str(k).removeprefix("sha256:").lower() for k in keep}
    root = cache_root()
    now = time.time() if now is None else now
    removed: list[dict[str, Any]] = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return removed
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        if _HEX.fullmatch(entry.name):
            if entry.name in kept:
                continue
            zip_sha = f"sha256:{entry.name}"
        elif entry.name.startswith("tmp") and now - entry.stat().st_mtime > _STALE_TEMP_S:
            zip_sha = None
        else:
            continue
        size = sum(p.lstat().st_size for p in entry.rglob("*") if p.is_file() and not p.is_symlink())
        if not dry_run:
            _remove(entry)
        removed.append({"path": str(entry), "zip_sha256": zip_sha, "bytes": size})
    return removed


# ---------------------------------------------------------------------------- registry


def _signed_hashes(sums: bytes, name: str, version: str) -> dict[str, str]:
    """``{os_arch: "sha256:<zip>"}`` for every archive of this release the
    (signed) ``SHA256SUMS`` lists, by the registry naming convention
    ``terraform-provider-<name>_<version>_<os>_<arch>.zip``."""
    prefix = f"terraform-provider-{name}_{version}_"
    out: dict[str, str] = {}
    for line in sums.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        digest, filename = parts[0].lower(), parts[1].lstrip("*")
        os_arch = filename[len(prefix):-len(".zip")]
        if filename.startswith(prefix) and filename.endswith(".zip") and _HEX.fullmatch(digest) \
                and _OS_ARCH.fullmatch(os_arch):
            out[os_arch] = f"sha256:{digest}"
    return out


def _listed(sums: bytes) -> dict[str, str]:
    return {line.split()[1].lstrip("*"): line.split()[0].lower()
            for line in sums.decode("utf-8", "replace").splitlines() if len(line.split()) == 2}


def resolve(source: str, version: str, *, os_arch: tuple[str, str] | None = None, signing_keys: Iterable[str] = (),
            fetch: Fetch | None = None, gpg: str = "gpg") -> tuple[dict[str, Any], dict[str, Any]]:
    """Ask the registry about a release, without downloading it: (download
    metadata for ``os_arch``, pin ``{source, version, protocols, hashes}``).
    ``SHA256SUMS``'s signature is verified against the trusted keys; every
    hash in the pin comes from that signed file, and the metadata's
    ``shasum`` and ``packages`` hashes must agree with it."""
    fetch = fetch or _get
    host, namespace, name = _split_source(source)
    system, arch = os_arch or current_platform()
    key = f"{system}_{arch}"
    trusted = _trusted_keys(host, namespace, signing_keys)
    if not trusted:
        raise InstallError(f"{source}: no signing key is pinned for {host}/{namespace}; check the publisher's key "
                           "fingerprint and list it in the provider's `signing_keys` (13 § Providers)")
    discovery = json.loads(fetch(f"https://{host}/.well-known/terraform.json"))
    base = discovery.get("providers.v1")
    if not base:
        raise InstallError(f"{host} does not offer providers.v1")
    if base.startswith("/"):
        base = f"https://{host}{base}"
    meta = json.loads(fetch(f"{base.rstrip('/')}/{namespace}/{name}/{version}/download/{system}/{arch}"))

    signature_url = meta.get("shasums_signature_url")
    if not signature_url:
        raise InstallError(f"{source}: the registry gives no SHA256SUMS signature")
    sums = fetch(meta["shasums_url"])
    keys = [k.get("ascii_armor", "") for k in ((meta.get("signing_keys") or {}).get("gpg_public_keys") or [])]
    verify_signature(sums, fetch(signature_url), public_keys=keys, trusted=trusted, gpg=gpg)

    shasum = str(meta.get("shasum", "")).lower()
    if _listed(sums).get(meta["filename"]) != shasum or not _HEX.fullmatch(shasum):
        raise InstallError(f"{meta['filename']} is not listed with sha256 {shasum} in the signed SHA256SUMS")
    hashes = _signed_hashes(sums, name, version)
    hashes[key] = f"sha256:{shasum}"
    for os_arch_key, package in sorted((meta.get("packages") or {}).items()):
        for value in package.get("hashes") or []:
            if isinstance(value, str) and value.startswith("zh:") and os_arch_key in hashes \
                    and hashes[os_arch_key] != "sha256:" + value[3:].lower():
                raise InstallError(f"{source} {version} {os_arch_key}: the registry's package hash {value} is not "
                                   f"the signed SHA256SUMS's {hashes[os_arch_key]}")
    protocols = [str(p) for p in meta.get("protocols") or []]
    pin = {"source": source, "version": version, "hashes": dict(sorted(hashes.items()))}
    if protocols:
        pin["protocols"] = protocols
    return meta, pin


# ---------------------------------------------------------------------------- install


def install(source: str, version: str, *, os_arch: tuple[str, str] | None = None,
            expected: Mapping[str, Any] | None = None, signing_keys: Iterable[str] = (),
            fetch: Fetch | None = None, gpg: str = "gpg") -> tuple[Path, dict[str, Any]]:
    """Return (path of the provider executable, lock pin).

    ``expected``: the lock file's pin for this provider (``{hashes,
    executables?, protocols?}``), or None when there is none: a registry
    answer, archive or cached copy that differs from it is refused.
    ``signing_keys``: fingerprints trusted for this source besides
    ``TRUSTED_SIGNING_KEYS``."""
    _, _, name = _split_source(source)
    system, arch = os_arch or current_platform()
    key = f"{system}_{arch}"
    pinned_zips: Mapping[str, str] = (expected or {}).get("hashes") or {}
    pinned_exes: Mapping[str, str] = (expected or {}).get("executables") or {}

    def pin_of(hashes: Mapping[str, str], manifest: Mapping[str, Any], protocols: Any) -> dict[str, Any]:
        pin = {"source": source, "version": version, "hashes": dict(sorted(hashes.items())),
               "executables": dict(sorted({**pinned_exes, key: manifest["executable_sha256"]}.items()))}
        if protocols:
            pin["protocols"] = list(protocols)
        return pin

    # This platform's archive pinned and its copy in the cache: no registry call, no hash.
    if key in pinned_zips:
        zip_sha = _zip_hex(pinned_zips[key])
        found = _cached(cache_root() / zip_sha, zip_sha, pinned_exes.get(key))
        if found is not None:
            executable, manifest = found
            return executable, pin_of(pinned_zips, manifest,
                                      (expected or {}).get("protocols") or manifest.get("protocols"))

    meta, resolved = resolve(source, version, os_arch=(system, arch), signing_keys=signing_keys, fetch=fetch,
                             gpg=gpg)
    hashes = resolved["hashes"]
    for os_arch_key, pinned in sorted(pinned_zips.items()):
        if os_arch_key in hashes and hashes[os_arch_key] != pinned:
            raise InstallError(f"{source} {version} {os_arch_key}: the registry serves {hashes[os_arch_key]}, "
                               f"buldoz.lock pins {pinned}")
    zip_sha = _zip_hex(hashes[key])
    target = cache_root() / zip_sha
    found = _cached(target, zip_sha, pinned_exes.get(key))
    if found is None:
        _download(meta, target, name, zip_sha, protocols=resolved.get("protocols") or [], fetch=fetch or _get)
        found = _cached(target, zip_sha, pinned_exes.get(key))
        assert found is not None
    return found[0], pin_of(hashes, found[1], resolved.get("protocols"))


def _download(meta: Mapping[str, Any], target: Path, name: str, expected_sha: str, *, protocols: list[str],
              fetch: Fetch) -> None:
    """Download (its hash already signed: ``resolve``), check and unpack
    into ``target``, then seal it (read-only, stamped)."""
    data = fetch(meta["download_url"])
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected_sha:
        raise InstallError(f"{meta['filename']}: sha256 {actual} != the signed SHA256SUMS's {expected_sha}")

    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        archive = Path(tmp) / "archive.zip"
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
        manifest = {
            "zip_sha256": f"sha256:{expected_sha}",
            "executable": executable.name,
            "executable_sha256": f"sha256:{_sha256_file(executable)}",
            "protocols": protocols,
        }
        (unpacked / _MANIFEST).write_text(json.dumps(manifest, sort_keys=True), "utf-8")
        try:
            unpacked.rename(target)
        except OSError:
            if not target.exists():
                raise
            return  # another process installed it first: _cached verifies its copy
    try:
        _seal(target, manifest)
    except OSError:
        pass  # sealed by a concurrent installer, or not ours: _cached hashes it


def _find_executable(directory: Path, name: str) -> Path | None:
    if not directory.is_dir():
        return None
    for candidate in sorted(directory.iterdir()):
        if candidate.is_file() and candidate.name.startswith(f"terraform-provider-{name}"):
            return candidate
    return None
