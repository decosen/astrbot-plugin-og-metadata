"""AstrBot 插件：匹配消息中的所有链接，抓取 Open Graph 信息并回复预览卡片。"""

import asyncio
import ipaddress
import re
import socket
from urllib.parse import urljoin, urlparse, urlunparse

import astrbot.api.message_components as Comp
import httpx
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from bs4 import BeautifulSoup

# 中文语境下链接后面常直接跟标点（“看这个 https://a.com/x，不错”），
# 遇到这些字符即认为链接结束；零宽字符常被适配器用来保留空白，一并排除
URL_STOP_CHARS = "，。！？；：、（）【】〔〕《》〈〉「」『』“”‘’…—～"
ZERO_WIDTH_CHARS = "".join(chr(code) for code in (0x200B, 0x200C, 0x200D, 0xFEFF))
URL_PATTERN = re.compile(
    r"https?://[^\s<>\"'`" + ZERO_WIDTH_CHARS + URL_STOP_CHARS + r"]+",
    re.IGNORECASE,
)
# 链接末尾的标点（多为半角）同样不属于链接本身
TRAILING_PUNCT = URL_STOP_CHARS + ".,!?;:)]}"
# 右括号与左括号的配对关系：末尾的右括号只有“成对”时才属于链接本身
TRAILING_CLOSERS = {")": "(", "]": "[", "}": "{"}

DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; AstrBotOGParser/1.1)"
MAX_REDIRECTS = 5
REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}
FETCH_CONCURRENCY = 5
RECENT_URLS_LIMIT = 500

# 预留：QQ 官方机器人（群聊/C2C）单条消息只能带 1 张图，文字也有长度上限。
# 目前优先适配 OneBot（aiocqhttp），接入 QQ 官方平台时再用这些常量做按平台裁剪。
QQ_OFFICIAL_PLATFORMS = {"qq_official", "qq_official_webhook"}
QQ_OFFICIAL_TEXT_LIMIT = 900
QQ_OFFICIAL_IMAGE_LIMIT = 1

# 预览图只接受常见位图格式；SVG 等格式部分平台不支持，发送会导致整条消息失败
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/jpg", "image/png", "image/gif", "image/webp"}


def _strip_trailing(url: str) -> str:
    """去掉链接末尾的中文标点 / 括号等，同时保留成对的括号。"""
    while url:
        last = url[-1]
        if last not in TRAILING_PUNCT:
            break
        # 例如 https://en.wikipedia.org/wiki/Foo_(bar) 末尾的 ) 属于链接本身
        opener = TRAILING_CLOSERS.get(last)
        if opener and url.count(opener) >= url.count(last):
            break
        url = url[:-1]
    return url


def _clean_text(text: str | None) -> str:
    """折叠换行与多余空白，便于在卡片中展示。"""
    return re.sub(r"\s+", " ", text or "").strip()


def _truncate(text: str, limit: int) -> str:
    """按字符数截断文本；limit 为 0 表示不截断。"""
    if limit > 0 and len(text) > limit:
        return text[:limit] + "…"
    return text


def parse_og_html(html: bytes, base_url: str, encoding: str | None = None) -> dict:
    """从页面 HTML 中解析 Open Graph / Twitter Card 信息。

    HTML 以 bytes 传入，交给 BeautifulSoup 根据页面声明的编码解码；
    HTTP 头声明了 charset 时通过 encoding 作为首选编码，避免仅靠页内
    meta 判断导致中文页面乱码。
    """
    soup = BeautifulSoup(html, "html.parser", from_encoding=encoding)

    def meta(*keys: str) -> str:
        for key in keys:
            tag = soup.find("meta", attrs={"property": key})
            if tag is None:
                tag = soup.find("meta", attrs={"name": key})
            if tag is None:
                continue
            content = _clean_text(tag.get("content"))
            if content:
                return content
        return ""

    title = meta("og:title", "twitter:title")
    if not title and soup.title:
        title = _clean_text(soup.title.get_text())

    image = meta(
        "og:image",
        "og:image:url",
        "og:image:secure_url",
        "twitter:image",
        "twitter:image:src",
    )
    if not image:
        link = soup.find("link", attrs={"rel": "image_src"})
        if link is not None:
            image = _clean_text(link.get("href"))
    if image:
        # og:image 常为相对路径或协议相对路径
        image = urljoin(base_url, image)

    site = meta("og:site_name") or (urlparse(base_url).hostname or "")
    return {
        "title": title,
        "description": meta("og:description", "twitter:description", "description"),
        "image": image,
        "site": site,
    }


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _join_host(host: str) -> str:
    """IPv6 地址拼进 URL / Host 头时需要加方括号。"""
    return f"[{host}]" if ":" in host else host


