"""Unified AI LLM router with seamless Gemini -> NVIDIA NIM fallback and token compaction."""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any

import httpx
from google import genai
from google.genai import types

from backend.config import get_effective_runtime_config
from backend.tools.registry import compact_tool_result, execute_tool, get_gemini_tools

# Provider cooldown tracker: provider -> (until_monotonic_ts, last_reason)
_PROVIDER_COOLDOWN: dict[str, tuple[float, str]] = {}

DEFAULT_NVIDIA_MODELS = [
    "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "nvidia/nemotron-3-ultra-550b-a55b",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
    "meta/llama-3.3-70b-instruct",
]

_THINK_TAG_RE = re.compile(r"<think>.*?</think>\s*", flags=re.DOTALL | re.IGNORECASE)


def reset_provider_cooldowns() -> None:
    _PROVIDER_COOLDOWN.clear()


def mark_provider_cooldown(provider: str, reason: str = "", seconds: float = 45.0) -> None:
    _PROVIDER_COOLDOWN[provider] = (time.monotonic() + max(5.0, seconds), reason[:240])


def get_provider_status() -> dict[str, Any]:
    now = time.monotonic()
    out: dict[str, Any] = {}
    for p, (until_ts, reason) in list(_PROVIDER_COOLDOWN.items()):
        rem = max(0.0, until_ts - now)
        if rem > 0:
            out[p] = {"cooling_down": True, "remaining_s": round(rem, 1), "reason": reason}
        else:
            _PROVIDER_COOLDOWN.pop(p, None)
    return out


def is_fallback_worthy_error(exc: Exception) -> tuple[bool, float]:
    """Return (should_cooldown_and_fallback, cooldown_seconds) for rate/quota/auth/upstream failures."""
    msg = str(exc).lower()
    if any(k in msg for k in ("429", "resource_exhausted", "quota", "rate limit", "too many requests", "exhausted")):
        return True, 45.0
    if any(k in msg for k in ("401", "403", "api key", "invalid_argument", "permission_denied", "unauthorized")):
        return True, 120.0
    if any(k in msg for k in ("500", "502", "503", "504", "unavailable", "overloaded", "timeout", "timed out")):
        return True, 20.0
    return False, 15.0


def _clean_model_reply(text: str) -> str:
    return _THINK_TAG_RE.sub("", (text or "")).strip()


def _schema_to_json_schema(schema: Any) -> dict[str, Any]:
    """Convert google.genai.types.Schema (or dict) into standard OpenAI JSON Schema."""
    if schema is None:
        return {"type": "object", "properties": {}}
    if isinstance(schema, dict):
        raw = dict(schema)
    elif hasattr(schema, "model_dump"):
        raw = schema.model_dump(exclude_none=True)
    else:
        return {"type": "object", "properties": {}}

    out: dict[str, Any] = {}
    if "type" in raw and raw["type"] is not None:
        t = str(raw["type"]).split(".")[-1].lower()
        out["type"] = t
    if "description" in raw and raw["description"]:
        out["description"] = str(raw["description"])
    if "enum" in raw and raw["enum"]:
        out["enum"] = list(raw["enum"])
    if "required" in raw and raw["required"]:
        out["required"] = list(raw["required"])
    if "properties" in raw and isinstance(raw["properties"], dict):
        out["properties"] = {k: _schema_to_json_schema(v) for k, v in raw["properties"].items()}
    if "items" in raw and raw["items"] is not None:
        out["items"] = _schema_to_json_schema(raw["items"])
    if out.get("type") == "object" and "properties" not in out:
        out["properties"] = {}
    return out


def gemini_tools_to_openai(tools: list[types.Tool]) -> list[dict[str, Any]]:
    """Convert Gemini Tool FunctionDeclarations into OpenAI/NVIDIA NIM tools JSON."""
    out: list[dict[str, Any]] = []
    for t in tools:
        for decl in getattr(t, "function_declarations", None) or []:
            params = _schema_to_json_schema(getattr(decl, "parameters", None))
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": decl.name,
                        "description": decl.description or "",
                        "parameters": params,
                    },
                }
            )
    return out


