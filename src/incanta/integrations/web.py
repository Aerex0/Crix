"""Web access: search, page reading, and a browser agent.

* ``search(query)``   Tavily when ``TAVILY_API_KEY`` is set, else DuckDuckGo (ddgs, keyless).
* ``fetch_page(url)`` httpx + a readability-lite extractor (main text, no boilerplate).
* ``browse(task)``    browser-use agent driven by *our* LLM settings, so free
                      OpenRouter / OpenCode models work too.

Config (``[web]``): search_provider = "auto"|"tavily"|"ddgs", max_results = 5,
fetch_max_chars = 6000, browser.llm_role = "main", browser.model = "",
browser.headless = false, browser.chrome_profile = "", browser.max_steps = 25.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass, field
from html import unescape
from html.parser import HTMLParser
from typing import Any, Awaitable, Callable

from incanta.config import get_config

log = logging.getLogger("incanta.web")

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36 Incanta/0.2"


@dataclass
class Source:
    title: str
    url: str
    snippet: str = ""


@dataclass
class SearchResult:
    query: str
    answer: str = ""
    sources: list[Source] = field(default_factory=list)
    provider: str = ""

    def render(self, max_sources: int = 5) -> str:
        parts = []
        if self.answer:
            parts.append(self.answer.strip())
        if self.sources:
            parts.append("Sources:")
            for i, s in enumerate(self.sources[:max_sources], 1):
                snip = re.sub(r"\s+", " ", s.snippet).strip()
                if len(snip) > 220:
                    snip = snip[:217] + "..."
                parts.append(f"{i}. {s.title} - {s.url}\n   {snip}")
        return "\n".join(parts) if parts else f"No results for '{self.query}'."


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


def _tavily(query: str, n: int) -> SearchResult:
    from tavily import TavilyClient

    client = TavilyClient(api_key=os.environ["TAVILY_API_KEY"])
    resp = client.search(query, max_results=n, include_answer=True, search_depth="basic")
    return SearchResult(
        query=query,
        answer=resp.get("answer") or "",
        sources=[Source(r.get("title", ""), r.get("url", ""), r.get("content", "")) for r in resp.get("results", [])],
        provider="tavily",
    )


def _ddgs(query: str, n: int) -> SearchResult:
    """Keyless search. Tries engines one at a time (multi-engine calls fail as a whole)."""
    from ddgs import DDGS

    backends = get_config().get("web.ddgs_backends", ["bing", "google", "duckduckgo", "yahoo", "auto"])
    if isinstance(backends, str):
        backends = [b.strip() for b in backends.split(",") if b.strip()]
    last: Exception | None = None
    for backend in backends:
        try:
            results = list(DDGS(timeout=8).text(query, max_results=n, backend=backend) or [])
        except Exception as e:  # noqa: BLE001 - engine down / blocked: try the next one
            last = e
            continue
        sources = [Source(r.get("title", ""), r.get("href") or r.get("url", ""), r.get("body", "")) for r in results]
        sources = [x for x in sources if x.url.startswith(("http://", "https://"))]  # drop engine-relative redirects
        if sources:
            # No synthesized answer from ddgs; the top snippet is usually the best short answer.
            return SearchResult(query=query, answer=sources[0].snippet, sources=sources, provider=f"ddgs:{backend}")
    if last is not None:
        raise last
    return SearchResult(query=query, provider="ddgs")


async def search(query: str, max_results: int | None = None) -> SearchResult:
    cfg = get_config()
    n = int(max_results or cfg.get("web.max_results", 5))
    provider = cfg.get("web.search_provider", "auto")
    order = ["tavily", "ddgs"] if provider in ("auto", "tavily") else ["ddgs"]
    if provider == "auto" and not os.environ.get("TAVILY_API_KEY"):
        order = ["ddgs"]
    last: Exception | None = None
    for name in order:
        try:
            fn = _tavily if name == "tavily" else _ddgs
            return await asyncio.to_thread(fn, query, n)
        except Exception as e:  # noqa: BLE001
            log.info("search via %s failed: %s", name, e)
            last = e
    raise RuntimeError(f"Web search failed: {last}")


# ---------------------------------------------------------------------------
# Page fetching + readability-lite extraction
# ---------------------------------------------------------------------------

_SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "header", "aside", "form", "button",
         "iframe", "template", "select", "canvas", "figure"}
_BLOCK = {"p", "div", "section", "article", "main", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5",
          "h6", "tr", "table", "pre", "blockquote", "dd", "dt"}
_NOISE = re.compile(r"(cookie|consent|subscribe|newsletter|sidebar|comment|related|share|social|promo|advert|banner|popup|modal|breadcrumb|menu)", re.I)


class _Extractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self._in_title = False
        self._skip_depth = 0
        self._stack: list[tuple[str, bool]] = []
        self.chunks: dict[str, list[str]] = {"all": [], "main": []}
        self._main_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        marker = f"{a.get('class') or ''} {a.get('id') or ''} {a.get('role') or ''}"
        skip = tag in _SKIP or bool(_NOISE.search(marker)) and tag in ("div", "section", "ul", "aside")
        if tag in ("br", "img", "hr", "meta", "link", "input"):
            if tag == "br":
                self._emit("\n")
            return
        self._stack.append((tag, skip))
        if skip:
            self._skip_depth += 1
        if tag in ("article", "main") or a.get("role") == "main":
            self._main_depth += 1
        if tag == "title":
            self._in_title = True
        if tag in _BLOCK:
            self._emit("\n")
        if tag in ("h1", "h2", "h3"):
            self._emit("## ")
        if tag == "li":
            self._emit("- ")

    def handle_endtag(self, tag: str) -> None:
        while self._stack:
            t, skip = self._stack.pop()
            if skip:
                self._skip_depth -= 1
            if t in ("article", "main"):
                self._main_depth = max(0, self._main_depth - 1)
            if t == "title":
                self._in_title = False
            if t == tag:
                break
        if tag in _BLOCK:
            self._emit("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
            return
        if self._skip_depth:
            return
        self._emit(data)

    def _emit(self, s: str) -> None:
        self.chunks["all"].append(s)
        if self._main_depth:
            self.chunks["main"].append(s)


def _clean(text: str) -> str:
    text = unescape(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    lines = [ln.strip() for ln in text.split("\n")]
    out: list[str] = []
    for ln in lines:
        if not ln or ln in ("- ", "-", "##"):
            if out and out[-1] != "":
                out.append("")
            continue
        out.append(ln)
    return "\n".join(out).strip()


def extract_text(html: str) -> tuple[str, str]:
    """Return (title, main text) from an HTML document."""
    p = _Extractor()
    try:
        p.feed(html)
        p.close()
    except Exception:  # noqa: BLE001 - broken HTML: use what we have
        pass
    main = _clean("".join(p.chunks["main"]))
    full = _clean("".join(p.chunks["all"]))
    text = main if len(main) > 200 else full
    # drop short link-farm lines at the edges
    lines = text.split("\n")
    while lines and len(lines[0]) < 25 and not lines[0].startswith("##"):
        lines.pop(0)
    return _clean(p.title), "\n".join(lines).strip()


async def fetch_page(url: str, max_chars: int | None = None) -> tuple[str, str]:
    import httpx

    if not re.match(r"^https?://", url):
        url = "https://" + url
    limit = int(max_chars or get_config().get("web.fetch_max_chars", 6000))
    async with httpx.AsyncClient(follow_redirects=True, timeout=20, headers={"User-Agent": UA}) as client:
        r = await client.get(url)
        r.raise_for_status()
        ctype = r.headers.get("content-type", "")
        if "html" in ctype or not ctype:
            title, text = extract_text(r.text)
        elif ctype.startswith("text/") or "json" in ctype:
            title, text = url, r.text
        else:
            return url, f"[{ctype} document, {len(r.content)} bytes - not readable as text]"
    if len(text) > limit:
        text = text[:limit].rsplit("\n", 1)[0] + f"\n\n[truncated; {len(text)} chars total]"
    return title or url, text


# ---------------------------------------------------------------------------
# Browser agent (browser-use)
# ---------------------------------------------------------------------------

Progress = Callable[[str], Awaitable[None]]
_browser: Any = None
_browser_lock = asyncio.Lock()


def browser_llm() -> Any:
    from browser_use import ChatOpenAI

    from incanta.brain.llm import resolve_settings

    cfg = get_config()
    s = resolve_settings(cfg.get("web.browser.llm_role", "main"))
    model = cfg.get("web.browser.model", "") or s.model
    if not model:
        raise RuntimeError("No LLM model configured for the browser agent (set [web.browser] model or [llm] model).")
    return ChatOpenAI(model=model, base_url=s.base_url, api_key=s.api_key, temperature=s.temperature,
                      add_schema_to_system_prompt=bool(cfg.get("web.browser.schema_in_prompt", True)),
                      dont_force_structured_output=bool(cfg.get("web.browser.schema_in_prompt", True)))


async def _get_browser() -> Any:
    global _browser
    async with _browser_lock:
        if _browser is None:
            from browser_use import Browser

            cfg = get_config()
            profile = cfg.get("web.browser.chrome_profile", "")
            headless = bool(cfg.get("web.browser.headless", False))
            if profile:
                try:
                    _browser = Browser.from_system_chrome(profile_directory=profile, keep_alive=True)
                except Exception as e:  # noqa: BLE001
                    log.warning("system Chrome profile unavailable (%s); using a fresh browser", e)
            if _browser is None:
                _browser = Browser(headless=headless, keep_alive=True)
        return _browser


async def browse(task: str, progress: Progress | None = None, max_steps: int | None = None) -> str:
    from browser_use import Agent

    steps = int(max_steps or get_config().get("web.browser.max_steps", 25))
    browser = await _get_browser()

    async def on_step(state: Any, output: Any, n: int) -> None:
        if progress is None:
            return
        goal = ""
        try:
            goal = output.current_state.next_goal or ""
        except Exception:  # noqa: BLE001
            goal = getattr(output, "next_goal", "") or ""
        if goal and (n == 1 or n % 3 == 0):
            await progress(f"Step {n}: {goal[:120]}")

    agent = Agent(task=task, llm=browser_llm(), browser=browser, register_new_step_callback=on_step,
                  use_vision=bool(get_config().get("web.browser.use_vision", True)))
    history = await agent.run(max_steps=steps)
    final = history.final_result() if history else None
    urls = [u for u in (history.urls() if history else []) if u]
    if final:
        tail = f"\n(last page: {urls[-1]})" if urls else ""
        return str(final).strip() + tail
    errs = [str(e) for e in (history.errors() if history else []) if e]
    if errs:
        return f"The browser task did not finish. Last error: {errs[-1][:300]}"
    return f"The browser task stopped after {steps} steps without a final answer."
