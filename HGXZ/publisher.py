"""地址发布页解析：站点主域名 + 图床配置。

站点的业务域名换得很勤，发布页本身却一直挂在 Cloudflare Pages 上打不掉，
所以它是整条自愈链的锚点：

    发布页（不变）
        ├─ 自动发现 -> 站点域名（常变）
        └─ 站点 /cdn-config.js -> 图床域名（也会变）

发布页把真实数据放在 ``publish.js`` 里而不是 DOM 里，那不是一个 JSON 文档：
它同时含 ``//`` 注释、变量引用（``JumpPage``）和拼接逻辑，直接 ``json.loads``
必然失败。这里只做字符串字面量提取，提取不到就当没解析出东西，交给调用方
保留原有配置。
"""
from __future__ import annotations

import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen

LOG = logging.getLogger(__name__)

PUBLISH_JS_URL = 'https://huangguoai.pages.dev/publish.js'

_USER_AGENT = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
               'Chrome/131 Safari/537.36')

# 探测多少个子域名组合。19 个子域 x 2 个主域 = 38 个，全测一轮要好几十秒，
# 而实际上前十几个里必然有可用的，够用即可。
MAX_CANDIDATES = 12
PROBE_TIMEOUT = 8.0
PROBE_WORKERS = 8

# 播放接口探测的兜底样本：优先用库里已下载的剧，没有历史记录时用这部。
# 17123 是首次接入时的验证剧目，长期存在；真被下架了也没关系——探测会
# 退回「只看首页」的判定，不会误杀所有域名。
PLAYBACK_SAMPLE = (17123, 1)


def _fetch(url: str, timeout: float = 20.0, attempts: int = 8) -> str:
    """抓发布页脚本。

    Cloudflare Pages 这边 TLS 抖动很重：实测单次成功率只有 1/3 左右，
    重试 4 次仍有约两成概率全灭。这里开到 8 次并逐步退避，否则「发布页
    暂时抖动」会被误判成「站点没有可用域名」，进而触发不该有的降级。
    """
    last_error: Exception | None = None
    for attempt in range(attempts):
        request = Request(url, headers={'User-Agent': _USER_AGENT})
        try:
            with urlopen(request, timeout=timeout) as response:
                return response.read().decode('utf-8', errors='replace')
        except Exception as error:  # noqa: BLE001 - 抖动种类多，统一重试
            last_error = error
            if attempt < attempts - 1:
                time.sleep(min(0.6 * (attempt + 1), 2.0))
    raise last_error or RuntimeError('publish.js fetch failed')


def _js_array(source: str, name: str) -> list[str]:
    """取出 ``var <name> = [...]`` 里的字符串字面量。

    注释和变量引用会被自然丢掉：这里只认单双引号包裹的字符串。

    两个坑：数组内可能夹着 ``// 清华大学`` 这类行内注释；而 URL 里的 ``//``
    又和注释前缀长一样。因此只在**引号外**剔除注释——先整体扫一遍，把引号
    外的 ``//`` 到行尾抹掉，再提取字符串。
    """
    match = re.search(rf'var\s+{re.escape(name)}\s*=\s*\[', source)
    if not match:
        return []
    start = match.end()
    end = source.find('];', start)
    if end < 0:
        end = source.find(']', start)
    if end < 0:
        return []
    body = source[start:end]

    cleaned: list[str] = []
    quote = ''
    index = 0
    length = len(body)
    while index < length:
        char = body[index]
        if quote:
            cleaned.append(char)
            if char == quote:
                quote = ''
            index += 1
            continue
        if char in ('"', "'"):
            quote = char
            cleaned.append(char)
            index += 1
            continue
        if body.startswith('//', index):
            newline = body.find('\n', index)
            index = length if newline < 0 else newline
            continue
        cleaned.append(char)
        index += 1

    values = re.findall(r'[\'"]([^\'"]*)[\'"]', ''.join(cleaned))
    return [value.strip() for value in values if value.strip()]


def _normalise_site(value: str) -> str:
    text = (value or '').strip()
    if not text:
        return ''
    if text.startswith('//'):
        text = 'https:' + text
    elif not text.startswith(('http://', 'https://')):
        text = 'https://' + text
    return text if text.endswith('/') else text + '/'


def parse_publish_js(source: str) -> dict:
    """解析发布页脚本，返回子域、主域和固定线路。

    返回的每项都可能是空列表，调用方必须能容忍：站点随时可能改这份脚本。
    """
    return {
        'subdomains': _js_array(source, 'subdomains'),
        'domains': _js_array(source, 'urls'),
        'high_speed': _js_array(source, 'highSpeedUrls'),
        'forever': _js_array(source, 'foreverUrls'),
        'mirrors': _js_array(source, 'otherUrls'),
    }


