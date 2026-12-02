"""main.py 中纯逻辑的单元测试。

运行测试的环境需要能导入 astrbot（测试通过导入 main.py 间接依赖它）。
"""

import asyncio
from types import SimpleNamespace

import httpx

import main as plugin


def _extract(text: str, config: dict | None = None) -> list[str]:
    return plugin.OGParserPlugin._extract_urls(SimpleNamespace(config=config or {}), text)


class TestStripTrailing:
    def test_chinese_punctuation(self):
        assert plugin._strip_trailing("https://a.com/x，") == "https://a.com/x"
        assert plugin._strip_trailing("https://a.com/x。") == "https://a.com/x"

    def test_halfwidth_trailing_punctuation(self):
        assert plugin._strip_trailing("https://a.com/x,") == "https://a.com/x"
        assert plugin._strip_trailing("https://a.com/x)]") == "https://a.com/x"

    def test_keeps_balanced_closing_paren(self):
        url = "https://en.wikipedia.org/wiki/Foo_(bar)"
        assert plugin._strip_trailing(url) == url

    def test_strips_unbalanced_closing_paren(self):
        assert plugin._strip_trailing("https://a.com/x)") == "https://a.com/x"

    def test_keeps_balanced_square_and_curly_brackets(self):
        for url in ["https://a.com/x[y]", "https://a.com/x{y}"]:
            assert plugin._strip_trailing(url) == url

    def test_strips_unbalanced_square_and_curly_brackets(self):
        assert plugin._strip_trailing("https://a.com/x]") == "https://a.com/x"
        assert plugin._strip_trailing("https://a.com/x}") == "https://a.com/x"


class TestExtractUrls:
    def test_links_in_sentence(self):
        assert _extract("看这个 https://a.com/x，不错") == ["https://a.com/x"]

    def test_normalizes_fragment(self):
        assert _extract("https://a.com/a#one https://a.com/a#two") == ["https://a.com/a"]

    def test_keeps_query_and_port(self):
        assert _extract("http://b.com:8080/p?q=1&r=2") == ["http://b.com:8080/p?q=1&r=2"]

    def test_scheme_filter(self):
        assert _extract("ftp://a.com/x") == []

    def test_dedupe_in_message(self):
        assert _extract("https://a.com/x https://a.com/x") == ["https://a.com/x"]

    def test_ignore_domain_with_subdomain(self):
        cfg = {"ignore_domains": ["example.com"]}
        assert _extract("https://sub.example.com/a", cfg) == []
        assert _extract("https://example.com/a", cfg) == []
        assert _extract("https://badexample.com/a", cfg) == ["https://badexample.com/a"]

    def test_unicode_path(self):
        assert _extract("https://zh.wikipedia.org/wiki/中文") == [
            "https://zh.wikipedia.org/wiki/中文"
        ]

    def test_brackets_in_query_and_path_preserved(self):
        assert _extract("https://example.com/?q=[1]") == ["https://example.com/?q=[1]"]
        assert _extract("https://en.wikipedia.org/wiki/Foo_[bar]") == [
            "https://en.wikipedia.org/wiki/Foo_[bar]"
        ]

    def test_ipv6_literal_without_path(self):
        assert _extract("https://[2606:4700::1111]") == ["https://[2606:4700::1111]"]


class TestParseOgHtml:
    def test_og_meta_and_relative_image(self):
        html = (
            "<html><head><title>Fallback</title>"
            '<meta property="og:title" content="标题">'
            '<meta property="og:image" content="/img/a.png">'
            '<meta name="description" content="  hello \n world ">'
            "</head></html>"
        ).encode()
        og = plugin.parse_og_html(html, "https://example.com/page")
        assert og["title"] == "标题"
        assert og["description"] == "hello world"
        assert og["image"] == "https://example.com/img/a.png"
        assert og["site"] == "example.com"

    def test_title_fallback(self):
        html = b"<html><head><title>Page</title></head></html>"
        assert plugin.parse_og_html(html, "https://example.com")["title"] == "Page"

    def test_header_encoding_is_used(self):
        html = "<html><head><title>中文标题</title></head></html>".encode("gbk")
        og = plugin.parse_og_html(html, "https://example.com", encoding="gbk")
        assert og["title"] == "中文标题"


