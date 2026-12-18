from unittest.mock import MagicMock
import asyncio
import pytest
from fastapi import HTTPException
from backend.services import apple_calls as ap


def test_apple_voip(monkeypatch):
    cfg = {"bundle_id":"com.example.cruci","environment":"development"}
    doc = MagicMock()
    monkeypatch.setattr(ap,"config",lambda:cfg)
    monkeypatch.setattr(ap,"device",lambda:doc)
    sub = {**cfg,"token":"ac"*32}
    with pytest.raises(HTTPException):
        ap.register({**sub,"environment":"production"})
    ap.register(sub)
    doc.set.assert_called_once_with(sub)
    doc.get.return_value.to_dict.return_value = sub
    client = MagicMock()
    monkeypatch.setattr(ap.httpx,"Client",client)
    monkeypatch.setattr(ap,"provider_token",lambda slot:"mock")
    post = client.return_value.__enter__.return_value.post
    post.return_value.status_code = 200
    assert asyncio.run(ap.notify("abcdef123456"))
    assert post.call_args.args[0].startswith("https://api.sandbox.push.apple.com/")
    h = post.call_args.kwargs["headers"]
    assert (h["apns-expiration"],h["apns-push-type"],h["apns-topic"]) == ("0","voip","com.example.cruci.voip")
    assert post.call_args.kwargs["json"] == {"aps":{},"call_id":"abcdef123456"}
    post.return_value.status_code = 410
    assert not asyncio.run(ap.notify("abcdef123456"))
    doc.delete.assert_called_once()


def test_free_mode(monkeypatch,tmp_path):
    monkeypatch.setattr(ap,"CONFIG",tmp_path/"missing.json")
    assert not asyncio.run(ap.notify("abcdef123456"))
    with pytest.raises(HTTPException) as err:
        ap.register({})
    assert err.value.status_code == 503
