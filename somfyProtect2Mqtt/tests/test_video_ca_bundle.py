"""Tests for the CA bundle used only for video.myfox.io."""

from unittest.mock import MagicMock

import certifi
import somfy_protect.api as api_module
from somfy_protect.api import BASE_URL, VIDEO_EXTRA_CA, VIDEO_URL, SomfyProtectApi, video_ca_bundle

ROOT_SUBJECT_MARKER = "DigiCert Global Root CA (G1)"


def _api_with_response():
    sso = MagicMock()
    response = MagicMock(status_code=200)
    sso.request.return_value = (response, False)
    return SomfyProtectApi(sso=sso), sso


def test_extra_root_is_shipped():
    with open(VIDEO_EXTRA_CA, "r", encoding="ascii") as extra_file:
        content = extra_file.read()
    assert ROOT_SUBJECT_MARKER in content
    assert content.count("-----BEGIN CERTIFICATE-----") == 1


def test_bundle_contains_certifi_and_extra_root(monkeypatch):
    monkeypatch.setattr(api_module, "_VIDEO_CA_BUNDLE", None)
    path = video_ca_bundle()
    with open(path, "r", encoding="ascii") as bundle_file:
        bundle = bundle_file.read()
    with open(certifi.where(), "r", encoding="ascii") as certifi_file:
        assert certifi_file.read().strip() in bundle
    assert ROOT_SUBJECT_MARKER in bundle
    assert video_ca_bundle() == path


def test_bundle_falls_back_to_certifi_when_root_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(api_module, "_VIDEO_CA_BUNDLE", None)
    monkeypatch.setattr(api_module, "VIDEO_EXTRA_CA", str(tmp_path / "missing.pem"))
    assert video_ca_bundle() == certifi.where()


def test_video_requests_use_the_bundle(monkeypatch):
    monkeypatch.setattr(api_module, "video_ca_bundle", lambda: "/tmp/bundle.pem")
    api, sso = _api_with_response()
    api.get("/event/site/s/device/d/events", base_url=VIDEO_URL)
    assert sso.request.call_args.kwargs["verify"] == "/tmp/bundle.pem"


def test_other_requests_keep_default_verification():
    api, sso = _api_with_response()
    api.get("/v3/site", base_url=BASE_URL)
    assert "verify" not in sso.request.call_args.kwargs