class TestTruncate:
    def test_over_limit(self):
        assert plugin._truncate("abcdef", 3) == "abc…"

    def test_zero_means_no_limit(self):
        assert plugin._truncate("abcdef", 0) == "abcdef"

    def test_within_limit(self):
        assert plugin._truncate("abc", 10) == "abc"


def _mock_transport(chunks: list[bytes], status: int = 200) -> httpx.MockTransport:
    async def handler(request: httpx.Request) -> httpx.Response:
        async def body():
            for chunk in chunks:
                yield chunk

        return httpx.Response(status, content=body())

    return httpx.MockTransport(handler)


def _run_read(transport: httpx.MockTransport, limit: int, strict: bool = False):
    async def run():
        async with (
            httpx.AsyncClient(transport=transport) as client,
            client.stream("GET", "http://example.com/") as response,
        ):
            return await plugin._read_limited(response, limit, strict=strict)

    return asyncio.run(run())


class _BrokenStream(httpx.AsyncByteStream):
    """先返回一段数据再抛错，模拟中途断流。"""

    async def __aiter__(self):
        yield b"x" * 128
        raise httpx.ReadError("connection dropped")


class TestReadLimited:
    def test_strict_rejects_data_beyond_exact_limit(self):
        # 8 * 128 恰好等于 1024，但后面还有数据：不能把前 1024 字节当作完整内容
        transport = _mock_transport([b"x" * 128] * 8 + [b"tail"])
        assert _run_read(transport, 1024, strict=True) is None

    def test_strict_accepts_exact_limit(self):
        transport = _mock_transport([b"x" * 512, b"y" * 512])
        assert _run_read(transport, 1024, strict=True) == b"x" * 512 + b"y" * 512

    def test_non_strict_truncates(self):
        transport = _mock_transport([b"x" * 1024, b"tail"])
        assert _run_read(transport, 1024) == b"x" * 1024

    def test_small_body(self):
        transport = _mock_transport([b"hello"])
        assert _run_read(transport, 1024) == b"hello"

    def test_strict_rejects_partial_body_on_stream_error(self):
        broken = httpx.MockTransport(lambda request: httpx.Response(200, stream=_BrokenStream()))

        async def run():
            async with (
                httpx.AsyncClient(transport=broken) as client,
                client.stream("GET", "http://example.com/") as response,
            ):
                return await plugin._read_limited(response, 1024, strict=True)

        assert asyncio.run(run()) is None


class TestResolvePublic:
    def _resolve(self, host, port=443):
        return asyncio.run(plugin._resolve_public(host, port))

    def test_rejects_loopback(self):
        assert self._resolve("127.0.0.1") is None

    def test_rejects_private(self):
        assert self._resolve("10.0.0.1") is None

    def test_allows_public(self):
        assert self._resolve("8.8.8.8") == ["8.8.8.8"]

    def test_rejects_nat64_and_multicast(self):
        # NAT64 前缀的 is_global 为 True，但仍可能映射到内网 IPv4
        assert self._resolve("64:ff9b::7f00:1") is None
        assert self._resolve("224.0.0.1") is None


class TestShouldVerifyHost:
    def test_default_on(self):
        dummy = SimpleNamespace(config={})
        assert plugin.OGParserPlugin._should_verify_host(dummy) is True

    def test_disabled_by_config(self):
        dummy = SimpleNamespace(config={"allow_private_addresses": True})
        assert plugin.OGParserPlugin._should_verify_host(dummy) is False


