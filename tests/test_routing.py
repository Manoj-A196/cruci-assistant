import asyncio
from unittest.mock import AsyncMock
from backend.services import llm_router as r


def test_fallback_mid_turn(monkeypatch):
    monkeypatch.setattr(r, "_PROVIDER_COOLDOWN", {})
    first = {"provider":"gemini", "model":"g", "assistant_msg":{"role":"assistant"},
             "tool_calls":[{"id":"one","name":"read_screen_text","args":{}}]}
    gem = AsyncMock(side_effect=[first, RuntimeError("429 quota")])
    nim = AsyncMock(return_value={"provider":"nvidia","model":"n","text":"done","assistant_msg":{}})
    tool = AsyncMock(return_value={"ok":True})
    monkeypatch.setattr(r, "_call_gemini_step", gem)
    monkeypatch.setattr(r, "_call_nvidia_step", nim)
    monkeypatch.setattr(r, "execute_tool", tool)
    cfg = {"gemini_api_key":"fake", "nvidia_api_key":"fake"}
    result = asyncio.run(r.run_agentic_turn("system", [{"role":"user","content":"test"}], cfg=cfg))
    assert result["ok"] and result["fallback_used"] and result["provider"] == "nvidia"
    tool.assert_awaited_once()
    assert nim.await_args.args[2][-2]["tool_call_id"] == "one"
    assert r.get_ordered_providers(cfg)[0] == "nvidia"
    r.reset_provider_cooldowns()
    assert r.get_ordered_providers(cfg)[0] == "gemini"


def test_nvidia_only(monkeypatch):
    monkeypatch.setattr(r, "_PROVIDER_COOLDOWN", {})
    gem = AsyncMock()
    monkeypatch.setattr(r, "_call_gemini_step", gem)
    monkeypatch.setattr(r, "_call_nvidia_step", AsyncMock(side_effect=RuntimeError("401 fake-secret")))
    cfg = {"gemini_api_key":"fake", "nvidia_api_key":"fake", "ai_provider_order":"nvidia_only"}
    result = asyncio.run(r.run_agentic_turn("test", [], cfg=cfg))
    assert not result["ok"] and "fake-secret" not in str(result)
    gem.assert_not_awaited()