def build_candidates(parsed: dict, limit: int = MAX_CANDIDATES) -> list[str]:
    """把子域 x 主域组合成候选站地址，固定的高速线路排在前面。

    发布页里的高速线路已经是完整 URL（常以 ``https://`` 开头），组合出来的
    才是裸主机名，两种都要按同一套规则规范化，否则 ``https://`` 会被拼两遍。
    """
    candidates: list[str] = []

    for url in parsed.get('high_speed', []):
        normalised = _normalise_site(url)
        if normalised and normalised not in candidates:
            candidates.append(normalised)

    subdomains = parsed.get('subdomains') or []
    domains = parsed.get('domains') or []
    for index in range(len(subdomains) * len(domains)):
        if len(candidates) >= limit:
            break
        subdomain = subdomains[index % len(subdomains)]
        domain = domains[index % len(domains)]
        candidate = _normalise_site(f'{subdomain}.{domain}')
        if candidate and candidate not in candidates:
            candidates.append(candidate)

    return candidates[:limit]


def _probe_site(url: str, attempts: int = 3,
                sample_episode: tuple[int, int] | None = None) -> dict:
    """探测一个站地址是否真的在服务。

    打站点首页而不是 ``/video/1/``：小 id 的剧未必存在，用固定 id 会把
    健康的站点误判成 404。首页则一定存在。

    光看首页不够——首页、详情页、封面全都正常，播放接口却返回 404 的域名
    真的存在过。下完一轮才发现播不了，等于白跑一整趟同步。所以这里多做
    一步：拿一部固定的测试剧调 playback 接口，通了才算真正可用。

    单次尝试不可信——这批域名背后是同一套边缘节点，TLS 抖动会让单次请求
    随机失败。所以每台试 ``attempts`` 次，成功一次即算可用；延迟取成功的
    那几次里最快的一次。
    """
    best: dict | None = None
    result: dict = {'url': url, 'ok': False, 'status': 0, 'elapsed_ms': 0,
                    'error': 'not probed', 'playable': None}
    for attempt in range(attempts):
        started = time.monotonic()
        request = Request(urljoin(url, './'), headers={'User-Agent': _USER_AGENT})
        try:
            with urlopen(request, timeout=PROBE_TIMEOUT) as response:
                body = response.read(4096)
                status = response.status
        except HTTPError as error:
            result = {'url': url, 'ok': False, 'status': error.code,
                      'elapsed_ms': int((time.monotonic() - started) * 1000),
                      'error': f'HTTP {error.code}', 'playable': None}
        except (URLError, TimeoutError, ConnectionError, OSError) as error:
            result = {'url': url, 'ok': False, 'status': 0,
                      'elapsed_ms': int((time.monotonic() - started) * 1000),
                      'error': f'{type(error).__name__}: {error}', 'playable': None}
        else:
            elapsed = int((time.monotonic() - started) * 1000)
            ok = status == 200 and len(body) >= 1024
            result = {'url': url, 'ok': ok, 'status': status,
                      'elapsed_ms': elapsed,
                      'error': '' if ok else f'short body ({len(body)} bytes)',
                      'playable': None}
        if result['ok']:
            best = result
            break
        if attempt < attempts - 1:
            time.sleep(0.4)

    probe = best if best is not None else result
    if probe['ok'] and sample_episode:
        album_id, episode = sample_episode
        playable, detail = _probe_playback(url, album_id, episode)
        probe['playable'] = playable
        if not playable:
            probe['ok'] = False
            probe['error'] = f'播放接口不可用: {detail}'
    return probe


def _probe_playback(url: str, album_id: int, episode: int) -> tuple[bool, str]:
    """探测播放接口是否真的能取到播放地址。

    必须走加密通道：明文 ``GET /api/videos/<id>/play`` 早已废弃、恒返回空，
    直接用 urlopen 只会得到 404 或空体，会把好域名全判死。
    """
    try:
        from .site import HuangguoClient
        client = HuangguoClient(url, request_interval=0, timeout=int(PROBE_TIMEOUT))
        client.play_url(album_id, episode)
        return True, ''
    except Exception as error:  # noqa: BLE001 - 任何异常都算播放不可用
        return False, f'{type(error).__name__}: {str(error)[:80]}'



def probe_sites(urls: list[str], workers: int = PROBE_WORKERS,
                sample_episode: tuple[int, int] | None = None) -> list[dict]:
    """并发探测一组站地址。

    ``sample_episode`` 给出时额外验证播放接口——只探首页会把「能看页面但
    播不了」的域名误判成可用。
    """
    if not urls:
        return []
    with ThreadPoolExecutor(max_workers=min(workers, len(urls))) as pool:
        results = list(pool.map(
            lambda u: _probe_site(u, sample_episode=sample_episode), urls))
    results.sort(key=lambda item: (not item['ok'], item['elapsed_ms']))
    return results