class TestConfigHelpers:
    def test_timeout_falls_back_on_invalid_value(self):
        dummy = SimpleNamespace(config={"request_timeout": "abc"})
        assert plugin.OGParserPlugin._timeout_seconds(dummy) == 10.0

    def test_timeout_clamped_to_minimum(self):
        for value in (0, -5, 0.1):
            dummy = SimpleNamespace(config={"request_timeout": value})
            assert plugin.OGParserPlugin._timeout_seconds(dummy) == 1.0

    def test_timeout_accepts_float(self):
        dummy = SimpleNamespace(config={"request_timeout": 2.5})
        assert plugin.OGParserPlugin._timeout_seconds(dummy) == 2.5

    def test_user_agent_non_ascii_falls_back(self):
        dummy = SimpleNamespace(config={"user_agent": "浏览器"})
        assert plugin.OGParserPlugin._user_agent(dummy) == plugin.DEFAULT_USER_AGENT

    def test_user_agent_control_chars_fall_back(self):
        dummy = SimpleNamespace(config={"user_agent": "bot\r\nX-Injected: 1"})
        assert plugin.OGParserPlugin._user_agent(dummy) == plugin.DEFAULT_USER_AGENT

    def test_user_agent_custom_ascii_kept(self):
        dummy = SimpleNamespace(config={"user_agent": "MyBot/2.0"})
        assert plugin.OGParserPlugin._user_agent(dummy) == "MyBot/2.0"


class TestPruneRecent:
    def test_expires_old_entries(self):
        dummy = SimpleNamespace(_recent_urls={("s", "u1"): 0.0, ("s", "u2"): 80.0})
        plugin.OGParserPlugin._prune_recent(dummy, 100.0, 30)
        assert dummy._recent_urls == {("s", "u2"): 80.0}


class TestPinnedUrl:
    def test_replaces_host_and_keeps_port_path_query(self):
        assert (
            plugin._pinned_url("https://example.com:8443/a?q=1#f", "1.2.3.4")
            == "https://1.2.3.4:8443/a?q=1#f"
        )

    def test_ipv6_address_is_bracketed(self):
        assert (
            plugin._pinned_url("https://example.com/a", "2606:4700::1111")
            == "https://[2606:4700::1111]/a"
        )

    def test_join_host(self):
        assert plugin._join_host("example.com") == "example.com"
        assert plugin._join_host("2606:4700::1111") == "[2606:4700::1111]"

    def test_is_ip_literal(self):
        assert plugin._is_ip_literal("8.8.8.8")
        assert plugin._is_ip_literal("::1")
        assert not plugin._is_ip_literal("example.com")

    def test_ascii_host_encodes_idn(self):
        assert plugin._ascii_host("https://例子.中国/a", "例子.中国") == "xn--fsqu00a.xn--fiqs8s"
        assert plugin._ascii_host("https://example.com/a", "example.com") == "example.com"
        # IP 字面量保持原样，包括 IPv6
        assert plugin._ascii_host("http://127.0.0.1/a", "127.0.0.1") == "127.0.0.1"
        assert plugin._ascii_host("https://[2606:4700::1111]/", "2606:4700::1111") == (
            "2606:4700::1111"
        )


class TestParseUrl:
    def test_valid(self):
        assert plugin.OGParserPlugin._parse_url("https://example.com/a") == (
            "https",
            "example.com",
            443,
        )
        assert plugin.OGParserPlugin._parse_url("http://example.com:8080/a") == (
            "http",
            "example.com",
            8080,
        )

    def test_rejects_non_http_and_malformed(self):
        assert plugin.OGParserPlugin._parse_url("ftp://example.com/a") is None
        assert plugin.OGParserPlugin._parse_url("https:///a") is None
        assert plugin.OGParserPlugin._parse_url("https://example.com:abc/a") is None