def get_ordered_providers(cfg: dict[str, Any]) -> list[str]:
    """Return enabled providers ordered by preference and active rate-limit cooldowns."""
    has_gemini = bool(cfg.get("gemini_api_key"))
    has_nvidia = bool(cfg.get("nvidia_api_key"))
    order_pref = cfg.get("ai_provider_order", "gemini_then_nvidia")

    if order_pref == "gemini_only":
        candidates = ["gemini"] if has_gemini else []
    elif order_pref == "nvidia_only":
        candidates = ["nvidia"] if has_nvidia else []
    elif order_pref == "nvidia_then_gemini":
        candidates = [p for p in ("nvidia", "gemini") if (has_nvidia if p == "nvidia" else has_gemini)]
    else:
        candidates = [p for p in ("gemini", "nvidia") if (has_gemini if p == "gemini" else has_nvidia)]

    now = time.monotonic()
    healthy: list[str] = []
    cooling: list[str] = []
    for p in candidates:
        entry = _PROVIDER_COOLDOWN.get(p)
        if entry and entry[0] > now:
            cooling.append(p)
        else:
            _PROVIDER_COOLDOWN.pop(p, None)
            healthy.append(p)
    return healthy + cooling


def _to_gemini_contents(messages: list[dict[str, Any]]) -> list[types.Content]:
    contents: list[types.Content] = []
    for msg in messages:
        role = msg.get("role")
        if role == "user":
            txt = (msg.get("content") or "").strip()
            if not txt:
                continue
            if contents and contents[-1].role == "user" and not any(
                getattr(p, "function_response", None) for p in (contents[-1].parts or [])
            ):
                prev = contents[-1].parts[0].text or ""
                contents[-1] = types.Content(role="user", parts=[types.Part.from_text(text=f"{prev}\n{txt}")])
            else:
                contents.append(types.Content(role="user", parts=[types.Part.from_text(text=txt)]))
        elif role == "assistant":
            raw_content = msg.get("_gemini_content")
            if raw_content is not None:
                contents.append(raw_content)
                continue
            parts: list[types.Part] = []
            if msg.get("content"):
                parts.append(types.Part.from_text(text=str(msg["content"])))
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                args_raw = fn.get("arguments", "{}")
                try:
                    args = json.loads(args_raw) if isinstance(args_raw, str) else dict(args_raw or {})
                except Exception:
                    args = {}
                parts.append(types.Part.from_function_call(name=fn.get("name", ""), args=args))
            if parts:
                contents.append(types.Content(role="model", parts=parts))
        elif role == "tool":
            name = str(msg.get("name", ""))
            try:
                parsed = json.loads(msg.get("content") or "{}")
                resp_obj = parsed if isinstance(parsed, dict) else {"result": parsed}
            except Exception:
                resp_obj = {"result": msg.get("content", "")}
            part = types.Part.from_function_response(name=name, response=resp_obj)
            if contents and contents[-1].role == "user" and all(
                getattr(p, "function_response", None) is not None for p in (contents[-1].parts or [])
            ):
                contents[-1].parts.append(part)
            else:
                contents.append(types.Content(role="user", parts=[part]))
    return contents


def _to_openai_messages(sys_prompt: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
    for msg in messages:
        role = msg.get("role")
        if role == "user":
            txt = (msg.get("content") or "").strip()
            if not txt:
                continue
            if out[-1]["role"] == "user" and isinstance(out[-1].get("content"), str):
                out[-1]["content"] += f"\n{txt}"
            else:
                out.append({"role": "user", "content": txt})
        elif role == "assistant":
            item: dict[str, Any] = {"role": "assistant", "content": msg.get("content") or None}
            if msg.get("tool_calls"):
                item["tool_calls"] = msg["tool_calls"]
            elif not item["content"]:
                item["content"] = ""
            out.append(item)
        elif role == "tool":
            out.append(
                {
                    "role": "tool",
                    "tool_call_id": msg.get("tool_call_id") or f"call_{uuid.uuid4().hex[:8]}",
                    "name": msg.get("name", ""),
                    "content": str(msg.get("content") or "{}"),
                }
            )
    return out


async def _call_gemini_step(
    cfg: dict[str, Any],
    sys_prompt: str,
    messages: list[dict[str, Any]],
    tools: list[types.Tool],
    timeout_ms: int = 35000,
) -> dict[str, Any]:
    http_opts_kwargs: dict[str, Any] = {"timeout": timeout_ms}
    if hasattr(types, "HttpRetryOptions"):
        http_opts_kwargs["retry_options"] = types.HttpRetryOptions(attempts=1)
    client = genai.Client(
        api_key=cfg["gemini_api_key"],
        http_options=types.HttpOptions(**http_opts_kwargs) if hasattr(types, "HttpOptions") else None,
    )
    contents = _to_gemini_contents(messages)
    candidate_models = list(
        dict.fromkeys(
            [
                cfg.get("agent_model") or "gemini-3.5-flash-lite",
                "gemini-3.5-flash-lite",
                "gemini-4-hydrogen",
                "gemini-3.1-flash-lite",
            ]
        )
    )
    last_exc: Exception | None = None
    for model_name in candidate_models:
        try:
            gen_kwargs: dict[str, Any] = {"system_instruction": sys_prompt, "tools": tools}
            if cfg.get("token_efficient_mode", True):
                gen_kwargs["max_output_tokens"] = 1400
            if hasattr(types, "ThinkingConfig"):
                if "hydrogen" in model_name or "neon" in model_name or "carbon" in model_name:
                    gen_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level="low")
                elif "3.5-flash-lite" in model_name:
                    gen_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level="minimal")
            resp = await client.aio.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(**gen_kwargs),
            )
            candidate = resp.candidates[0] if resp.candidates else None
            if not candidate or not candidate.content:
                raise RuntimeError("Empty Gemini response")

            fn_calls = []
            text_parts = []
            for p in candidate.content.parts or []:
                if getattr(p, "function_call", None):
                    fc = p.function_call
                    fn_calls.append(
                        {
                            "id": getattr(fc, "id", None) or f"call_{uuid.uuid4().hex[:8]}",
                            "name": fc.name,
                            "args": dict(fc.args or {}),
                        }
                    )
                elif getattr(p, "text", None):
                    text_parts.append(p.text)

            openai_tcs = [
                {
                    "id": tc["id"],
                    "type": "function",
                    "function": {"name": tc["name"], "arguments": json.dumps(tc["args"], ensure_ascii=False)},
                }
                for tc in fn_calls
            ]
            return {
                "provider": "gemini",
                "model": model_name,
                "text": "\n".join(text_parts).strip(),
                "tool_calls": fn_calls,
                "assistant_msg": {
                    "role": "assistant",
                    "content": "\n".join(text_parts).strip(),
                    "tool_calls": openai_tcs,
                    "_gemini_content": candidate.content,
                },
            }
        except Exception as exc:
            last_exc = exc
            if cfg.get("nvidia_api_key") and is_fallback_worthy_error(exc)[0]:
                raise
            continue
    raise last_exc or RuntimeError("All Gemini models failed")


