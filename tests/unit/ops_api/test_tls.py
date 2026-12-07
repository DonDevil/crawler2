"""The operational API over TLS: client-side certificate validation, plaintext refusal, and that
authentication and scopes still hold on the encrypted listener. Throwaway certificates (openssl)."""

from __future__ import annotations

import shutil
import ssl
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

import httpx
import pytest

from crawler2.ops_api.auth import TokenStore, issue_token
from crawler2.ops_api.server import build_server
from tests.unit.ops_api.test_ops_api import FakeBackend

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl binary")


def _sh(*args: str, cwd: Path) -> None:
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)  # noqa: S603


def _ca(directory: Path, name: str) -> tuple[Path, Path]:
    key, pem = directory / f"{name}.key", directory / f"{name}.pem"
    _sh(
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key.name,
        "-out", pem.name, "-days", "2", "-subj", f"/CN={name}",
        "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=keyCertSign",
        cwd=directory,
    )  # fmt: skip
    return key, pem


def _server_cert(
    directory: Path, ca_key: Path, ca_pem: Path, san: str, name: str
) -> tuple[Path, Path]:
    key, csr, pem, ext = (directory / f"{name}.{x}" for x in ("key", "csr", "pem", "ext"))
    _sh("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", key.name, "-out", csr.name,
        "-subj", f"/CN={name}", cwd=directory)  # fmt: skip
    ext.write_text(f"subjectAltName={san}\nbasicConstraints=CA:FALSE\n")
    _sh("openssl", "x509", "-req", "-in", csr.name, "-CA", ca_pem.name, "-CAkey", ca_key.name,
        "-CAcreateserial", "-out", pem.name, "-days", "2", "-extfile", ext.name,
        cwd=directory)  # fmt: skip
    return key, pem


class Rig(NamedTuple):
    url: str
    ca: Path
    other_ca: Path
    tokens: dict[str, str]
    plain_url: str


def _serve(cert: tuple[Path, Path], tokens: Path) -> Iterator[Any]:
    server = build_server(
        FakeBackend(), TokenStore.load(tokens), host="127.0.0.1", port=0,
        tls_cert=str(cert[1]), tls_key=str(cert[0]),
    )  # fmt: skip
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    ca_key, ca_pem = _ca(tmp_path, "ops-test-ca")
    _, other_pem = _ca(tmp_path, "unrelated-ca")
    good = _server_cert(tmp_path, ca_key, ca_pem, "IP:127.0.0.1,DNS:localhost", "good")
    tokens_path = tmp_path / "tokens.json"
    tokens = {
        "read": issue_token(tokens_path, "reader", {"ops:read"}),
        "control": issue_token(tokens_path, "controller", {"ops:read", "ops:control"}),
        "admin": issue_token(tokens_path, "admin", {"ops:admin"}),
    }
    for port in _serve(good, tokens_path):
        yield Rig(
            f"https://127.0.0.1:{port}", ca_pem, other_pem, tokens, f"http://127.0.0.1:{port}"
        )


def _ctx(ca: Path) -> ssl.SSLContext:
    return ssl.create_default_context(cafile=str(ca))


def _hdr(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_valid_certificate_and_token_succeeds(rig: Rig) -> None:
    r = httpx.get(f"{rig.url}/v1/ready", headers=_hdr(rig.tokens["read"]), verify=_ctx(rig.ca))
    assert r.status_code == 200


def test_certificate_from_an_untrusted_ca_is_rejected(rig: Rig) -> None:
    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
        httpx.get(f"{rig.url}/v1/health", verify=_ctx(rig.other_ca))


def test_system_trust_store_does_not_trust_the_test_ca(rig: Rig) -> None:
    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
        httpx.get(f"{rig.url}/v1/health")


def test_hostname_mismatch_is_rejected(tmp_path: Path) -> None:
    ca_key, ca_pem = _ca(tmp_path, "ca2")
    wrong = _server_cert(tmp_path, ca_key, ca_pem, "DNS:ops.other.example", "wrong")
    tokens = tmp_path / "t.json"
    issue_token(tokens, "r", {"ops:read"})
    for port in _serve(wrong, tokens):
        with pytest.raises(
            httpx.ConnectError, match=r"CERTIFICATE_VERIFY_FAILED|IP address mismatch"
        ):
            httpx.get(f"https://127.0.0.1:{port}/v1/health", verify=_ctx(ca_pem))


def test_plaintext_http_to_the_tls_port_is_not_served(rig: Rig) -> None:
    with pytest.raises(httpx.HTTPError):
        httpx.get(f"{rig.plain_url}/v1/health")


def test_missing_and_invalid_tokens_are_401_over_tls(rig: Rig) -> None:
    v = _ctx(rig.ca)
    assert httpx.get(f"{rig.url}/v1/ready", verify=v).status_code == 401
    assert httpx.get(f"{rig.url}/v1/ready", headers=_hdr("nope"), verify=v).status_code == 401
    assert (
        httpx.get(
            f"{rig.url}/v1/ready", headers=_hdr(rig.tokens["read"][:-1]), verify=v
        ).status_code
        == 401
    )


def test_scopes_are_enforced_over_tls(rig: Rig) -> None:
    v = _ctx(rig.ca)
    body = {"reason": "t"}
    post = f"{rig.url}/v1/pause"
    assert (
        httpx.post(post, json=body, headers=_hdr(rig.tokens["read"]), verify=v).status_code == 403
    )
    assert (
        httpx.post(post, json=body, headers=_hdr(rig.tokens["admin"]), verify=v).status_code == 403
    )
    assert (
        httpx.post(post, json=body, headers=_hdr(rig.tokens["control"]), verify=v).status_code
        == 200
    )
    assert (
        httpx.get(f"{rig.url}/v1/ready", headers=_hdr(rig.tokens["admin"]), verify=v).status_code
        == 403
    )


def test_health_stays_open_over_tls(rig: Rig) -> None:
    assert httpx.get(f"{rig.url}/v1/health", verify=_ctx(rig.ca)).status_code == 200


def test_off_loopback_without_certificate_is_refused(tmp_path: Path) -> None:
    tokens = tmp_path / "t.json"
    issue_token(tokens, "r", {"ops:read"})
    for host in ("0.0.0.0", "192.168.1.10"):  # noqa: S104
        with pytest.raises(ValueError, match="requires --tls-cert"):
            build_server(FakeBackend(), TokenStore.load(tokens), host=host, port=0)
