"""Offline checks of the provider installer's integrity rules (network-free:
the registry is replaced by an in-memory fake, signed with a throw-away
OpenPGP key; one test checks a recorded OpenTofu registry answer)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from buldoz_provider import install as inst

pytestmark = pytest.mark.skipif(shutil.which("gpg") is None, reason="GnuPG not installed")

RECORDED = Path(__file__).parent / "data" / "opentofu-random-3.6.3"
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
              signer: Signer | None = None, packages: dict | None = None) -> None:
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
        sums = f"{listed_sum or real}  {meta['filename']}\n".encode()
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


EXE = {"terraform-provider-demo_v1.0.0": b"#!/bin/sh\n"}


def test_installs_and_pins_zip_and_executable_hashes(registry):
    archive = _zip(EXE)
    registry.serve(archive, packages={"darwin_arm64": {"hashes": ["zh:" + "a" * 64, "h1:x"]}})
    path, pin = registry.install()
    assert path.name == "terraform-provider-demo_v1.0.0" and path.stat().st_mode & 0o100
    assert pin["hashes"] == {"linux_amd64": "sha256:" + hashlib.sha256(archive).hexdigest(),
                             "darwin_arm64": "sha256:" + "a" * 64}  # every platform the registry lists
    assert pin["executables"] == {"linux_amd64": "sha256:" + hashlib.sha256(b"#!/bin/sh\n").hexdigest()}
    registry.fetched.clear()
    again, _ = registry.install()
    assert again == path and "https://dl/demo.zip" not in registry.fetched  # served from the cache


def test_pinned_cached_copy_needs_no_registry_call(registry):
    registry.serve(_zip(EXE))
    path, pin = registry.install()
    registry.fetched.clear()
    again, same = registry.install(expected=pin)
    assert again == path and registry.fetched == [] and same["executables"] == pin["executables"]


def test_tampered_cached_executable_is_refused(registry):
    registry.serve(_zip(EXE))
    path, pin = registry.install()
    path.write_bytes(b"#!/bin/sh\necho pwned\n")
    with pytest.raises(inst.InstallError, match="modified"):
        registry.install()
    with pytest.raises(inst.InstallError, match="modified"):
        registry.install(expected=pin)


def test_tampered_cache_with_rewritten_manifest_is_refused_by_the_lock(registry):
    registry.serve(_zip(EXE))
    path, pin = registry.install()
    evil = b"#!/bin/sh\necho pwned\n"
    path.write_bytes(evil)
    manifest = path.parent / ".buldoz-install.json"
    data = json.loads(manifest.read_text())
    manifest.write_text(json.dumps({**data, "executable_sha256": "sha256:" + hashlib.sha256(evil).hexdigest()}))
    with pytest.raises(inst.InstallError, match="modified"):
        registry.install(expected=pin)  # the lock's executable hash is the anchor


def test_cache_without_manifest_is_installed_again(registry):
    registry.serve(_zip(EXE))
    path, _ = registry.install()
    (path.parent / ".buldoz-install.json").unlink()  # as an older installer left it
    path.write_bytes(b"stale")
    again, _ = registry.install()
    assert again.read_bytes() == b"#!/bin/sh\n"


def test_registry_answer_differing_from_the_lock_is_refused_before_download(registry):
    registry.serve(_zip(EXE))
    with pytest.raises(inst.InstallError, match="buldoz.lock pins"):
        registry.install(expected={"hashes": {"linux_amd64": "sha256:" + "0" * 64}})
    assert "https://dl/demo.zip" not in registry.fetched


def test_other_platform_pin_differing_from_the_registry_is_refused(registry):
    registry.serve(_zip(EXE), packages={"darwin_arm64": {"hashes": ["zh:" + "a" * 64]}})
    with pytest.raises(inst.InstallError, match="darwin_arm64"):
        registry.install(expected={"hashes": {"darwin_arm64": "sha256:" + "b" * 64}})


def test_signature_by_an_untrusted_key_is_refused(registry, signers):
    registry.serve(_zip(EXE), signer=signers[1])  # the registry serves the attacker's key with it
    with pytest.raises(inst.InstallError, match="not a trusted signing key"):
        registry.install()


def test_altered_sha256sums_is_refused(registry):
    registry.serve(_zip(EXE))
    registry.files["https://dl/SHA256SUMS"] += b"\n"
    with pytest.raises(inst.InstallError, match="signature"):
        registry.install()


def test_no_pinned_key_for_an_unknown_namespace(registry):
    registry.serve(_zip(EXE))
    with pytest.raises(inst.InstallError, match="signing_keys"):
        registry.install(signing_keys=[])


def test_refuses_archive_not_matching_registry_shasum(registry):
    registry.serve(_zip({"terraform-provider-demo": b"x"}), shasum="0" * 64)
    with pytest.raises(inst.InstallError, match="registry shasum"):
        registry.install()


def test_refuses_archive_not_listed_in_sha256sums(registry):
    registry.serve(_zip({"terraform-provider-demo": b"x"}), listed_sum="f" * 64)
    with pytest.raises(inst.InstallError, match="SHA256SUMS"):
        registry.install()


def test_refuses_path_traversal(registry):
    registry.serve(_zip({"../evil": b"x"}))
    with pytest.raises(inst.InstallError, match="unsafe path"):
        registry.install()


def test_source_must_have_three_parts():
    with pytest.raises(inst.InstallError):
        inst.install("hashicorp/random", "1.0.0")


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