async def _call_nvidia_step(
    cfg: dict[str, Any],
    sys_prompt: str,
    messages: list[dict[str, Any]],
    openai_tools: list[dict[str, Any]],
    timeout_s: float = 45.0,
) -> dict[str, Any]:
    api_key = cfg["nvidia_api_key"]
    base_url = (cfg.get("nvidia_base_url") or "https://integrate.api.nvidia.com/v1").rstrip("/")
    raw_models = [m.strip() for m in str(cfg.get("nvidia_model") or "").split(",") if m.strip()]
    candidate_models = list(dict.fromkeys(raw_models + DEFAULT_NVIDIA_MODELS))

    payload_msgs = _to_openai_messages(sys_prompt, messages)
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    last_exc: Exception | None = None
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        for model_name in candidate_models:
            body: dict[str, Any] = {
                "model": model_name,
                "messages": payload_msgs,
                "temperature": 0.2,
                "max_tokens": 1400 if cfg.get("token_efficient_mode", True) else 2400,
            }
            if openai_tools:
                body["tools"] = openai_tools
                body["tool_choice"] = "auto"

            try:
                resp = await client.post(f"{base_url}/chat/completions", headers=headers, json=body)
                if resp.status_code == 400 and openai_tools and "tool" in resp.text.lower():
                    # Retry without tool schema if a specific fallback model rejects tools
                    body.pop("tools", None)
                    body.pop("tool_choice", None)
                    resp = await client.post(f"{base_url}/chat/completions", headers=headers, json=body)
                if resp.status_code >= 400:
                    raise RuntimeError(f"NVIDIA NIM HTTP {resp.status_code}")
                data = resp.json()
                choice = (data.get("choices") or [{}])[0]
                msg = choice.get("message") or {}
                raw_text = _clean_model_reply(str(msg.get("content") or ""))
                raw_tcs = msg.get("tool_calls") or []
                fn_calls: list[dict[str, Any]] = []
                norm_tcs: list[dict[str, Any]] = []
                for tc in raw_tcs:
                    fn = tc.get("function") or {}
                    name = str(fn.get("name") or "").strip()
                    if not name:
                        continue
                    args_str = fn.get("arguments") or "{}"
                    try:
                        args = json.loads(args_str) if isinstance(args_str, str) else dict(args_str)
                    except Exception:
                        args = {}
                    tc_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}")
                    fn_calls.append({"id": tc_id, "name": name, "args": args})
                    norm_tcs.append(
                        {
                            "id": tc_id,
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                        }
                    )
                return {
                    "provider": "nvidia",
                    "model": model_name,
                    "text": raw_text,
                    "tool_calls": fn_calls,
                    "assistant_msg": {
                        "role": "assistant",
                        "content": raw_text,
                        "tool_calls": norm_tcs,
                    },
                }
            except Exception as exc:
                last_exc = exc
                if any(code in str(exc) for code in ("401", "403", "429")):
                    raise
                continue
    raise last_exc or RuntimeError("All NVIDIA NIM models failed")


