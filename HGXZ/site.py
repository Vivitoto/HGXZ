from __future__ import annotations

from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener, ProxyHandler, urlopen
from urllib.request import getproxies as url_getproxies
import json
import logging
import random
import time

from .edge_crypto import EdgeChannel
from .core import cover_relative_path, signed_cover_url


LOG = logging.getLogger(__name__)


class HuangguoClient:
    def __init__(
        self,
        base_url: str,
        request_interval: float = 2.0,
        timeout: int = 30,
        backup_urls: list[str] | None = None,
    ):
        urls = [base_url, *(backup_urls or [])]
        self.base_urls = list(dict.fromkeys(url.rstrip('/') for url in urls if url))
        if not self.base_urls:
            raise ValueError('at least one site base URL is required')
        self.base_url = self.base_urls[0]
        self.request_interval = request_interval
        self.timeout = timeout
        self.last_request = 0.0
        self.user_agent = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36'
        self._backup_requests = 0
        # 连续成功次数达到阈值后锁定当前站点，避免主站/备用站来回切换。
        self._streak = 0
        self._base_stable = False
        self._STABLE_STREAK = 3
        self._edge = EdgeChannel(self._edge_transport)
        # 显式 opener：容器里常驻代理时，urlopen 的全局默认 opener 不一定吃到环境变量，
        # 这里按环境代理构造一次，失败退化为直连。
        proxies = url_getproxies() or {}
        self._opener = build_opener(ProxyHandler(proxies)) if proxies else build_opener()

    def _throttle(self) -> None:
        wait = self.request_interval - (time.monotonic() - self.last_request)
        if wait > 0:
            time.sleep(wait + random.uniform(0, min(0.25, self.request_interval / 4)))

    # 阶梯切换：锁定当前域名，它挂了才按配置顺序往下试，试到能用就锁住。
    # 不做候选个数上限——实测 9 个备用域名全部可用，砍掉候选等于白白浪费。
    # 也不并发轮询，避免每次切换都重新 TLS 握手把整轮同步拖成龟速。
    STALL_TIMEOUT = 25.0

    def _candidates(self, is_absolute: bool) -> list[str | None]:
        if is_absolute:
            return [None]
        if self._base_stable:
            # 当前域名连续成功过，只用它；失败时由 _request 重新走完整候选。
            return [self.base_url]
        ordered: list[str | None] = [self.base_url]
        if self.base_url != self.base_urls[0]:
            # 已经切到备用站了，定期回探主站，避免临时故障把主站永久踢出。
            self._backup_requests += 1
            if self._backup_requests >= 20:
                self._backup_requests = 0
                ordered = [self.base_urls[0]]
        for url in self.base_urls:
            if url not in ordered:
                ordered.append(url)
        return ordered

    def _request(self, method: str, path: str, *, data: bytes | None = None, headers: dict | None = None) -> bytes:
        self._throttle()
        is_absolute = path.startswith('http')
        last_error: Exception | None = None
        try:
            # 第一轮用缓存好的候选（稳定的域名只会有它自己）。
            candidates = self._candidates(is_absolute)
            tried: list[str | None] = []
            while candidates:
                candidate = candidates[0]
                tried.append(candidate)
                url = path if is_absolute else candidate + path
                referer = self.base_url + '/' if is_absolute else candidate + '/'
                request_headers = {'User-Agent': self.user_agent, 'Referer': referer}
                request_headers.update(headers or {})
                outcome = None
                for attempt in range(3):
                    req = Request(url, method=method, data=data, headers=request_headers)
                    try:
                        with self._opener.open(req, timeout=self.timeout) as response:
                            body = response.read()
                        outcome = body
                        break
                    except (HTTPError, URLError, TimeoutError, ConnectionError, OSError) as error:
                        last_error = error
                        self._streak = 0
                        self._base_stable = False
                        if is_absolute:
                            if attempt == 2:
                                raise
                            time.sleep(0.6 * (attempt + 1))
                            continue
                        if attempt < 2:
                            time.sleep(0.6 * (attempt + 1))
                if outcome is not None:
                    if candidate and candidate != self.base_url:
                        LOG.warning('site base URL switched to: %s', candidate)
                        self.base_url = candidate
                        self._backup_requests = 0
                        self._streak = 1
                        self._base_stable = False
                    else:
                        self._streak += 1
                        if self._streak >= self._STABLE_STREAK:
                            self._base_stable = True
                    return outcome
                # 这个域名三次都没通，换下一个（若还没到列表末尾）。
                if is_absolute or len(candidates) <= 1:
                    break
                LOG.warning('site request failed via %s; trying backup: %s', candidate, last_error)
                rest = [u for u in self.base_urls if u not in tried]
                candidates = rest[:1] + rest[1:]
        finally:
            self.last_request = time.monotonic()
        raise last_error or RuntimeError('site request failed')

    def get_text(self, path: str) -> str:
        return self._request('GET', path).decode('utf-8', errors='replace')

    def get_bytes(self, url: str) -> bytes:
        return self._request('GET', url)

    # -- 加密通道 ---------------------------------------------------------
    def _edge_transport(self, base_url: str, endpoint: str, body: bytes) -> tuple[int, bytes]:
        """给 EdgeChannel 用的裸传输：只发到指定的 base_url，不做故障切换。

        会话是按站点主机握手的，换主机必须重新握手，因此这里固定单主机；
        失败时由调用方决定是否换下一个候选主机重来一遍。
        """
        url = base_url.rstrip('/') + endpoint
        req = Request(url, method='POST', data=body, headers={
            'User-Agent': self.user_agent,
            'Referer': base_url.rstrip('/') + '/',
            'Origin': base_url.rstrip('/'),
            'Content-Type': 'application/json',
            'Accept': 'application/json',
        })
        # 站点边缘节点会零星回 502 / 断开 TLS，握手和调用都需要重试几次才稳。
        last_error: Exception | None = None
        for attempt in range(4):
            try:
                with self._opener.open(req, timeout=self.timeout) as response:
                    return response.status, response.read()
            except HTTPError as error:
                payload = error.read() if error.fp else b''
                if error.code in (502, 503, 504) and attempt < 3:
                    last_error = error
                    time.sleep(0.8 * (attempt + 1))
                    continue
                return error.code, payload
            except (URLError, TimeoutError, ConnectionError, OSError) as error:
                last_error = error
                if attempt < 3:
                    time.sleep(0.8 * (attempt + 1))
                    continue
                raise
        raise last_error or RuntimeError('edge transport failed')

    def _edge_call(self, scope: str, method: str, path: str, *,
                   body: bytes | None = None,
                   content_type: str = '') -> bytes:
        """在当前站点主机上执行一次加密调用，主机失效时依次重试候选主机。"""
        self._throttle()
        candidates = [self.base_url, *[u for u in self.base_urls if u != self.base_url]]
        last_error: Exception | None = None
        try:
            for candidate in candidates:
                try:
                    status, payload = self._edge.call(
                        candidate, scope, method, path,
                        body=body, content_type=content_type)
                except (HTTPError, URLError, TimeoutError, ConnectionError, OSError) as error:
                    last_error = error
                    self._edge.reset()
                    continue
                except RuntimeError as error:
                    # 握手/协议错误多半是该主机不可用，换一个再试
                    last_error = error
                    self._edge.reset()
                    continue
                if candidate != self.base_url:
                    LOG.warning('site base URL switched to: %s', candidate)
                    self.base_url = candidate
                    self._backup_requests = 0
                if status != 200:
                    raise RuntimeError(
                        f'加密接口返回 HTTP {status}: '
                        f'{payload[:120].decode("utf-8", "replace")}')
                return payload
            raise last_error or RuntimeError('加密接口调用失败')
        finally:
            self.last_request = time.monotonic()

    def play_url(self, album_id: int, episode: int) -> tuple[str, dict]:
        """取某集的播放清单地址，返回 (m3u8 地址, CDN 请求头)。

        旧接口 ``GET /api/videos/<id>/play`` 已废弃（恒返回空 video_url），
        现在必须走加密通道的 ``POST /api/videos/<id>/episodes/<ep>/playback``。
        CDN 侧对清单/密钥/分片有额外的鉴权头，下载器必须带着它们请求。
        """
        path = f'/api/videos/{int(album_id)}/episodes/{int(episode)}/playback'
        raw = self._edge_call('playback', 'POST', path,
                             body=None, content_type='application/json')
        payload = json.loads(raw)
        data = payload.get('data') or payload
        streams = data.get('streams') or {}
        url = (streams.get('main') or streams.get('preview') or '').strip()
        if not url:
            raise RuntimeError('empty video_url')
        return url, self._cdn_headers(data.get('cdn') or {})

    def _cdn_headers(self, cdn: dict) -> dict:
        """把 playback 响应里的 cdn 段翻译成需要附加的请求头。

        ``x-cdn-app`` 缺了会 403 —— 前端在 xhrSetup 里成对设置，别只抄一半。
        """
        headers: dict[str, str] = {}
        auth_key = str(cdn.get('authKey') or '').strip()
        auth_value = str(cdn.get('authValue') or '').strip()
        app = str(cdn.get('app') or '').strip()
        if auth_key and auth_value:
            headers[auth_key] = auth_value
        if app:
            headers['x-cdn-app'] = app
        return headers

    def cover_url(self, album_id: int) -> str:
        """取封面地址：优先用详情页里的签名 CDN 直链。

        ``POST /api/media/covers`` 现在恒返回 400（{"error":"请求无法处理"}），
        该接口已经不可用，因此退回详情页解析出来的 pic.drleao.cn 签名链。
        封面内容是 AES-128-CBC 加密的 JPEG，由 cover.write_cover 解密。
        """
        try:
            html = self.get_text(f'/video/{int(album_id)}/')
        except Exception as error:
            # 站点 TLS 抖动频繁，封面是可选元数据，多试几次再放弃。
            html = ''
            for attempt in range(3):
                time.sleep(1.5 * (attempt + 1))
                try:
                    html = self.get_text(f'/video/{int(album_id)}/')
                    break
                except Exception as retry_error:
                    error = retry_error
            if not html:
                LOG.warning('album=%s cover detail fetch failed: %s', album_id, error)
                return ''
        # 详情页里有十几张图（首屏推荐位 + 相关推荐），必须用 data-history
        # 里本剧封面的相对路径去精确匹配，否则抓到的是别人的封面。
        return signed_cover_url(html, cover_relative_path(html))
