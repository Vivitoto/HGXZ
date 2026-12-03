"""图床域名池。

站点封面托管在多个图床域名上，域名会随运营方策略更换。早先的实现把主机名
写死在代码里，结果站点一换图床，整批封面就再也取不到；后来又改成每张封面
都拼地址直接取，只要主机抽风，同一批封面就会在多个域名之间来回跳，日志里
全是切换记录，失败根本没法复现。

所以这里做两件事：

1. 主机列表从站点自己公布的 ``/cdn-config.js`` 读，站点换图床时自动跟上；
2. 一次任务里只锁定一个主机，探测只在任务开始时做一次。运行期只有在连续
   失败达到阈值时才切换到下一个候选，避免单张图的抖动被当成主机故障。

探测判定刻意不依赖固定测试图：测试图随时可能被删，会把能用的主机误判为不可用。
真实的「这张封面取不到」由运行期的 ``report_failure`` 反映。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, ProxyHandler
from urllib.request import getproxies as url_getproxies
import logging
import time

LOG = logging.getLogger(__name__)

# 2026-12 实测顺序。站点换图床后会被 /cdn-config.js 覆盖，留在这里只是
# 为了站点配置接口本身挂掉时不至于整批封面全废（实测 image 节点 5/5，
# new2 只有 2/5，pic 虽然返回 200 但 body 为空）。
DEFAULT_HOSTS = (
    'https://image.qnlycc.cn',
    'https://new2.qnlycc.cn',
    'https://pic.qnlycc.cn',
)

_USER_AGENT = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
               'Chrome/131 Safari/537.36')


@dataclass
class HostProbe:
    """单个主机的探测结果。"""

    url: str
    ok: bool = False
    status: int = 0
    elapsed_ms: int = 0
    error: str = ''
    successes: int = 0


@dataclass
class _HostState:
    url: str
    successes: int = 0
    alive: bool = True
    extra: dict = field(default_factory=dict)


def _normalize_host(value: str) -> str:
    """把配置里各种写法的图床地址规范成 ``https://host`` 形式。"""
    text = (value or '').strip()
    if not text:
        return ''
    if '://' not in text:
        text = 'https://' + text
    parts = urlsplit(text)
    if not parts.hostname:
        return ''
    if parts.scheme not in ('http', 'https'):
        return ''
    return f'{parts.scheme}://{parts.netloc}'


def host_candidates(site_config: dict | None) -> list[str]:
    """从站点图床配置推出候选主机列表。

    站点的 ``webp`` 段有两个字段都可能是取图主机：``base`` 是前端实际用来
    拼地址的那台，``hosts`` 是原图 URL 的来源白名单。实测最稳的那台
    （image.qnlycc.cn）恰恰只出现在 ``hosts`` 里，所以两边都要收，去重保序。
    """
    ordered: list[str] = []
    webp = (site_config or {}).get('webp') or {}
    base = webp.get('base')
    if isinstance(base, str):
        normalized = _normalize_host(base)
        if normalized:
            ordered.append(normalized)
    hosts = webp.get('hosts')
    if isinstance(hosts, list):
        for host in hosts:
            if not isinstance(host, str):
                continue
            normalized = _normalize_host(host)
            if normalized and normalized not in ordered:
                ordered.append(normalized)
    return ordered


