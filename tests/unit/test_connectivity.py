import pytest

from crawler2.core.configuration import Settings
from crawler2.diagnostics.connectivity import run_checks


def _ok(_: Settings) -> str:
    return "fine"


def _down(_: Settings) -> str:
    raise ConnectionRefusedError("refused")


def _bug(_: Settings) -> str:
    raise KeyError("programming error")


def test_reports_each_backend(clean_env: pytest.MonkeyPatch) -> None:
    results = run_checks(Settings(), {"a": _ok, "b": _down})
    assert [(r.backend, r.ok) for r in results] == [("a", True), ("b", False)]
    assert results[1].detail == "ConnectionRefusedError: refused"


def test_unexpected_errors_propagate(clean_env: pytest.MonkeyPatch) -> None:
    with pytest.raises(KeyError):
        run_checks(Settings(), {"a": _bug})


def test_scylla_probe_uses_credentials_and_verified_tls(
    clean_env: pytest.MonkeyPatch, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A secured node (auth + TLS) must not be reported down by a plaintext probe."""
    import ssl

    from crawler2.diagnostics import connectivity

    captured: dict = {}

    class _Row:
        release_version = "6.2.3"

    class _Session:
        def execute(self, _q: str):
            return type("_R", (), {"one": staticmethod(lambda: _Row())})()

    class _Cluster:
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)

        def connect(self):
            return _Session()

        def shutdown(self) -> None:
            pass

    monkeypatch.setattr(connectivity, "Cluster", _Cluster)
    clean_env.setenv("CRAWLER2_SCYLLA__USERNAME", "probe")
    clean_env.setenv("CRAWLER2_SCYLLA__PASSWORD", "pw")
    clean_env.setenv("CRAWLER2_SCYLLA__TLS_ENABLED", "true")
    assert connectivity.check_scylla(Settings()) == "release_version=6.2.3"
    assert captured["auth_provider"].username == "probe"
    ctx = captured["ssl_context"]
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname


def test_scylla_probe_stays_plaintext_without_settings(
    clean_env: pytest.MonkeyPatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    from crawler2.diagnostics import connectivity

    captured: dict = {}

    class _Cluster:
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)
            raise RuntimeError("stop")

    monkeypatch.setattr(connectivity, "Cluster", _Cluster)
    with pytest.raises(RuntimeError):
        connectivity.check_scylla(Settings())
    assert captured["auth_provider"] is None
    assert captured["ssl_context"] is None
