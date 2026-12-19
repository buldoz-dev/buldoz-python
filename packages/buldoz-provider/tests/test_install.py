"""Offline checks of the provider installer's integrity rules (network-free:
the registry is replaced by an in-memory fake, signed with a throw-away
OpenPGP key; one test checks a recorded OpenTofu registry answer)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import zipfile
from pathlib import Path

import pytest

from buldoz_provider import install as inst

pytestmark = pytest.mark.skipif(shutil.which("gpg") is None, reason="GnuPG not installed")

RECORDED = Path(__file__).parent / "data" / "opentofu-random-3.6.3"
RECORDED_AWS = Path(__file__).parent / "data" / "opentofu-aws-6.75.0"
PLATFORM = ("linux", "amd64")


def _zip(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buffer.getvalue()


class Signer:
    """A throw-away OpenPGP key (ed25519, no passphrase) in its own home."""

    def __init__(self, home: Path, uid: str):
        home.mkdir(mode=0o700)
        self.base = ["gpg", "--batch", "--no-tty", "--homedir", str(home), "--passphrase", "",
                     "--pinentry-mode", "loopback"]
        subprocess.run([*self.base, "--quick-gen-key", uid, "ed25519", "sign", "never"], check=True,
                       capture_output=True, timeout=120)
        out = subprocess.run([*self.base, "--with-colons", "--fingerprint"], check=True, capture_output=True,
                             text=True).stdout
        self.fingerprint = next(line.split(":")[9] for line in out.splitlines() if line.startswith("fpr:"))
        self.armor = subprocess.run([*self.base, "--armor", "--export", self.fingerprint], check=True,
                                    capture_output=True, text=True).stdout

    def sign(self, data: bytes) -> bytes:
        return subprocess.run([*self.base, "--detach-sign", "-o", "-"], input=data, check=True,
                              capture_output=True).stdout


@pytest.fixture(scope="module")
def signers(tmp_path_factory):
    root = tmp_path_factory.mktemp("gpg")
    return Signer(root / "good", "Buldoz test <good@example.test>"), Signer(root / "evil", "Evil <evil@x.test>")


class Registry:
    def __init__(self, signer: Signer):
        self.signer = signer
        self.files: dict[str, bytes] = {}
        self.fetched: list[str] = []

    def serve(self, zip_bytes: bytes, *, listed_sum: str | None = None, shasum: str | None = None,
              signer: Signer | None = None, packages: dict | None = None, others: dict | None = None) -> None:
        """``others``: {os_arch: hex} listed in SHA256SUMS besides this platform."""
        real = hashlib.sha256(zip_bytes).hexdigest()
        signer = signer or self.signer
        meta = {
            "filename": "terraform-provider-demo_1.0.0_linux_amd64.zip",
            "download_url": "https://dl/demo.zip",
            "shasums_url": "https://dl/SHA256SUMS",
            "shasums_signature_url": "https://dl/SHA256SUMS.sig",
            "shasum": shasum or real,
            "protocols": ["5.0"],
            "signing_keys": {"gpg_public_keys": [{"ascii_armor": signer.armor}]},
            "packages": packages or {},
        }
        lines = [f"{listed_sum or real}  {meta['filename']}"]
        lines += [f"{digest}  terraform-provider-demo_1.0.0_{os_arch}.zip" for os_arch, digest in (others or {}).items()]
        sums = ("\n".join(sorted(lines, key=lambda line: line.split()[1])) + "\n").encode()
        self.files.update({
            "https://reg/.well-known/terraform.json": json.dumps({"providers.v1": "/v1/providers/"}).encode(),
            "https://reg/v1/providers/ns/demo/1.0.0/download/linux/amd64": json.dumps(meta).encode(),
            "https://dl/demo.zip": zip_bytes,
            "https://dl/SHA256SUMS": sums,
            "https://dl/SHA256SUMS.sig": signer.sign(sums),
        })

    def fetch(self, url: str) -> bytes:
        self.fetched.append(url)
        return self.files[url]

    def install(self, **kwargs):
        kwargs.setdefault("signing_keys", [self.signer.fingerprint])
        return inst.install("reg/ns/demo", "1.0.0", os_arch=PLATFORM, fetch=self.fetch, **kwargs)


@pytest.fixture
def registry(monkeypatch, tmp_path, signers):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    return Registry(signers[0])


@pytest.fixture
def hashed(monkeypatch):
    """The executables the installer hashes, in order."""
    seen: list[str] = []
    real = inst._sha256_file

    def counting(path):
        seen.append(Path(path).name)
        return real(path)

    monkeypatch.setattr(inst, "_sha256_file", counting)
    return seen


EXE = {"terraform-provider-demo_v1.0.0": b"#!/bin/sh\n", "README.md": b"demo\n"}
EXE_SHA = "sha256:" + hashlib.sha256(b"#!/bin/sh\n").hexdigest()


def _tamper(path: Path, data: bytes) -> None:
    path.parent.chmod(0o755)
    path.chmod(0o755)
    path.write_bytes(data)


def test_installs_and_pins_every_signed_platform(registry, hashed):
    archive = _zip(EXE)
    registry.serve(archive, others={"darwin_arm64": "a" * 64, "openbsd_386": "c" * 64},
                   packages={"darwin_arm64": {"hashes": ["zh:" + "a" * 64, "h1:x"]}})
    path, pin = registry.install()
    assert path.name == "terraform-provider-demo_v1.0.0" and path.stat().st_mode & 0o100
    # every platform of the signed SHA256SUMS, whatever `packages` lists
    assert pin["hashes"] == {"linux_amd64": "sha256:" + hashlib.sha256(archive).hexdigest(),
                             "darwin_arm64": "sha256:" + "a" * 64, "openbsd_386": "sha256:" + "c" * 64}
    assert pin["executables"] == {"linux_amd64": EXE_SHA} and pin["protocols"] == ["5.0"]
    # sealed: read-only, stamped
    directory = path.parent
    assert stat.S_IMODE(directory.stat().st_mode) == 0o555 and stat.S_IMODE(path.stat().st_mode) == 0o555
    assert stat.S_IMODE((directory / "README.md").stat().st_mode) == 0o444
    manifest = json.loads((directory / ".buldoz-install.json").read_text())
    assert manifest["stamp"]["size"] == len(b"#!/bin/sh\n") and manifest["protocols"] == ["5.0"]
    registry.fetched.clear()
    hashed.clear()
    again, _ = registry.install()
    assert again == path and "https://dl/demo.zip" not in registry.fetched  # served from the cache
    assert hashed == []  # and not hashed again


def test_package_hash_disagreeing_with_the_signed_sums_is_refused(registry):
    registry.serve(_zip(EXE), others={"darwin_arm64": "a" * 64},
                   packages={"darwin_arm64": {"hashes": ["zh:" + "b" * 64]}})
    with pytest.raises(inst.InstallError, match="darwin_arm64.*not the signed SHA256SUMS"):
        registry.install()
    assert "https://dl/demo.zip" not in registry.fetched


def test_package_hash_missing_from_the_signed_sums_is_not_pinned(registry):
    registry.serve(_zip(EXE), packages={"darwin_arm64": {"hashes": ["zh:" + "a" * 64]}})
    _, pin = registry.install()
    assert set(pin["hashes"]) == {"linux_amd64"}  # unsigned: not recorded


def test_pinned_cached_copy_needs_no_registry_call_and_no_hash(registry, hashed):
    registry.serve(_zip(EXE))
    path, pin = registry.install()
    registry.fetched.clear()
    hashed.clear()
    again, same = registry.install(expected=pin)
    assert again == path and registry.fetched == [] and hashed == []
    assert same == pin


def test_zip_pinned_on_another_platform_needs_no_registry_call_once_installed(registry, hashed):
    """A lock written on another machine pins this platform's zip but not its
    executable (strict mode writes nothing): the cached copy is enough."""
    registry.serve(_zip(EXE))
    path, pin = registry.install()
    registry.fetched.clear()
    hashed.clear()
    again, got = registry.install(expected={"hashes": pin["hashes"]})
    assert again == path and registry.fetched == [] and hashed == []
    assert got["executables"] == {"linux_amd64": EXE_SHA}


def test_tampered_cached_executable_is_refused(registry):
    registry.serve(_zip(EXE))
    path, pin = registry.install()
    _tamper(path, b"#!/bin/sh\necho pwned\n")
    with pytest.raises(inst.InstallError, match="modified"):
        registry.install()
    with pytest.raises(inst.InstallError, match="modified"):
        registry.install(expected=pin)


def test_tamper_keeping_size_and_mtime_is_caught_by_ctime(registry):
    registry.serve(_zip(EXE))
    path, pin = registry.install()
    before = path.stat()
    _tamper(path, b"#!/bin/sh#\n"[: before.st_size])
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))  # mtime set back; ctime cannot be
    assert path.stat().st_size == before.st_size
    with pytest.raises(inst.InstallError, match="modified"):
        registry.install(expected=pin)


def test_restored_cache_is_hashed_once_then_stamped_again(registry, hashed, tmp_path):
    """A cache copied elsewhere and back (CI cache restore): new inode and
    ctime, same content → hashed once, then trusted again by its stamp."""
    registry.serve(_zip(EXE))
    path, pin = registry.install()
    providers = path.parent.parent
    saved = tmp_path / "saved"
    shutil.copytree(providers, saved, copy_function=shutil.copy2)
    inst._remove(path.parent)
    shutil.copytree(saved, providers, dirs_exist_ok=True, copy_function=shutil.copy2)
    registry.fetched.clear()
    hashed.clear()
    assert registry.install(expected=pin)[0] == path and hashed == [path.name]
    hashed.clear()
    assert registry.install(expected=pin)[0] == path and hashed == [] and registry.fetched == []


def test_tampered_cache_with_rewritten_manifest_is_refused_by_the_lock(registry):
    registry.serve(_zip(EXE))
    path, pin = registry.install()
    evil = b"#!/bin/sh\necho pwned\n"
    _tamper(path, evil)
    manifest = path.parent / ".buldoz-install.json"
    data = json.loads(manifest.read_text())
    manifest.chmod(0o644)
    manifest.write_text(json.dumps({**data, "executable_sha256": "sha256:" + hashlib.sha256(evil).hexdigest(),
                                    "stamp": inst._stamp(path.stat())}))
    with pytest.raises(inst.InstallError, match="modified"):
        registry.install(expected=pin)  # the lock's executable hash is the anchor


def test_cache_without_manifest_is_installed_again(registry):
    registry.serve(_zip(EXE))
    path, _ = registry.install()
    path.parent.chmod(0o755)
    (path.parent / ".buldoz-install.json").unlink()  # as an older installer left it
    _tamper(path, b"stale")
    again, _ = registry.install()
    assert again.read_bytes() == b"#!/bin/sh\n"


def test_registry_answer_differing_from_the_lock_is_refused_before_download(registry):
    registry.serve(_zip(EXE))
    with pytest.raises(inst.InstallError, match="buldoz.lock pins"):
        registry.install(expected={"hashes": {"linux_amd64": "sha256:" + "0" * 64}})
    assert "https://dl/demo.zip" not in registry.fetched


def test_other_platform_pin_differing_from_the_registry_is_refused(registry):
    registry.serve(_zip(EXE), others={"darwin_arm64": "a" * 64})
    with pytest.raises(inst.InstallError, match="darwin_arm64"):
        registry.install(expected={"hashes": {"darwin_arm64": "sha256:" + "b" * 64}})
    assert "https://dl/demo.zip" not in registry.fetched


def test_signature_by_an_untrusted_key_is_refused(registry, signers):
    registry.serve(_zip(EXE), signer=signers[1])  # the registry serves the attacker's key with it
    with pytest.raises(inst.InstallError, match="not a trusted signing key"):
        registry.install()
    assert "https://dl/demo.zip" not in registry.fetched


def test_altered_sha256sums_is_refused(registry):
    registry.serve(_zip(EXE))
    registry.files["https://dl/SHA256SUMS"] += b"\n"
    with pytest.raises(inst.InstallError, match="signature"):
        registry.install()


def test_no_pinned_key_for_an_unknown_namespace(registry):
    registry.serve(_zip(EXE))
    with pytest.raises(inst.InstallError, match="signing_keys"):
        registry.install(signing_keys=[])
    assert registry.fetched == []


def test_refuses_registry_shasum_not_in_the_signed_sums(registry):
    registry.serve(_zip({"terraform-provider-demo": b"x"}), shasum="0" * 64)
    with pytest.raises(inst.InstallError, match="signed SHA256SUMS"):
        registry.install()


def test_refuses_archive_not_matching_the_signed_sums(registry):
    archive = _zip({"terraform-provider-demo": b"x"})
    registry.serve(archive, listed_sum="f" * 64, shasum="f" * 64)
    with pytest.raises(inst.InstallError, match="signed SHA256SUMS"):
        registry.install()


def test_refuses_path_traversal(registry):
    registry.serve(_zip({"../evil": b"x"}))
    with pytest.raises(inst.InstallError, match="unsafe path"):
        registry.install()


def test_source_must_have_three_parts():
    with pytest.raises(inst.InstallError):
        inst.install("hashicorp/random", "1.0.0")


def test_a_lock_hash_naming_no_directory_is_refused(registry):
    with pytest.raises(inst.InstallError, match="not a sha256"):
        registry.install(expected={"hashes": {"linux_amd64": "sha256:../../etc"}})


# ---------------------------------------------------------------------------- verify, prune


def test_verify_installed_always_hashes(registry, hashed):
    registry.serve(_zip(EXE))
    path, pin = registry.install()
    zip_hash = pin["hashes"]["linux_amd64"]
    hashed.clear()
    assert inst.verify_installed(zip_hash, EXE_SHA) == path and hashed == [path.name]
    assert inst.verify_installed("sha256:" + "0" * 64) is None  # not installed
    with pytest.raises(inst.InstallError, match="buldoz.lock pins"):
        inst.verify_installed(zip_hash, "sha256:" + "1" * 64)
    _tamper(path, b"#!/bin/sh\n")  # same bytes, rewritten: hashes the same
    assert inst.verify_installed(zip_hash, EXE_SHA) == path
    _tamper(path, b"#!/bin/sh\necho pwned\n")
    with pytest.raises(inst.InstallError, match="modified"):
        inst.verify_installed(zip_hash, EXE_SHA)


def test_prune_keeps_what_a_lock_names(registry):
    registry.serve(_zip(EXE))
    path, pin = registry.install()
    root = inst.cache_root()
    other = root / ("e" * 64)
    other.mkdir()
    (other / "terraform-provider-x").write_bytes(b"12345")
    inst._seal(other, {"executable": "terraform-provider-x"})
    stale, fresh, foreign = root / "tmpstale", root / "tmpfresh", root / "notes"
    for directory in (stale, fresh, foreign):
        directory.mkdir()
    os.utime(stale, (0, 0))
    planned = inst.prune(pin["hashes"].values(), dry_run=True)
    assert [(Path(r["path"]).name, r["zip_sha256"]) for r in planned] == [
        ("e" * 64, "sha256:" + "e" * 64), ("tmpstale", None)]
    assert planned[0]["bytes"] == 5 + len((other / ".buldoz-install.json").read_bytes())
    assert other.exists() and stale.exists()
    assert inst.prune(pin["hashes"].values()) == planned
    assert not other.exists() and not stale.exists()
    assert path.is_file() and fresh.exists() and foreign.exists()
    assert inst.prune([]) and not path.parent.exists()


def test_recorded_opentofu_signature_matches_the_pinned_key():
    """The real registry answer for hashicorp/random 3.6.3 (recorded
    2026-12-17): SHA256SUMS signed by OpenTofu's key, pinned for
    registry.opentofu.org/hashicorp."""
    meta = json.loads((RECORDED / "meta.json").read_text())
    sums, sig = (RECORDED / "SHA256SUMS").read_bytes(), (RECORDED / "SHA256SUMS.sig").read_bytes()
    keys = [k["ascii_armor"] for k in meta["signing_keys"]["gpg_public_keys"]]
    trusted = inst.TRUSTED_SIGNING_KEYS[("registry.opentofu.org", "hashicorp")]
    assert inst.verify_signature(sums, sig, public_keys=keys, trusted=trusted) == trusted[0]
    with pytest.raises(inst.InstallError, match="not a trusted"):
        inst.verify_signature(sums, sig, public_keys=keys, trusted=["0" * 40])
    with pytest.raises(inst.InstallError):
        inst.verify_signature(sums.replace(b"21a15a", b"21a15b"), sig, public_keys=keys, trusted=trusted)


def test_gpg_missing_fails_closed(registry):
    registry.serve(_zip(EXE))
    with pytest.raises(inst.InstallError, match="GnuPG"):
        registry.install(gpg=os.path.join("/nonexistent", "gpg"))


def _recorded_aws(url: str) -> bytes:
    """registry.opentofu.org and GitHub as they answered for hashicorp/aws
    6.75.0 (recorded 2026-12-19); the 166 MiB archive itself is not
    recorded: fetching it fails."""
    meta = json.loads((RECORDED_AWS / "meta.json").read_text())
    files = {
        "https://registry.opentofu.org/.well-known/terraform.json": "terraform.json",
        "https://registry.opentofu.org/v1/providers/hashicorp/aws/6.75.0/download/linux/amd64": "meta.json",
        meta["shasums_url"]: "SHA256SUMS",
        meta["shasums_signature_url"]: "SHA256SUMS.sig",
    }
    if url not in files:
        raise OSError(f"offline: {url}")
    return (RECORDED_AWS / files[url]).read_bytes()


def test_recorded_opentofu_aws_answer_pins_every_platform():
    """hashicorp/aws 6.75.0 from registry.opentofu.org (tf-aws.md
    § Acquisition): SHA256SUMS signed by OpenTofu's pinned key; the pin
    carries the 15 platforms it lists (openbsd and solaris among them),
    each equal to the registry's `packages` hash."""
    meta, pin = inst.resolve("registry.opentofu.org/hashicorp/aws", "6.75.0", os_arch=PLATFORM,
                             fetch=_recorded_aws)
    assert meta["filename"] == "terraform-provider-aws_6.75.0_linux_amd64.zip"
    assert pin["protocols"] == ["5.0"] and len(pin["hashes"]) == 15
    assert pin["hashes"]["linux_amd64"] == \
        "sha256:165a8e11567121976a305d34aad552e5ee0a1f971b74f005e0afd0492b0062be"
    assert {"openbsd_386", "solaris_amd64", "linux_arm64", "darwin_arm64"} <= set(pin["hashes"])
    for os_arch, package in meta["packages"].items():
        assert "zh:" + pin["hashes"][os_arch].removeprefix("sha256:") in package["hashes"]