async def run_agentic_turn(
    sys_prompt: str,
    messages: list[dict[str, Any]],
    *,
    channel: str = "text",
    include_background_launcher: bool = True,
    max_steps: int = 10,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run a multi-step tool-calling conversation with automatic Gemini <-> NVIDIA fallback."""
    cfg = cfg or get_effective_runtime_config()
    providers = get_ordered_providers(cfg)
    if not providers:
        return {
            "ok": False,
            "reply": "No AI API key configured. Add GEMINI_API_KEY and/or NVIDIA_API_KEY in Settings (⚙️) or .env.",
            "tool_events": [],
            "provider": "none",
            "model": "",
            "fallback_used": False,
        }

    if channel=="google":
        from backend.services.assistant_hub import declarations
        gemini_tools=[types.Tool(function_declarations=declarations(private=True))]
    else:
        gemini_tools = get_gemini_tools(include_background_launcher=include_background_launcher)
    openai_tools = gemini_tools_to_openai(gemini_tools)

    work_messages = list(messages)
    tool_events: list[dict[str, Any]] = []
    inline_shots: list[dict[str, str]] = []
    used_provider = providers[0]
    used_model = ""
    fallback_used = False
    primary_provider = "nvidia" if cfg.get("ai_provider_order") == "nvidia_then_gemini" else "gemini"
    last_err: Exception | None = None

    for _step in range(max_steps):
        step_res: dict[str, Any] | None = None
        ordered_now = get_ordered_providers(cfg)
        for p in ordered_now:
            try:
                if p == "gemini":
                    step_res = await _call_gemini_step(cfg, sys_prompt, work_messages, gemini_tools)
                else:
                    step_res = await _call_nvidia_step(cfg, sys_prompt, work_messages, openai_tools)
                if not step_res.get("text") and not step_res.get("tool_calls"):
                    raise RuntimeError("Empty provider response")
                used_provider = step_res["provider"]
                used_model = step_res["model"]
                if used_provider != primary_provider and primary_provider in ordered_now:
                    fallback_used = True
                elif used_provider != ordered_now[0]:
                    fallback_used = True
                last_err = None
                break
            except Exception as exc:
                last_err = exc
                should_cool, secs = is_fallback_worthy_error(exc)
                if should_cool:
                    mark_provider_cooldown(p, type(exc).__name__, seconds=secs)
                continue

        if step_res is None:
            break

        work_messages.append(step_res["assistant_msg"])
        fn_calls = step_res.get("tool_calls") or []
        if not fn_calls:
            out: dict[str, Any] = {
                "ok": True,
                "reply": ("Pending approval. Open Assistant > Review to inspect the proposed changes."
                          if any(e["result"].get("status")=="pending" for e in tool_events)
                          else step_res.get("text") or "Completed."),
                "tool_events": tool_events,
                "provider": used_provider,
                "model": used_model,
                "fallback_used": fallback_used,
            }
            if inline_shots:
                out["screenshots"] = inline_shots
            return out

        for tc in fn_calls:
            res = await execute_tool(tc["name"], tc["args"], channel=channel)
            shot_b64 = res.pop("_attach_jpeg_b64", None)
            if shot_b64 and res.get("ok", True):
                inline_shots.append(
                    {
                        "screenshot_b64": str(shot_b64),
                        "saved_path": str(res.get("saved_path") or ""),
                        "saved_name": str(res.get("saved_name") or ""),
                        "original_resolution": str(res.get("original_resolution") or ""),
                    }
                )
            compact_res = compact_tool_result(res)
            from backend.tools.registry import public_receipt
            tool_events.append({"tool": tc["name"], "args": {}, "result": public_receipt(res)})
            work_messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "name": tc["name"],
                    "content": json.dumps({"result": compact_res}, ensure_ascii=False, default=str),
                }
            )

    if last_err is not None:
        return {
            "ok": False,
            "reply": "AI provider unavailable. Check provider keys and quota, then retry.",
            "tool_events": tool_events,
            "provider": used_provider,
            "model": used_model,
            "fallback_used": fallback_used,
        }
    return {
        "ok": False,
        "reply": "Step limit reached. Check the last tool result before continuing.",
        "tool_events": tool_events,
        "provider": used_provider,
        "model": used_model,
        "fallback_used": fallback_used,
    }