class ImageHostPool:
    """任务级锁定的图床主机池，线程安全。"""

    # 图床是纯 CDN，8 秒足够；拖太久会让任务启动阶段变慢。
    PROBE_TIMEOUT = 8.0
    # 连续失败多少张封面才认定当前主机劣化。
    FAIL_THRESHOLD = 3
    # 每台主机探测几次。new2 单次成功率只有 2/5，只试一次会误判为不可用。
    PROBE_ATTEMPTS = 2
    # 并发探测线程数。候选通常只有个位数，6 个足够且不会给图床压力。
    PROBE_WORKERS = 6

    def __init__(self, candidates: list[str] | None = None):
        normalised = [h for h in (_normalize_host(c) for c in (candidates or [])) if h]
        self._candidates: list[str] = list(dict.fromkeys(normalised)) or list(DEFAULT_HOSTS)
        self._states: list[_HostState] = [_HostState(url=url) for url in self._candidates]
        self._active_index = 0
        self._fail_streak = 0
        self._webp_disabled = False
        self._lock = Lock()
        self._probes: list[HostProbe] = []
        try:
            proxies = url_getproxies() or {}
            self._opener = build_opener(ProxyHandler(proxies)) if proxies else build_opener()
        except Exception:  # pragma: no cover - 代理探测失败不应拖垮封面
            self._opener = build_opener()

    # -- 探测 -----------------------------------------------------------
    def _probe_once(self, host: str, sample_path: str) -> HostProbe:
        """用真实封面路径探测主机，而不是拿根路径判连通。

        根路径探测分不清「这台是图床」和「这台只是活着」：实测
        huangguoai.com 的根路径返回 200 有内容，但它在图床白名单里只是
        源站域名，拼 .webp 取不到任何图片；而真正可用的 image.qnlycc.cn
        根路径反而返回空 body。所以必须打真实封面路径。

        ``sample_path`` 形如 ``/upload_01/upload/20261201/xxx.jpeg``，
        会按站点的 WebP 规则拼成 ``<host><path>.webp``。
        """
        if not sample_path:
            # 没有真实样本时只能退回根路径，此时判据放宽到「有响应即可」，
            # 由运行期的 report_failure 兜底纠偏。
            return self._probe_root(host)

        url = host.rstrip('/') + sample_path.strip()
        if not url.lower().endswith('.webp'):
            url += '.webp'
        started = time.monotonic()
        request = Request(url, headers={'User-Agent': _USER_AGENT})
        try:
            with self._opener.open(request, timeout=self.PROBE_TIMEOUT) as response:
                body = response.read(2048)
                status = response.status
        except HTTPError as error:
            elapsed = int((time.monotonic() - started) * 1000)
            return HostProbe(url=host, ok=False, status=error.code,
                             elapsed_ms=elapsed, error=f'HTTP {error.code}')
        except (URLError, TimeoutError, ConnectionError, OSError) as error:
            elapsed = int((time.monotonic() - started) * 1000)
            return HostProbe(url=host, ok=False, status=0, elapsed_ms=elapsed,
                             error=f'{type(error).__name__}: {error}')
        elapsed = int((time.monotonic() - started) * 1000)
        # 图床内容是 AES 密文，不会有可读的文件头；只要求拿到足够多的字节。
        ok = status == 200 and len(body) >= 64
        return HostProbe(url=host, ok=ok, status=status, elapsed_ms=elapsed,
                         error='' if ok else 'empty or non-200 sample response')

    def _probe_root(self, host: str) -> HostProbe:
        started = time.monotonic()
        request = Request(host + '/', headers={'User-Agent': _USER_AGENT})
        try:
            with self._opener.open(request, timeout=self.PROBE_TIMEOUT) as response:
                body = response.read(4096)
                status = response.status
        except HTTPError as error:
            return HostProbe(url=host, ok=False, status=error.code,
                             elapsed_ms=int((time.monotonic() - started) * 1000),
                             error=f'HTTP {error.code}')
        except (URLError, TimeoutError, ConnectionError, OSError) as error:
            return HostProbe(url=host, ok=False, status=0,
                             elapsed_ms=int((time.monotonic() - started) * 1000),
                             error=f'{type(error).__name__}: {error}')
        elapsed = int((time.monotonic() - started) * 1000)
        empty_ok = status == 200 and len(body) < 64
        return HostProbe(url=host, ok=not empty_ok, status=status,
                         elapsed_ms=elapsed,
                         error='HTTP 200 with empty body' if empty_ok else '')

    def _probe_host(self, host: str, sample_path: str) -> HostProbe:
        best: HostProbe | None = None
        successes = 0
        for _ in range(self.PROBE_ATTEMPTS):
            probe = self._probe_once(host, sample_path)
            if probe.ok:
                successes += 1
                if best is None or not best.ok or probe.elapsed_ms < best.elapsed_ms:
                    best = probe
            elif best is None:
                best = probe
        assert best is not None
        best.ok = successes > 0
        best.successes = successes
        return best

    def refresh(self, site_config: dict | None = None, *,
                use_defaults: bool = True,
                sample_path: str = '') -> list[HostProbe]:
        """任务开始时调用一次：确定候选列表、探测并锁定第一个可用主机。

        ``use_defaults`` 为 False 时只用站点给出的主机（或构造时传入的候选），
        不再并进内置默认列表。生产路径保持 True，让站点配置整个挂掉时仍有
        内置兜底；测试用它把探测范围钉死、避免真的打到 CDN 上。

        ``sample_path`` 是本次任务里随便一张真实封面的相对路径。有它才能
        判断「这台主机真的能出图」而不只是「这台主机活着」——图床白名单里
        混着源站域名（huangguoai.com），根路径探测会把它们误判为可用。
        """
        discovered = host_candidates(site_config)
        if discovered and use_defaults:
            merged = list(dict.fromkeys(discovered + list(DEFAULT_HOSTS)))
        elif discovered:
            merged = list(dict.fromkeys(discovered))
        elif use_defaults:
            merged = list(DEFAULT_HOSTS)
        else:
            merged = list(dict.fromkeys(self._candidates))

        webp = (site_config or {}).get('webp') or {}
        if site_config and webp.get('enabled') is False:
            # 开关关掉不等于 CDN 上没有文件，所以仍然探测，只是记一笔，
            # 方便日后整批封面真的取不到时能对上原因。
            LOG.warning('站点已关闭 webp 变体，封面链路需要重新评估')

        probes: list[HostProbe] = []
        with ThreadPoolExecutor(max_workers=self.PROBE_WORKERS) as pool:
            futures = [pool.submit(self._probe_host, host, sample_path)
                       for host in merged]
            for future in futures:
                try:
                    probes.append(future.result())
                except Exception as error:  # noqa: BLE001
                    probes.append(HostProbe(url='', ok=False,
                                            error=f'{type(error).__name__}: {error}'))

        # 可用优先 -> 成功次数多的优先 -> 响应快的优先。
        probes.sort(key=lambda p: (not p.ok, -p.successes, p.elapsed_ms))

        with self._lock:
            self._probes = probes
            self._states = [_HostState(url=p.url, successes=p.successes, alive=p.ok)
                            for p in probes]
            self._candidates = [p.url for p in probes]
            self._fail_streak = 0
            self._active_index = 0
            first_alive = next((i for i, p in enumerate(probes) if p.ok), None)
            if first_alive is not None:
                self._active_index = first_alive
            else:
                self._active_index = 0
                LOG.error('所有图床主机探测均失败，封面将回落到内置首选 %s',
                          self._candidates[0] if self._candidates else DEFAULT_HOSTS[0])

        if probes:
            summary = ', '.join(
                f'{p.url}({"ok" if p.ok else "fail"}/{p.successes}/{p.elapsed_ms}ms)'
                for p in probes)
            LOG.info('图床探测完成，锁定 %s；结果: %s', self.active, summary)
        return probes

    # -- 运行期 ---------------------------------------------------------
    @property
    def active(self) -> str:
        with self._lock:
            if not self._candidates:
                return DEFAULT_HOSTS[0]
            index = min(self._active_index, len(self._candidates) - 1)
            return self._candidates[index]

    @property
    def webp_disabled(self) -> bool:
        with self._lock:
            return self._webp_disabled

    def report_success(self) -> None:
        with self._lock:
            self._fail_streak = 0
            if self._candidates:
                index = min(self._active_index, len(self._states) - 1)
                self._states[index].successes += 1

    def report_failure(self) -> str:
        """记一次失败；连续失败到阈值时切换主机。

        并行下载时多个线程会同时报失败，这里在锁内完成「判定 + 切换 + 清零」，
        保证一次抖动只会推进一格，而不是每个线程各推一格连跳好几级。
        """
        with self._lock:
            self._fail_streak += 1
            if self._fail_streak < self.FAIL_THRESHOLD:
                index = min(self._active_index, len(self._candidates) - 1) if self._candidates else 0
                return self._candidates[index] if self._candidates else DEFAULT_HOSTS[0]
            self._fail_streak = 0
            if not self._candidates:
                return DEFAULT_HOSTS[0]
            next_index = self._active_index + 1
            if next_index >= len(self._candidates):
                # 候选全轮一遍了：说明整条 webp 链路都不可用，别再无限重试。
                self._webp_disabled = True
                LOG.error('所有图床主机连续失败，判定 webp 封面链路不可用，本次任务跳过封面')
                return self._candidates[min(self._active_index, len(self._candidates) - 1)]
            self._active_index = next_index
            chosen = self._candidates[next_index]
        LOG.warning('图床主机连续失败，切换到 %s', chosen)
        return chosen

    # -- 诊断 -----------------------------------------------------------
    def status(self) -> dict:
        # 注意不要在这里调用 self.active：它内部也会取同一把非可重入锁，
        # 会把自己锁死。锁内直接算当前主机。
        with self._lock:
            if self._candidates:
                index = min(self._active_index, len(self._candidates) - 1)
                current = self._candidates[index]
            else:
                current = DEFAULT_HOSTS[0]
            return {
                'active': current,
                'candidates': list(self._candidates),
                'fail_streak': self._fail_streak,
                'webp_disabled': self._webp_disabled,
                'probes': [
                    {'url': p.url, 'ok': p.ok, 'status': p.status,
                     'elapsed_ms': p.elapsed_ms, 'successes': p.successes,
                     'error': p.error}
                    for p in self._probes
                ],
            }