def _event_mock(
    platform_name: str = "aiocqhttp",
    session: str = "aiocqhttp:Group:1",
    message_id: str = "",
):
    return SimpleNamespace(
        unified_msg_origin=session,
        get_self_id=lambda: "self",
        get_sender_id=lambda: "sender",
        message_str="",
        message_obj=SimpleNamespace(message_id=message_id),
        platform_meta=SimpleNamespace(name=platform_name),
        chain_result=lambda chain: chain,
    )


class TestOnMessageFlow:
    """通过替换网络请求，验证消息处理主流程（去重、上限、平台裁剪）。"""

    def _plugin(self, config: dict | None = None) -> plugin.OGParserPlugin:
        return plugin.OGParserPlugin(SimpleNamespace(), config or {})

    def _drain(self, gen):
        async def run():
            return [item async for item in gen]

        return asyncio.run(run())

    def test_self_message_is_ignored(self):
        p = self._plugin()
        event = _event_mock()
        event.get_sender_id = event.get_self_id
        assert self._drain(p.on_message(event)) == []

    def test_same_link_deduped_within_same_session(self, monkeypatch):
        p = self._plugin({"dedupe_seconds": 30})
        calls = []

        async def fake_fetch(urls):
            calls.append(list(urls))
            return [], set()

        monkeypatch.setattr(p, "_fetch_cards", fake_fetch)
        event = _event_mock()
        event.message_str = "https://a.com/x"
        self._drain(p.on_message(event))
        self._drain(p.on_message(event))
        assert calls == [["https://a.com/x"]]

    def test_dedupe_is_per_session(self, monkeypatch):
        p = self._plugin({"dedupe_seconds": 30})
        calls = []

        async def fake_fetch(urls):
            calls.append(list(urls))
            return [], set()

        monkeypatch.setattr(p, "_fetch_cards", fake_fetch)
        first = _event_mock(session="aiocqhttp:Group:1")
        first.message_str = "https://a.com/x"
        second = _event_mock(session="aiocqhttp:Group:2")
        second.message_str = "https://a.com/x"
        self._drain(p.on_message(first))
        self._drain(p.on_message(second))
        assert calls == [["https://a.com/x"], ["https://a.com/x"]]

    def test_url_limit_not_marked_as_seen(self, monkeypatch):
        p = self._plugin({"dedupe_seconds": 30, "max_urls_per_message": 1})
        calls = []

        async def fake_fetch(urls):
            calls.append(list(urls))
            return [], set()

        monkeypatch.setattr(p, "_fetch_cards", fake_fetch)
        event = _event_mock()
        event.message_str = "https://a.com/1 https://a.com/2"
        self._drain(p.on_message(event))
        event.message_str = "https://a.com/2"
        self._drain(p.on_message(event))
        # 第一次只抓取第 1 个链接，第 2 个链接不应被标记为已解析
        assert calls == [["https://a.com/1"], ["https://a.com/2"]]

    def test_reply_quotes_trigger_message(self, monkeypatch):
        p = self._plugin()

        async def fake_fetch(urls):
            return [
                {
                    "title": "标题",
                    "description": "简介",
                    "image": None,
                    "site": "站点",
                    "url": urls[0],
                }
            ], set()

        monkeypatch.setattr(p, "_fetch_cards", fake_fetch)
        event = _event_mock(message_id="42")
        event.message_str = "https://a.com/x"
        result = self._drain(p.on_message(event))
        assert len(result) == 1
        chain = result[0]
        assert isinstance(chain[0], plugin.Comp.Reply)
        assert chain[0].id == "42"
        # 文字只包含标题与简介，站点名不再单独占一行
        assert chain[1].text == "📄 标题\n简介"

    def test_no_reply_without_message_id(self, monkeypatch):
        p = self._plugin()

        async def fake_fetch(urls):
            return [
                {"title": "标题", "description": "", "image": None, "site": "", "url": urls[0]}
            ], set()

        monkeypatch.setattr(p, "_fetch_cards", fake_fetch)
        event = _event_mock()  # message_id 为空
        event.message_str = "https://a.com/x"
        result = self._drain(p.on_message(event))
        assert len(result) == 1
        assert isinstance(result[0][0], plugin.Comp.Plain)

    def test_qq_official_card_trimmed(self, monkeypatch):
        p = self._plugin()

        async def fake_fetch(urls):
            return [
                {"title": f"T{i}", "description": "d", "image": object(), "site": "s", "url": u}
                for i, u in enumerate(urls)
            ], set()

        monkeypatch.setattr(p, "_fetch_cards", fake_fetch)
        event = _event_mock(platform_name="qq_official")
        event.message_str = "https://a.com/1 https://a.com/2 https://a.com/3 https://a.com/4"
        result = self._drain(p.on_message(event))
        assert len(result) == 1
        # 只保留第一条卡片（1 段文字 + 至多 1 张图）
        assert result[0][0].text.startswith("📄 T0")
        image_count = sum(1 for c in result[0] if not hasattr(c, "text"))
        assert image_count <= plugin.QQ_OFFICIAL_IMAGE_LIMIT

    def test_qq_official_text_truncated(self, monkeypatch):
        p = self._plugin()

        async def fake_fetch(urls):
            return [
                {"title": "T" * 5000, "description": "", "image": None, "site": "", "url": urls[0]}
            ], set()

        monkeypatch.setattr(p, "_fetch_cards", fake_fetch)
        event = _event_mock(platform_name="qq_official")
        event.message_str = "https://a.com/1"
        result = self._drain(p.on_message(event))
        assert len(result[0][0].text) <= plugin.QQ_OFFICIAL_TEXT_LIMIT

    def test_non_qq_keeps_all_cards(self, monkeypatch):
        p = self._plugin({"max_urls_per_message": 0})

        async def fake_fetch(urls):
            return [
                {"title": f"T{i}", "description": "d", "image": None, "site": "s", "url": u}
                for i, u in enumerate(urls)
            ], set()

        monkeypatch.setattr(p, "_fetch_cards", fake_fetch)
        event = _event_mock(platform_name="aiocqhttp")
        event.message_str = "https://a.com/1 https://a.com/2"
        result = self._drain(p.on_message(event))
        assert len(result) == 1
        assert len(result[0]) == 2

    def test_non_qq_card_images_not_limited(self, monkeypatch):
        p = self._plugin()

        async def fake_fetch(urls):
            return [
                {"title": f"T{i}", "description": "", "image": object(), "site": "", "url": u}
                for i, u in enumerate(urls)
            ], set()

        monkeypatch.setattr(p, "_fetch_cards", fake_fetch)
        event = _event_mock(platform_name="aiocqhttp")
        event.message_str = "https://a.com/1 https://a.com/2"
        result = self._drain(p.on_message(event))
        image_count = sum(1 for c in result[0] if not hasattr(c, "text"))
        assert image_count == 2

    def test_failed_fetch_releases_dedupe_mark(self, monkeypatch):
        p = self._plugin({"dedupe_seconds": 30})
        calls = []

        async def fake_fetch(urls):
            calls.append(list(urls))
            # 第一次失败，第二次成功
            return (
                ([], set(urls))
                if len(calls) == 1
                else (
                    [{"title": "T", "description": "", "image": None, "site": "", "url": urls[0]}],
                    set(),
                )
            )

        monkeypatch.setattr(p, "_fetch_cards", fake_fetch)
        event = _event_mock()
        event.message_str = "https://a.com/x"
        self._drain(p.on_message(event))
        self._drain(p.on_message(event))
        assert calls == [["https://a.com/x"], ["https://a.com/x"]]

    def test_empty_self_and_sender_ids_not_treated_as_self(self, monkeypatch):
        """部分适配器拿不到 ID 时返回空串，不能因此吞掉所有消息。"""
        p = self._plugin()
        calls = []

        async def fake_fetch(urls):
            calls.append(list(urls))
            return [], set()

        monkeypatch.setattr(p, "_fetch_cards", fake_fetch)
        event = _event_mock()
        event.get_self_id = lambda: ""
        event.get_sender_id = lambda: ""
        event.message_str = "https://a.com/x"
        self._drain(p.on_message(event))
        assert calls == [["https://a.com/x"]]