def test_recorded_aws_answer_against_a_lock(monkeypatch, tmp_path):
    """A lock pinning another linux_arm64 archive is refused before the
    download; one matching it gets as far as the download (offline here)."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    _, pin = inst.resolve("registry.opentofu.org/hashicorp/aws", "6.75.0", os_arch=PLATFORM, fetch=_recorded_aws)
    wrong = {"hashes": {**pin["hashes"], "linux_arm64": "sha256:" + "0" * 64}}
    with pytest.raises(inst.InstallError, match="linux_arm64.*buldoz.lock pins"):
        inst.install("registry.opentofu.org/hashicorp/aws", "6.75.0", os_arch=PLATFORM, expected=wrong,
                     fetch=_recorded_aws)
    with pytest.raises(OSError, match="offline: .*linux_amd64.zip"):
        inst.install("registry.opentofu.org/hashicorp/aws", "6.75.0", os_arch=PLATFORM, expected=pin,
                     fetch=_recorded_aws)
    # HashiCorp's key (registry.terraform.io) does not vouch for OpenTofu's rebuild
    meta = json.loads((RECORDED_AWS / "meta.json").read_text())
    with pytest.raises(inst.InstallError, match="not a trusted signing key"):
        inst.verify_signature((RECORDED_AWS / "SHA256SUMS").read_bytes(),
                              (RECORDED_AWS / "SHA256SUMS.sig").read_bytes(),
                              public_keys=[k["ascii_armor"] for k in meta["signing_keys"]["gpg_public_keys"]],
                              trusted=inst.TRUSTED_SIGNING_KEYS[("registry.terraform.io", "hashicorp")])
