"""Browser automation (Playwright Edge/Chrome) and web research tools."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup
from duckduckgo_search import DDGS
from playwright.async_api import async_playwright

from backend.config import DATA_DIR, get_effective_runtime_config

BROWSER_SCREENSHOT_DIR = DATA_DIR / "screenshots"
BROWSER_SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)


async def web_search(query: str, max_results: int = 6) -> dict[str, Any]:
    """Search the web via DuckDuckGo without needing extra search API keys."""
    def _run() -> list[dict]:
        with DDGS() as ddgs:
            return list(ddgs.text(query, max_results=max(1, min(max_results, 12))))

    try:
        results = await asyncio.to_thread(_run)
        cleaned = [
            {
                "title": r.get("title", ""),
                "url": r.get("href", ""),
                "snippet": r.get("body", ""),
            }
            for r in results
        ]
        return {"ok": True, "query": query, "results": cleaned}
    except Exception as exc:
        return {"ok": False, "query": query, "error": str(exc)}


async def fetch_webpage(url: str, max_chars: int = 16000) -> dict[str, Any]:
    """Fetch a webpage and extract clean readable text and top links."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=20.0) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg"]):
            tag.decompose()
        title = soup.title.string.strip() if soup.title and soup.title.string else ""
        text = "\n".join(line.strip() for line in soup.get_text("\n").splitlines() if line.strip())
        links = []
        for a in soup.find_all("a", href=True)[:25]:
            lbl = a.get_text(strip=True)
            if lbl:
                links.append({"text": lbl[:80], "href": a["href"]})
        return {
            "ok": True,
            "url": str(resp.url),
            "title": title,
            "text": text[:max_chars],
            "links": links,
        }
    except Exception as exc:
        return {"ok": False, "url": url, "error": str(exc)}


async def browser_automate(
    actions: list[dict[str, Any]],
    headless: bool = False,
) -> dict[str, Any]:
    """
    Automate Edge/Chrome using Playwright.
    Supported action objects:
      - {"type": "goto", "url": "https://..."}
      - {"type": "click", "selector": "text=Login"}
      - {"type": "fill", "selector": "#email", "value": "..."}
      - {"type": "press", "selector": "#search", "key": "Enter"}
      - {"type": "wait", "ms": 1500}
      - {"type": "extract_text", "selector": "body"}
      - {"type": "screenshot", "name": "portal.png"}
    """
    if not actions:
        return {"ok": False, "error": "actions list cannot be empty"}

    logs: list[str] = []
    extracted_text = ""
    screenshot_url = ""
    screenshot_path = ""
    downloads_dir = Path(get_effective_runtime_config()["college_workspace"]) / "Downloads"
    downloads_dir.mkdir(parents=True, exist_ok=True)

    async with async_playwright() as p:
        browser = None
        last_err = None
        for channel in ("chrome", "msedge", None):
            try:
                kwargs: dict[str, Any] = {"headless": headless}
                if channel:
                    kwargs["channel"] = channel
                browser = await p.chromium.launch(**kwargs)
                logs.append(f"Launched browser ({channel or 'chromium'})")
                break
            except Exception as exc:
                last_err = exc
        if browser is None:
            return {"ok": False, "error": f"Unable to launch browser: {last_err}"}

        context = await browser.new_context(accept_downloads=True, viewport={"width": 1366, "height": 840})
        page = await context.new_page()

        try:
            for step in actions:
                kind = str(step.get("type", "")).lower().strip()
                if kind == "goto":
                    url = step["url"]
                    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    logs.append(f"Navigated to {page.url}")
                elif kind == "click":
                    sel = step["selector"]
                    await page.locator(sel).first.click(timeout=15000)
                    logs.append(f"Clicked {sel}")
                elif kind == "fill":
                    sel = step["selector"]
                    val = str(step.get("value", ""))
                    await page.locator(sel).first.fill(val, timeout=15000)
                    logs.append(f"Filled {sel}")
                elif kind == "press":
                    sel = step.get("selector", "body")
                    key = step.get("key", "Enter")
                    await page.locator(sel).first.press(key, timeout=15000)
                    logs.append(f"Pressed {key} on {sel}")
                elif kind == "wait":
                    ms = int(step.get("ms", 1000))
                    await page.wait_for_timeout(ms)
                    logs.append(f"Waited {ms}ms")
                elif kind == "extract_text":
                    sel = step.get("selector", "body")
                    txt = await page.locator(sel).first.inner_text(timeout=15000)
                    extracted_text = txt[:16000]
                    logs.append(f"Extracted {len(extracted_text)} chars from {sel}")
                elif kind == "screenshot":
                    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                    fname = step.get("name") or f"browser_{ts}.png"
                    if not fname.endswith(".png"):
                        fname += ".png"
                    out = BROWSER_SCREENSHOT_DIR / Path(fname).name
                    await page.screenshot(path=str(out), full_page=bool(step.get("full_page", False)))
                    screenshot_path = str(out)
                    screenshot_url = f"/api/screenshots/{out.name}"
                    logs.append(f"Saved screenshot {out.name}")
                else:
                    logs.append(f"Skipped unknown step: {kind}")

            if not extracted_text:
                try:
                    extracted_text = (await page.locator("body").inner_text(timeout=5000))[:6000]
                except Exception:
                    pass
            page_title = await page.title()
            current_url = page.url
        except Exception as exc:
            return {
                "ok": False,
                "error": f"Browser automation step failed: {exc}",
                "logs": logs,
                "url": page.url,
            }
        finally:
            await context.close()
            await browser.close()

    return {
        "ok": True,
        "title": page_title,
        "url": current_url,
        "logs": logs,
        "extracted_text": extracted_text,
        "screenshot_path": screenshot_path,
        "screenshot_url": screenshot_url,
    }