class TestImageReferer:
    """页面 URL 含非 ASCII 字符时，Referer 头必须先转成 ASCII，否则整张卡片丢失。"""

    def _plugin(self, config: dict | None = None) -> plugin.OGParserPlugin:
        return plugin.OGParserPlugin(SimpleNamespace(), config or {})

    def _run(self, page_url: str):
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["referer"] = request.headers.get("referer")
            captured["url"] = str(request.url)
            return httpx.Response(200, headers={"content-type": "image/png"}, content=b"png")

        async def fake_resolve(host, port):
            return ["93.184.216.34"]

        async def run(p):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await p._fetch_image(client, "https://cdn.example.com/a.png", page_url)

        p = self._plugin({"send_image": True})
        original = plugin._resolve_public
        plugin._resolve_public = fake_resolve
        try:
            return asyncio.run(run(p)), captured
        finally:
            plugin._resolve_public = original

    def test_cjk_path_referer_is_percent_encoded(self):
        image, captured = self._run("https://zh.wikipedia.org/wiki/中文")
        assert image is not None
        assert captured["referer"] == "https://zh.wikipedia.org/wiki/%E4%B8%AD%E6%96%87"

    def test_idn_host_referer_is_idna_encoded(self):
        image, captured = self._run("https://例子.中国/路径")
        assert image is not None
        assert captured["referer"] == "https://xn--fsqu00a.xn--fiqs8s/%E8%B7%AF%E5%BE%84"

    def test_ascii_page_url_unchanged(self):
        image, captured = self._run("https://example.com/page")
        assert image is not None
        assert captured["referer"] == "https://example.com/page"


