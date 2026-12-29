import json
import os
from typing import get_args

import pytest

import curl_cffi
from curl_cffi.fingerprints import (
    ClientLiteral,
    Fingerprint,
    FingerprintManager,
    _get_default_config_dir,
)


@pytest.fixture(autouse=True)
def clear_fingerprint_cache():
    FingerprintManager.load_fingerprints.cache_clear()
    yield
    FingerprintManager.load_fingerprints.cache_clear()


def test_client_literal_includes_tor_and_volley():
    clients = get_args(ClientLiteral)
    assert "tor" in clients
    assert "volley" in clients


def test_get_default_config_dir_linux_xdg(monkeypatch):
    if os.name != "posix":
        pytest.skip("POSIX default config path test")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/tmp/xdg-config")

    assert _get_default_config_dir() == "/tmp/xdg-config/impersonate"


def test_get_default_config_dir_linux_fallback(monkeypatch):
    if os.name != "posix":
        pytest.skip("POSIX default config path test")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("HOME", "/home/tester")

    assert _get_default_config_dir() == "/home/tester/.config/impersonate"


def test_get_default_config_dir_macos(monkeypatch):
    if os.name != "posix":
        pytest.skip("POSIX default config path test")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("HOME", "/Users/tester")

    assert _get_default_config_dir() == "/Users/tester/.config/impersonate"


def test_get_default_config_dir_windows(monkeypatch):
    if os.name != "nt":
        pytest.skip("Windows default config path test")
    monkeypatch.setenv("APPDATA", r"C:\Users\tester\AppData\Roaming")

    assert _get_default_config_dir() == r"C:\Users\tester\AppData\Roaming\impersonate"


def test_get_config_dir_prefers_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("IMPERSONATE_CONFIG_DIR", str(tmp_path))

    assert FingerprintManager.get_config_dir() == str(tmp_path)


def test_get_api_key_prefers_environment_override(monkeypatch, tmp_path):
    monkeypatch.setenv("IMPERSONATE_CONFIG_DIR", str(tmp_path))
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"api_key": "imp_config"}))
    monkeypatch.setenv("IMPERSONATE_API_KEY", "imp_env")

    assert FingerprintManager.get_api_key() == "imp_env"


def test_get_api_key_falls_back_to_config_file(monkeypatch, tmp_path):
    monkeypatch.setenv("IMPERSONATE_CONFIG_DIR", str(tmp_path))
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"api_key": "imp_config"}))
    monkeypatch.delenv("IMPERSONATE_API_KEY", raising=False)

    assert FingerprintManager.get_api_key() == "imp_config"


def test_get_fingerprint_returns_editable_copy(monkeypatch, tmp_path):
    monkeypatch.setenv("IMPERSONATE_CONFIG_DIR", str(tmp_path))
    fingerprint_path = tmp_path / "fingerprints.json"
    fingerprint_path.write_text(
        json.dumps(
            {
                "edge_146_macos_26": {
                    "headers": {
                        "User-Agent": "fingerprint-ua",
                        "Accept": "text/html",
                    }
                }
            }
        )
    )

    fingerprint = curl_cffi.get_fingerprint("edge_146_macos_26")

    assert fingerprint.headers["User-Agent"] == "fingerprint-ua"
    fingerprint.headers["User-Agent"] = "custom-ua"
    assert fingerprint.headers["User-Agent"] == "custom-ua"
    assert FingerprintManager.get_fingerprint("edge_146_macos_26").headers[
        "User-Agent"
    ] == ("fingerprint-ua")


def test_get_fingerprint_unknown_target_raises_key_error(monkeypatch, tmp_path):
    monkeypatch.setenv("IMPERSONATE_CONFIG_DIR", str(tmp_path))

    with pytest.raises(KeyError, match="Fingerprint target not found"):
        curl_cffi.get_fingerprint("missing-target")


def test_get_fingerprint_returns_native_target_copy(monkeypatch, tmp_path):
    monkeypatch.setenv("IMPERSONATE_CONFIG_DIR", str(tmp_path))

    fingerprint = curl_cffi.get_fingerprint("chrome120")

    assert fingerprint.client == "chrome"
    assert fingerprint.headers == {}


def test_parse_fingerprints_keeps_http3_and_websocket_fields():
    payload = {
        "custom": {
            "http3_tls_signature_hashes": [
                "ecdsa_secp256r1_sha256",
                "rsa_pss_rsae_sha256",
            ],
            "http3_headers": {"User-Agent": "h3-agent"},
            "http3_header_order": "User-Agent",
            "http3_tls_supported_groups": ["X25519", "P-256"],
            "ws_headers": {"User-Agent": "ws-agent"},
            "ws_header_order": "User-Agent",
            "ws_disable_session_ticket": True,
            "ws_tls_cert_compression": [],
        }
    }

    fingerprint = FingerprintManager._parse_fingerprints(payload)["custom"]

    assert fingerprint.http3_tls_signature_hashes == [
        "ecdsa_secp256r1_sha256",
        "rsa_pss_rsae_sha256",
    ]
    assert fingerprint.http3_headers == {"User-Agent": "h3-agent"}
    assert fingerprint.http3_header_order == "User-Agent"
    assert fingerprint.http3_tls_supported_groups == ["X25519", "P-256"]
    assert fingerprint.ws_headers == {"User-Agent": "ws-agent"}
    assert fingerprint.ws_header_order == "User-Agent"
    assert fingerprint.ws_disable_session_ticket is True
    assert fingerprint.ws_tls_cert_compression == []


def test_parse_fingerprints_keeps_tls_trust_anchors():
    payload = {
        "custom": {
            "tls_trust_anchors": ["2.5.4.3", "2.5.4.10"],
        }
    }

    fingerprint = FingerprintManager._parse_fingerprints(payload)["custom"]

    assert fingerprint.tls_trust_anchors == ["2.5.4.3", "2.5.4.10"]
    assert Fingerprint().tls_trust_anchors is None