def discover(publish_url: str = PUBLISH_JS_URL,
             limit: int = MAX_CANDIDATES,
             sample_episode: tuple[int, int] | None = None,
             retry_delay: float = 60.0) -> dict:
    """完整跑一次发现：抓发布页 -> 组合候选 -> 探测 -> 排序。

    ``sample_episode`` 给出时，候选域名还要通过播放接口验证才算可用——
    只看首页会挑中「页面能开、视频播不出」的域名。

    候选**全灭**时等 ``retry_delay`` 秒重跑一轮。实测抖动是成片出现的：
    同一批域名某次 53 秒全灭，几分钟后 6.5 秒 8/8 全通。定时任务里碰上
    第一轮那种情况就等于白等一天，所以整批失败值得再试一次。

    任何一步失败都返回 ``ok=False``，调用方必须保留原有配置不动。
    这条约束是硬性的：发布页偶尔返回半截内容，若拿它覆盖配置，容器会在
    下一次同步时彻底失去可用域名。
    """
    first = _discover_once(publish_url, limit, sample_episode)
    if first.get('ok'):
        return first

    # 只有「候选探到了但全不可用」才值得重试。发布页本身抓不到、
    # 结构解析失败这些重试一次也没用，直接返回失败。
    if not first.get('probed'):
        return first

    LOG.warning('候选域名全部不可用，%.0f 秒后重试一轮', retry_delay)
    time.sleep(retry_delay)
    second = _discover_once(publish_url, limit, sample_episode)
    second['retried'] = True
    if second.get('ok'):
        LOG.info('重试后找到可用域名: %s', second['base_url'])
    else:
        LOG.error('重试后仍然没有可用域名，保留现有配置')
    return second


def _discover_once(publish_url: str, limit: int,
                   sample_episode: tuple[int, int] | None) -> dict:
    result = {'ok': False, 'discovered_at': None, 'base_url': '',
              'backup_urls': [], 'probed': 0, 'alive': 0, 'error': None,
              'retried': False}
    try:
        source = _fetch(publish_url)
    except Exception as error:  # noqa: BLE001 - 网络异常种类繁多，统一降级
        result['error'] = f'发布页抓取失败: {type(error).__name__}: {error}'
        LOG.warning(result['error'])
        return result

    parsed = parse_publish_js(source)
    if not parsed['subdomains'] or not parsed['domains']:
        result['error'] = '发布页结构变化，未能解析出子域或主域'
        LOG.warning(result['error'])
        return result

    candidates = build_candidates(parsed, limit=limit)
    if not candidates:
        result['error'] = '候选站地址为空'
        LOG.warning(result['error'])
        return result

    probes = probe_sites(candidates, sample_episode=sample_episode)
    alive = [item for item in probes if item['ok']]
    result.update({
        'ok': bool(alive),
        'discovered_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'probed': len(probes),
        'alive': len(alive),
        'base_url': alive[0]['url'].rstrip('/') if alive else '',
        'backup_urls': [item['url'].rstrip('/') for item in alive[1:]],
        'probes': probes,
    })
    if not alive:
        result['error'] = f'{len(probes)} 个候选地址全部探测失败'
        LOG.warning(result['error'])
    else:
        LOG.info('发布页发现完成：%d/%d 可用，首选 %s',
                 len(alive), len(probes), result['base_url'])
    return result


_DEFINE_RE = re.compile(r'^\s*define\s*\((.*)\)\s*;?\s*$', re.S)


def parse_cdn_config(source: str) -> dict:
    """解析站点图床配置。

    ``/cdn-config.js`` 是 AMD 包装（``define({...});``），不能直接 json.loads
    整个响应；页面内联的 ``#crypto-image-config`` 则是裸 JSON。这里两种都认。
    """
    text = (source or '').strip()
    if not text:
        return {}
    match = _DEFINE_RE.match(text)
    if match:
        text = match.group(1).strip()
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def fetch_cdn_config(client, base_url: str = '') -> dict:
    """读站点图床配置。

    两个来源内容相同：优先 ``/cdn-config.js``（不必解析 HTML），失败再退回
    详情页里的 ``#crypto-image-config``。都拿不到返回空字典，调用方退回内置
    的主机列表即可。
    """
    try:
        source = client.get_text('/cdn-config.js')
        config = parse_cdn_config(source)
        if config:
            return config
    except Exception as error:  # noqa: BLE001
        LOG.debug('cdn-config.js 获取失败: %s', error)

    try:
        page = client.get_text('/video/1/')
    except Exception as error:  # noqa: BLE001
        LOG.debug('详情页获取失败，无法读取图床配置: %s', error)
        return {}

    match = re.search(
        r'id=["\']crypto-image-config["\'][^>]*>(.*?)</script>', page, re.S)
    if not match:
        return {}
    return parse_cdn_config(match.group(1))


@dataclass
class DiscoveryStatus:
    running: bool = False
    last_run: str | None = None
    last_error: str | None = None
    last_result: dict | None = None
