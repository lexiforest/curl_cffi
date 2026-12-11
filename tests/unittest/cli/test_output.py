import argparse

import pytest

from curl_cffi.const import CurlHttpVersion
from curl_cffi.cli.output import (
    _http_ver_label,
    _sanitize_filename,
    determine_print_spec,
    handle_download,
)


@pytest.mark.parametrize(
    "version, expected",
    [
        (CurlHttpVersion.V1_0, "1.0"),
        (CurlHttpVersion.V1_1, "1.1"),
        (CurlHttpVersion.V2_0, "2"),
        (CurlHttpVersion.V2TLS, "2"),
        (CurlHttpVersion.V2_PRIOR_KNOWLEDGE, "2"),
        (CurlHttpVersion.V3, "3"),
        (CurlHttpVersion.V3ONLY, "3"),
        (999, "1.1"),
    ],
)
def test_http_ver_label(version, expected):
    r = argparse.Namespace(http_version=version)
    assert _http_ver_label(r) == expected


def _make_args(**overrides):
    defaults = dict(
        print_spec=None,
        verbose=False,
        headers_only=False,
        body_only=False,
        download=False,
        quiet=False,
    )
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


@pytest.mark.parametrize(
    "overrides, expected",
    [
        (dict(print_spec="Hh"), "Hh"),
        (dict(quiet=True), ""),
        (dict(verbose=True), "HhBb"),
        (dict(headers_only=True), "h"),
        (dict(body_only=True), "b"),
        (dict(download=True), "h"),
    ],
)
def test_determine_print_spec(overrides, expected):
    assert determine_print_spec(_make_args(**overrides)) == expected


@pytest.mark.parametrize(
    "input, expected",
    [
        ("report.pdf", "report.pdf"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\test\\file.txt", "file.txt"),
        ("file name (1).txt", "file_name__1_.txt"),
        ("file\x00name.txt", "filename.txt"),
        ("", "download"),
        ("???", "___"),
    ],
)
def test_sanitize_filename(input, expected):
    assert _sanitize_filename(input) == expected


class _FakeResponse:
    def __init__(self, content: bytes = b"payload", headers: dict | None = None):
        self.content = content
        self.headers = headers or {}


def test_download_does_not_overwrite_existing_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".bashrc").write_text("orig")
    headers = {"content-disposition": 'attachment; filename=".bashrc"'}
    with pytest.raises(SystemExit):
        handle_download(
            _FakeResponse(headers=headers), "https://example.com/f", quiet=True
        )
    assert (tmp_path / ".bashrc").read_text() == "orig"
    assert sorted(p.name for p in tmp_path.iterdir()) == [".bashrc"]


def test_download_writes_new_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    headers = {"content-disposition": 'attachment; filename="file.zip"'}
    handle_download(_FakeResponse(headers=headers), "https://example.com/f", quiet=True)
    assert (tmp_path / "file.zip").read_bytes() == b"payload"


@pytest.mark.parametrize("absolute", [True, False])
def test_download_output_keeps_directories(tmp_path, monkeypatch, absolute):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "sub").mkdir()
    target = tmp_path / "sub" / "x.html"
    output_path = str(target) if absolute else "sub/x.html"
    handle_download(
        _FakeResponse(), "https://example.com/f", output_path=output_path, quiet=True
    )
    assert target.read_bytes() == b"payload"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sub"]


def test_download_output_does_not_overwrite_either(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "file.zip").write_text("orig")
    with pytest.raises(SystemExit):
        handle_download(
            _FakeResponse(), "https://example.com/f", output_path="file.zip", quiet=True
        )
    assert (tmp_path / "file.zip").read_text() == "orig"


def test_download_overwrite_replaces_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "file.zip").write_text("orig")
    headers = {"content-disposition": 'attachment; filename="file.zip"'}
    handle_download(
        _FakeResponse(headers=headers),
        "https://example.com/f",
        quiet=True,
        overwrite=True,
    )
    assert (tmp_path / "file.zip").read_bytes() == b"payload"