class TestRequestPinning:
    """验证请求会发往已校验的 IP，且 Host / SNI 仍保留原域名。"""

    def _plugin(self, config: dict | None = None) -> plugin.OGParserPlugin:
        return plugin.OGParserPlugin(SimpleNamespace(), config or {})

    def test_host_pinning_and_sni(self, monkeypatch):
        captured = {}

        async def fake_resolve(host, port):
            captured["resolved"] = (host, port)
            return ["93.184.216.34"]

        monkeypatch.setattr(plugin, "_resolve_public", fake_resolve)

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["host_header"] = request.headers.get("host")
            captured["sni"] = request.extensions.get("sni_hostname")
            return httpx.Response(200, headers={"content-type": "text/html"})

        async def run():
            p = self._plugin()
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                result = await p._request(client, "https://example.com/page", headers=None)
                assert result is not None
                resp, logical_url = result
                await resp.aclose()
                return logical_url

        logical_url = asyncio.run(run())
        assert captured["resolved"] == ("example.com", 443)
        assert captured["url"] == "https://93.184.216.34/page"
        assert captured["host_header"] == "example.com"
        assert captured["sni"] == "example.com"
        assert logical_url == "https://example.com/page"

    def test_non_default_port_kept_in_host_header(self, monkeypatch):
        async def fake_resolve(host, port):
            return ["93.184.216.34"]

        monkeypatch.setattr(plugin, "_resolve_public", fake_resolve)
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["host_header"] = request.headers.get("host")
            return httpx.Response(200, content=b"")

        async def run():
            p = self._plugin()
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                result = await p._request(client, "http://example.com:8080/a")
                await result[0].aclose()

        asyncio.run(run())
        assert captured["host_header"] == "example.com:8080"

    def test_private_resolution_rejected(self, monkeypatch):
        async def fake_resolve(host, port):
            # _resolve_public 对私网地址返回 None 即表示拒绝
            return None

        monkeypatch.setattr(plugin, "_resolve_public", fake_resolve)
        sent = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(str(request.url))
            return httpx.Response(200)

        async def run():
            p = self._plugin()
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await p._request(client, "http://internal.example.com/")

        assert asyncio.run(run()) is None
        assert sent == []

    def test_resolve_failure_rejected(self, monkeypatch):
        async def fake_resolve(host, port):
            return None

        monkeypatch.setattr(plugin, "_resolve_public", fake_resolve)
        sent = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(str(request.url))
            return httpx.Response(200)

        async def run():
            p = self._plugin()
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await p._request(client, "http://nonexistent.example/")

        assert asyncio.run(run()) is None
        assert sent == []

    def test_allow_private_addresses_skips_pinning(self):
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["host_header"] = request.headers.get("host")
            return httpx.Response(200, content=b"")

        async def run():
            p = self._plugin({"allow_private_addresses": True})
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                result = await p._request(client, "http://127.0.0.1:8080/x")
                await result[0].aclose()

        asyncio.run(run())
        assert captured["url"] == "http://127.0.0.1:8080/x"
        assert captured["host_header"] == "127.0.0.1:8080"

    def test_ip_literal_private_rejected(self, monkeypatch):
        """直接写 IP 的链接不能绕过 SSRF 校验。"""
        sent = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(str(request.url))
            return httpx.Response(200)

        async def run():
            p = self._plugin()
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await p._request(client, "http://127.0.0.1/")

        assert asyncio.run(run()) is None
        assert sent == []

    def test_redirect_reevaluates_target(self, monkeypatch):
        resolved = []

        async def fake_resolve(host, port):
            resolved.append(host)
            return ["93.184.216.34"]

        monkeypatch.setattr(plugin, "_resolve_public", fake_resolve)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "93.184.216.34" and request.url.path == "/page":
                return httpx.Response(302, headers={"location": "https://other.com/next"})
            return httpx.Response(200, content=b"")

        async def run():
            p = self._plugin()
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                result = await p._request(client, "https://example.com/page")
                await result[0].aclose()
                return result[1]

        assert asyncio.run(run()) == "https://other.com/next"
        assert resolved == ["example.com", "other.com"]

    def test_non_redirect_3xx_not_followed(self, monkeypatch):
        """304 不是重定向，不应被当作跳转处理。"""

        async def fake_resolve(host, port):
            return ["93.184.216.34"]

        monkeypatch.setattr(plugin, "_resolve_public", fake_resolve)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(304, headers={"location": "https://other.com/next"})

        async def run():
            p = self._plugin()
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                result = await p._request(client, "https://example.com/page")
                if result is not None:
                    await result[0].aclose()
                return result

        assert asyncio.run(run()) is None

    def test_invalid_url_returns_none(self, monkeypatch):
        """控制字符等畸形地址不能让异常逃逸出 _request。"""

        async def fake_resolve(host, port):
            return ["93.184.216.34"]

        monkeypatch.setattr(plugin, "_resolve_public", fake_resolve)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"")

        async def run():
            p = self._plugin()
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await p._request(client, "https://example.com/\x00")

        assert asyncio.run(run()) is None

    def test_idn_host_uses_ascii_host_header_and_sni(self, monkeypatch):
        async def fake_resolve(host, port):
            return ["93.184.216.34"]

        monkeypatch.setattr(plugin, "_resolve_public", fake_resolve)
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["host_header"] = request.headers.get("host")
            captured["sni"] = request.extensions.get("sni_hostname")
            return httpx.Response(200, content=b"")

        async def run():
            p = self._plugin()
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                result = await p._request(client, "https://例子.中国/路径")
                await result[0].aclose()
                return result[1]

        assert asyncio.run(run()) == "https://例子.中国/路径"
        assert captured["host_header"] == "xn--fsqu00a.xn--fiqs8s"
        assert captured["sni"] == "xn--fsqu00a.xn--fiqs8s"
        assert captured["url"].startswith("https://93.184.216.34/")