def _ascii_host(url: str, host: str) -> str:
    """把可能含非 ASCII 字符的域名转成 IDNA（punycode）形式。

    Host 头和 TLS SNI 只能是 ASCII；httpx.URL 的 raw_host 已是 IDNA 编码。
    转换失败时退回原值，后续请求会自然失败并被丢弃。
    """
    if _is_ip_literal(host):
        return host
    try:
        return httpx.URL(url).raw_host.decode("ascii")
    except (httpx.InvalidURL, UnicodeError):
        return host


async def _resolve_public(host: str, port: int) -> list[str] | None:
    """解析域名，返回全部公网地址；任一结果不在公网范围则整体拒绝。

    连接地址取自这里的结果，请求时不再做第二次解析，
    避免 DNS rebinding 在校验与实际连接之间换掉地址（TOCTOU）。
    除 is_global 外还排除保留地址与组播地址（NAT64 前缀的 is_global 为 True）。
    """
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos:
        return None
    addresses: list[str] = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_reserved or ip.is_multicast:
            return None
        addresses.append(str(ip))
    return addresses


def _pinned_url(url: str, address: str) -> str:
    """把 URL 的主机替换为已校验的 IP，路径、查询、端口保持不变。"""
    pinned = httpx.URL(url).copy_with(host=address)
    return str(pinned)


async def _read_limited(resp: httpx.Response, limit: int, strict: bool = False) -> bytes | None:
    """最多读取 limit 字节；strict 模式下超出上限直接放弃。

    无论读取是否完整都会关闭响应，调用方不必再单独清理。
    """
    buffer = bytearray()
    try:
        async for chunk in resp.aiter_bytes():
            buffer.extend(chunk)
            # 用 > 而不是 >=：累计恰好等于上限时继续读，
            # 只有再超出才算超限，避免分块边界刚好落在上限时
            # 把截断的数据当成完整内容返回
            if len(buffer) > limit:
                if strict:
                    return None
                break
    except httpx.HTTPError as e:
        logger.debug(f"[og-metadata] 读取响应失败: {e}")
        # 严格模式要求完整读取，中途出错时不能把截断的数据当成完整内容
        if strict:
            return None
    finally:
        await resp.aclose()
    return bytes(buffer[:limit])


class OGParserPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._fetch_semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)
        # 最近解析过的链接（用于去重）：(会话, url) -> 上次解析的单调时钟时间
        # 按会话隔离，避免一个群里看过的链接把其它群的预览吞掉
        self._recent_urls: dict[tuple[str, str], float] = {}

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        """监听消息，解析其中的全部链接并回复 OG 预览卡片。"""
        self_id = event.get_self_id()
        if self_id and self_id == event.get_sender_id():
            # 机器人自己的回复里可能带有链接，避免无限触发
            return

        text = event.message_str or ""
        if self.config.get("ignore_command_messages", True) and text.lstrip().startswith(
            ("/", "!", "！")
        ):
            return

        urls = self._extract_urls(text)
        if not urls:
            return

        # 同一会话内的相同链接在短时间内只抓取一次，避免反复刷屏；
        # 不同会话互不影响，一个群里看过的链接不会吞掉其它群的预览
        dedupe_seconds = self._config_int("dedupe_seconds", 30)
        now = asyncio.get_running_loop().time()
        session = event.unified_msg_origin
        if dedupe_seconds > 0:
            urls = [
                url
                for url in urls
                if now - self._recent_urls.get((session, url), float("-inf")) > dedupe_seconds
            ]
        if not urls:
            return

        # 先应用数量上限，只记录并抓取真正要处理的链接，
        # 避免被上限裁掉的链接也被标记为“已解析”
        limit = self._config_int("max_urls_per_message", 3)
        if limit > 0:
            urls = urls[:limit]

        if dedupe_seconds > 0:
            for url in urls:
                self._recent_urls[(session, url)] = now
            self._prune_recent(now, dedupe_seconds)

        cards, failed = await self._fetch_cards(urls)
        if failed and dedupe_seconds > 0:
            # 抓取失败的链接不占用去重窗口，用户重发时可以直接重试
            for url in failed:
                self._recent_urls.pop((session, url), None)
        if not cards:
            return
        chain = self._build_chain(cards, event)
        if chain:
            yield event.chain_result(chain)

    def _platform_name(self, event: AstrMessageEvent) -> str:
        """取平台适配器名；拿不到时返回空串（按通用规则处理）。"""
        meta = getattr(event, "platform_meta", None)
        return str(getattr(meta, "name", "") or "").lower()

    def _prune_recent(self, now: float, dedupe_seconds: int) -> None:
        """清理过期记录，并限制缓存大小，避免长期运行后无限增长。"""
        expired = [
            key for key, seen_at in self._recent_urls.items() if now - seen_at > dedupe_seconds
        ]
        for key in expired:
            self._recent_urls.pop(key, None)
        if len(self._recent_urls) > RECENT_URLS_LIMIT:
            for key, _ in sorted(self._recent_urls.items(), key=lambda kv: kv[1])[
                : len(self._recent_urls) - RECENT_URLS_LIMIT
            ]:
                self._recent_urls.pop(key, None)

    def _extract_urls(self, text: str) -> list[str]:
        """提取文本中的全部 http(s) 链接，并按出现顺序去重。"""
        ignored = [
            str(domain).strip().lower()
            for domain in (self.config.get("ignore_domains") or [])
            if str(domain).strip()
        ]
        urls: list[str] = []
        seen: set[str] = set()
        for raw in URL_PATTERN.findall(text):
            url = _strip_trailing(raw)
            try:
                parsed = urlparse(url)
            except ValueError:
                continue
            if parsed.scheme not in ("http", "https"):
                continue
            host = (parsed.hostname or "").lower()
            if not host:
                continue
            if any(host == domain or host.endswith("." + domain) for domain in ignored):
                continue
            # 锚点不参与抓取，去掉后可避免同一页面重复抓取
            key = urlunparse(parsed._replace(fragment=""))
            if key in seen:
                continue
            seen.add(key)
            urls.append(key)
        return urls

    async def _fetch_cards(self, urls: list[str]) -> tuple[list[dict], set[str]]:
        """并发抓取所有链接的预览信息，单个链接失败不影响其它链接。

        返回 (卡片列表, 抓取失败的链接集合)。失败集合用于撤销去重标记，
        这样临时网络错误后用户可以直接重发重试。
        """
        headers = {
            "User-Agent": self._user_agent(),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        timeout = self._timeout_seconds()
        # 经校验的地址直接用来连接；由于连接池以该 IP 为 origin，
        # 不同域名共用同一 IP 时可能错误复用 TLS 连接，因此关闭 keep-alive
        async with httpx.AsyncClient(
            timeout=timeout,
            headers=headers,
            follow_redirects=False,
            limits=httpx.Limits(
                max_connections=FETCH_CONCURRENCY,
                max_keepalive_connections=0,
            ),
        ) as client:
            results = await asyncio.gather(
                *(self._fetch_card(client, url) for url in urls),
                return_exceptions=True,
            )
        cards = []
        failed: set[str] = set()
        for url, result in zip(urls, results):
            if isinstance(result, BaseException):
                logger.warning(f"[og-metadata] 解析链接失败 {url}: {result}")
                failed.add(url)
                continue
            if result:
                cards.append(result)
        return cards, failed

    async def _fetch_card(self, client: httpx.AsyncClient, url: str) -> dict | None:
        async with self._fetch_semaphore:
            og = await self._fetch_og(client, url)
            if not og or not (og["title"] or og["description"] or og["image"]):
                # 页面上没有任何可用的预览信息
                return None
            if og["image"] and self.config.get("send_image", True):
                try:
                    og["image"] = await self._fetch_image(client, og["image"], og["url"])
                except Exception as e:  # noqa: BLE001 - 预览图失败不应影响文字卡片
                    # 图片下载失败不应拖垮整张卡片，文字部分照常发送
                    logger.debug(f"[og-metadata] 下载预览图失败 {og['image']}: {e}")
                    og["image"] = None
            else:
                og["image"] = None
            return og

    async def _fetch_og(self, client: httpx.AsyncClient, url: str) -> dict | None:
        fetched = await self._request(client, url)
        if fetched is None:
            return None
        resp, final_url = fetched
        charset = resp.charset_encoding
        content_type = (resp.headers.get("content-type") or "").lower()
        if content_type and "html" not in content_type and "xml" not in content_type:
            # 图片、PDF 等非网页不再尝试解析
            await resp.aclose()
            return None
        size_limit = self._config_int("max_content_size_kb", 512, minimum=1) * 1024
        html = await _read_limited(resp, size_limit)
        if not html:
            return None
        og = parse_og_html(html, final_url, charset)
        og["url"] = final_url
        return og

    async def _fetch_image(
        self, client: httpx.AsyncClient, image_url: str, page_url: str
    ) -> Comp.Image | None:
        """自行下载预览图后以字节发送，避免平台侧下载失败或防盗链导致整条消息发送失败。"""
        # 部分站点会校验 Referer，带上页面地址以提高成功率。
        # URL 可能含非 ASCII 字符（中文路径、IDN 域名），而 HTTP header 只能
        # 按 ASCII 编码，先转成百分号编码 / punycode 形式，避免 httpx 抛编码异常
        try:
            referer = str(httpx.URL(page_url))
        except (httpx.InvalidURL, UnicodeError):
            referer = None
        fetched = await self._request(
            client, image_url, headers={"Referer": referer} if referer else None
        )
        if fetched is None:
            return None
        resp, _ = fetched
        content_type = (resp.headers.get("content-type") or "").lower()
        mime = content_type.split(";", 1)[0].strip()
        if mime not in ALLOWED_IMAGE_TYPES:
            await resp.aclose()
            return None
        size_limit = self._config_int("max_image_size_kb", 1024, minimum=1) * 1024
        data = await _read_limited(resp, size_limit, strict=True)
        if not data:
            return None
        return Comp.Image.fromBytes(data)

    async def _resolve(self, host: str, port: int) -> list[str] | None:
        """带超时的 DNS 解析，避免解析卡住抓取并发槽。"""
        try:
            timeout = self._timeout_seconds()
            return await asyncio.wait_for(_resolve_public(host, port), timeout)
        except (TimeoutError, OSError, UnicodeError):
            return None

    def _should_verify_host(self) -> bool:
        """是否对每个请求目标做解析与校验（关闭 SSRF 防护时跳过）。"""
        return not self.config.get("allow_private_addresses", False)

    @staticmethod
    def _parse_url(url: str) -> tuple[str, str, int] | None:
        """校验 scheme，返回 (scheme, 主机, 端口)；地址畸形或非 http(s) 返回 None。"""
        try:
            parsed = urlparse(url)
        except ValueError:
            # 畸形地址（如非法的 IPv6 括号）
            return None
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        try:
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError:
            return None
        return parsed.scheme, parsed.hostname, port

    async def _request(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict | None = None,
    ) -> tuple[httpx.Response, str] | None:
        """发起 GET 请求并手动跟随重定向，每跳都校验目标地址。

        校验通过的域名会先解析成公网 IP，再把请求直接发往该 IP；
        Host 头保持原域名，HTTPS 通过 sni_hostname 扩展仍按原域名做 TLS 校验，
        整个过程不再解析域名，从而堵住 DNS rebinding 的时间窗口。
        直接写 IP 的链接同样要校验，否则 http://127.0.0.1/ 一类地址会被放行。

        返回 (响应, 最终逻辑地址)；最终逻辑地址保留原域名，
        因为被固定 IP 的响应 URL 中主机已被替换。
        """
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            parsed = self._parse_url(current)
            if parsed is None:
                return None
            scheme, host, port = parsed
            # Host 头、TLS SNI 与 DNS 查询都使用 ASCII（punycode）形式，
            # 系统解析器对 Unicode 域名的支持并不可靠
            ascii_host = _ascii_host(current, host)
            logical_url = current

            if self._should_verify_host():
                if _is_ip_literal(host):
                    # 地址本身就是 IP：只需校验是否为公网地址，无需改写
                    addresses = await self._resolve(ascii_host, port)
                    if not addresses:
                        logger.debug(f"[og-metadata] 拒绝访问内网或非法地址: {current}")
                        return None
                    target = current
                    extensions = None
                    host_header = None
                else:
                    addresses = await self._resolve(ascii_host, port)
                    if not addresses:
                        logger.debug(f"[og-metadata] 拒绝访问内网或非法地址: {current}")
                        return None
                    # 优先 IPv4，避免只支持 IPv4 的出口连不上
                    address = next((a for a in addresses if ":" not in a), addresses[0])
                    try:
                        target = _pinned_url(current, address)
                    except (httpx.InvalidURL, UnicodeError) as e:
                        logger.debug(f"[og-metadata] 地址无效 {current}: {e}")
                        return None
                    extensions = {"sni_hostname": ascii_host}
                    # 连接地址已换成 IP，Host 头必须显式还原为原域名；
                    # 非 scheme 默认端口还要把端口写回
                    default_port = 443 if scheme == "https" else 80
                    if port == default_port:
                        host_header = _join_host(ascii_host)
                    else:
                        host_header = f"{_join_host(ascii_host)}:{port}"
            else:
                target = current
                extensions = None
                host_header = None

            try:
                request = client.build_request(
                    "GET", target, headers=headers, extensions=extensions
                )
                if host_header is not None:
                    request.headers["host"] = host_header
                resp = await client.send(request, stream=True)
            except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as e:
                logger.debug(f"[og-metadata] 请求失败 {current}: {e}")
                return None
            if resp.status_code in REDIRECT_STATUS_CODES:
                location = resp.headers.get("location")
                await resp.aclose()
                if not location:
                    return None
                try:
                    next_url = urljoin(logical_url, location)
                except ValueError:
                    # 畸形的 Location 头
                    return None
                if next_url == current:
                    return None
                current = next_url
                continue
            if resp.status_code >= 300:
                # 非重定向的 3xx（如 304）同样没有可解析的内容
                await resp.aclose()
                logger.debug(f"[og-metadata] 返回 {resp.status_code}: {current}")
                return None
            return resp, logical_url
        return None

    def _build_chain(self, cards: list[dict], event: AstrMessageEvent | None = None) -> list:
        max_desc = self._config_int("max_description_length", 200)
        max_title = self._config_int("max_title_length", 100)
        # QQ 官方机器人单条消息只允许 1 张图，文字也有限长，先按平台裁剪
        qq_official = event is not None and self._platform_name(event) in QQ_OFFICIAL_PLATFORMS
        if qq_official:
            cards = cards[:1]
        text_limit = QQ_OFFICIAL_TEXT_LIMIT if qq_official else 0
        # 每条消息最多带 QQ_OFFICIAL_IMAGE_LIMIT 张图（仅对 QQ 官方生效）；
        # 普通平台每个链接都可以带图
        images_left = QQ_OFFICIAL_IMAGE_LIMIT if qq_official else None

        chain = []
        reply = self._reply_component(event)
        if reply is not None:
            chain.append(reply)
        for index, og in enumerate(cards):
            title = _truncate(og["title"], max_title)
            site = _truncate(og["site"], max_title)
            desc = _truncate(og["description"], max_desc)

            headline = title or site or og["url"]
            lines = [""] if index else []
            lines.append(f"📄 {headline}")
            if desc:
                lines.append(desc)
            chain.append(Comp.Plain(_truncate("\n".join(lines), text_limit)))
            if og.get("image") is not None and (images_left is None or images_left > 0):
                chain.append(og["image"])
                if images_left is not None:
                    images_left -= 1
        return chain

    @staticmethod
    def _reply_component(event: AstrMessageEvent | None) -> Comp.Reply | None:
        """引用触发本次预览的原消息；拿不到消息 ID 时返回 None。"""
        if event is None:
            return None
        message_id = getattr(getattr(event, "message_obj", None), "message_id", None)
        if message_id is None or message_id == "":
            return None
        return Comp.Reply(id=str(message_id))

    def _config_int(self, key: str, default: int, minimum: int = 0) -> int:
        """读取整数配置；0 是有效值（如“不限制”“不去重”），不能当成未设置。"""
        value = self.config.get(key)
        if value is None or value == "":
            value = default
        try:
            value = int(value)
        except (TypeError, ValueError):
            value = default
        return max(minimum, value)

    def _timeout_seconds(self) -> float:
        """抓取超时秒数；非法值回退默认值，小于 1 的值按 1 秒处理。"""
        value = self.config.get("request_timeout", 10)
        if value is None or value == "":
            value = 10
        try:
            value = float(value)
        except (TypeError, ValueError):
            value = 10.0
        return max(1.0, value)

    def _user_agent(self) -> str:
        """读取 User-Agent；非 ASCII 或控制字符会导致 httpx 编码失败，回退默认值。"""
        value = str(self.config.get("user_agent") or DEFAULT_USER_AGENT)
        if not value.isascii() or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            logger.warning("[og-metadata] user_agent 含非 ASCII 或控制字符，已使用默认值")
            return DEFAULT_USER_AGENT
        return value

    async def terminate(self):
        """插件卸载/停用时调用"""
