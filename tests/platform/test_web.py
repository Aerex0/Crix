from incanta.integrations import web

HTML = """<html><head><title>Kernel 7.3 released</title><script>var x=1;</script></head>
<body><nav><a href=/>Home</a><a href=/news>News</a></nav>
<div class="cookie-banner">We use cookies to improve things</div>
<article><h1>Kernel 7.3 released</h1><p>Linus Torvalds released Linux 7.3 today with a new scheduler.</p>
<p>The release also improves &amp; speeds up Btrfs and adds support for new GPUs and lots of other hardware.</p>
<ul><li>New scheduler</li><li>Faster Btrfs</li></ul></article>
<footer>Copyright 2026</footer></body></html>"""


def test_extract_text():
    title, text = web.extract_text(HTML)
    assert title == "Kernel 7.3 released"
    assert "new scheduler" in text and "speeds up Btrfs" in text and "- New scheduler" in text
    assert "cookies" not in text and "Copyright" not in text and "var x" not in text and "News" not in text


async def test_search_uses_ddgs(monkeypatch):
    monkeypatch.setattr(web, "_ddgs", lambda q, n: web.SearchResult(q, "answer", [web.Source("T", "https://x", "snip")], "ddgs"))
    res = await web.search("linux")
    assert res.provider.startswith("ddgs")
    out = res.render()
    assert out.startswith("answer") and "1. T - https://x" in out


async def test_web_search_tool(monkeypatch, ctx):
    import incanta.tools.web  # noqa: F401
    from incanta.core.tools import REGISTRY

    async def fake(q, n=None):
        return web.SearchResult(q, "42", [web.Source("Answer", "https://a", "it is 42")], "fake")

    monkeypatch.setattr(web, "search", fake)
    res = await REGISTRY.call("web_search", {"query": "meaning of life"}, ctx)
    assert res.ok and res.output.startswith("42") and res.data["sources"][0]["url"] == "https://a"


def test_browser_llm_uses_our_settings(monkeypatch):
    from incanta.config import get_config

    monkeypatch.setenv("SARVAM_API_KEY", "k")
    cfg = get_config()
    cfg.set("llm.model", "sarvam-105b")
    llm = web.browser_llm()
    assert llm.model == "sarvam-105b" and "api.sarvam.ai" in str(llm.base_url)
