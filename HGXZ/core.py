from __future__ import annotations

from dataclasses import dataclass
from html import unescape
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element, SubElement, ElementTree, indent
import json
import logging
import re
import time
from urllib.error import HTTPError

LOG = logging.getLogger('HGXZ')

ALBUM_DIR_RE = re.compile(r'^(.*?)\s*\[huangguo-(\d+)\]$')
WEBP_HOSTS = ('https://image.qnlycc.cn',)


@dataclass
class Album:
    id: int
    category: str
    title: str
    plot: str
    year: int
    tags: list[str]
    episode_count: int
    ended: bool
    cover_url: str
    score: float = 0.0
    premiered: str = ''
    language: str = ''
    content_rating: str = ''


@dataclass
class Episode:
    album_id: int
    number: int
    title: str
    plot: str


def sanitize_filename(value: str) -> str:
    value = re.sub(r'[\\/:*?"<>|]', '_', value)
    value = re.sub(r'\s+', ' ', value).strip().rstrip('.')
    # Keep UTF-8 encoded length under the 255-byte limit of common filesystems.
    encoded = value.encode('utf-8')
    if len(encoded) > 200:
        value = encoded[:200].decode('utf-8', errors='ignore').rstrip().rstrip('.')
    return value or 'Untitled'


def build_episode_filename(album_title: str, episode_number: int, suffix: str = '.mp4') -> str:
    return f"{sanitize_filename(album_title)}.S01E{episode_number:02d}{suffix}"


def parse_category_panel(source: str) -> tuple[list[int], int | None]:
    """Extract album IDs and the declared total from the 'latest' channel panel.

    The attribute order inside the panel tag is not guaranteed, so the total is
    looked up within the matched tag rather than relying on a fixed order.
    Returns ``total=None`` when the page does not declare one.
    """
    panel_start = re.search(r'<[^>]+data-channel-panel=["\']latest["\'][^>]*>', source, re.I)
    if not panel_start:
        return [], None
    tag_html = panel_start.group(0)
    tag_match = re.match(r'<\s*([a-zA-Z][\w:-]*)', tag_html)
    if not tag_match:
        return [], None
    tag = tag_match.group(1)
    total_match = re.search(r'data-panel-total=["\'](\d+)["\']', tag_html)
    total = int(total_match.group(1)) if total_match else None

    start = panel_start.end()
    depth = 1
    token_re = re.compile(rf'</?{re.escape(tag)}\b[^>]*>', re.I)
    end = len(source)
    for match in token_re.finditer(source, start):
        depth += -1 if match.group(0).startswith('</') else 1
        if depth == 0:
            end = match.start()
            break
    panel = source[start:end]
    seen: set[int] = set()
    result: list[int] = []
    # The site switched its album detail path from /detail/<id>/ to /video/<id>/
    # (old URLs redirect), so both forms are accepted.
    for raw in re.findall(r'href=["\']/(?:detail|video)/(\d+)/', panel, re.I):
        album_id = int(raw)
        if album_id not in seen:
            seen.add(album_id)
            result.append(album_id)
    return result, total


def parse_category_cards(source: str, category: str) -> list[Album]:
    """从分类列表页的卡片里一次性解析出专辑概要。

    站点把标题、简介、集数、评分、封面直链都渲染在列表卡片上，
    因此发现阶段完全不必逐部去抓详情页——那一步每部要 8-12 秒，
    1560 部就是八小时。列表页 39 页只要几分钟。
    """
    albums: list[Album] = []
    seen_ids: set[int] = set()
    for segment in source.split('class="hg-drama-card"')[1:]:
        # 不要按固定长度截断：短卡片会被截到下一张卡片的图，取到别人的封面。
        # 只在本卡片自己的结构范围内解析（到 body/title 块结束为止）。
        cut = segment.find('hg-drama-card__body')
        block = segment[:cut + 600] if cut > 0 else segment[:4000]
        href = re.search(r'href="/(?:video|detail)/(\d+)/"', block)
        if not href:
            continue
        album_id = int(href.group(1))
        if album_id in seen_ids:
            # 同一页里同一部剧可能被渲染两次（推荐位 + 列表区），只取第一次。
            continue
        seen_ids.add(album_id)
        title_match = re.search(r'class="hg-drama-card__title"><a[^>]*>(.*?)</a>', block, re.S)
        title = unescape(title_match.group(1)).strip() if title_match else ''
        if not title:
            alt = re.search(r'alt="([^"]*)"', block)
            title = unescape(alt.group(1)).strip() if alt else ''
        plot_match = re.search(r'class="hg-drama-card__desc">(.*?)</p>', block, re.S)
        plot = unescape(re.sub(r'<[^>]+>', '', plot_match.group(1))).strip() if plot_match else ''
        plot = re.sub(r'^剧情简介[:：]\s*', '', plot)
        ep_match = re.search(r'card__episode">([^<]*)<', block)
        episode_label = unescape(ep_match.group(1)).strip() if ep_match else ''
        score_match = re.search(r'card__score">([^<]*)<', block)
        score = 0.0
        if score_match:
            score_text = re.search(r'[\d.]+', score_match.group(1))
            if score_text:
                try:
                    score = float(score_text.group(0))
                except ValueError:
                    score = 0.0
        # 列表卡片只给出签名直链，而签名直链现在恒返回空 body。这里同步算一份
        # 可下载的 webp 地址，让下游不必再为每张卡片单独抓详情页。
        cover = signed_cover_url(block)
        webp_cover = webp_cover_url(cover) if cover else ''
        numbers = [int(x) for x in re.findall(r'(?:更新至|全)\s*(\d+)\s*集', episode_label)]
        episode_count = max(numbers, default=1)
        ended = bool(re.search(r'全\s*\d+\s*集|已完结|完结', episode_label))
        tags_match = re.search(r'sr-only">《[^》]*》([^<]*)<', block)
        # 站点改版会少掉这个标签，缺了就当没标签，不能让整页解析崩掉。
        tags = [t.strip() for t in re.split(r'[,，\s]+', tags_match.group(1))
                if t.strip()] if tags_match else []
        year_match = re.search(r'/upload[^/]*/[^/]*/(20\d{2})\d{4}/', cover) or re.search(r'/(20\d{2})\d{4}/', cover)
        year = int(year_match.group(1)) if year_match else 0
        albums.append(Album(album_id, category, title or f'huangguo-{album_id}', plot,
                            year, tags, episode_count, ended,
                            webp_cover or cover, score))
    return albums


def scan_category_pages(fetch, category: dict, max_pages: int = 100,
                        on_page=None, consecutive_limit: int = 10,
                        skipped_pages: list[int] | None = None) -> list[Album]:
    """逐页抓分类列表并解析卡片，遇到空页或重复页即停。

    ``fetch(path) -> html`` 由调用方提供，便于复用现有重试/代理逻辑。

    单页失败只跳过该页，不中止整轮——站点 TLS 抖动是常态，一页失败就
    放弃会连带丢掉后面所有页的剧。实测抖动率约三分之一，「连续 3 页失败」
    是正常现象而非站点故障，所以阈值放到 10 页才判定异常。
    """
    collected: list[Album] = []
    seen: set[int] = set()
    total: int | None = None
    consecutive_failures = 0
    if skipped_pages is None:
        skipped_pages = []
    page = 1
    while page <= max_pages:
        path = category['path'] if page == 1 else category['path'].rstrip('/') + f'/{page}/'
        # 站点 TLS 抖动很频繁，单页失败率不低；一页失败就放弃整个分类
        # 会让整轮同步看起来「什么都没发现」，所以每页重试几次。
        html = ''
        last_error: Exception | None = None
        for attempt in range(4):
            try:
                html = fetch(path)
                break
            except Exception as exc:
                last_error = exc
                time.sleep(1.2 * (attempt + 1))
        if not html:
            if page == 1:
                raise RuntimeError(f'{category["name"]} 首页抓取失败: {last_error}')
            # 404 是站点「没有这一页」的正常信号，不是故障。
            code = getattr(last_error, 'code', None)
            if code == 404:
                LOG.info('category=%s page=%d 不存在，该分类已抓完', category['name'], page)
                break
            # 抖动导致的失败只跳过这一页，不能中止整轮：实测第 46 页抖一次
            # 就会丢掉后面所有页的剧，而这类失败每天都会遇到。
            skipped_pages.append(page)
            consecutive_failures += 1
            LOG.warning('category=%s page=%d 抓取失败，跳过该页继续: %s',
                        category['name'], page, last_error)
            if consecutive_failures >= consecutive_limit:
                # 连续多页失败说明站点已经不可用，再扫也是白等。
                LOG.error('category=%s 连续 %d 页失败，判定站点异常，停止本分类',
                          category['name'], consecutive_failures)
                break
            page += 1
            continue
        consecutive_failures = 0
        cards = parse_category_cards(html, category['name'])
        fresh = [c for c in cards if c.id not in seen]
        if not fresh:
            break
        for card in fresh:
            seen.add(card.id)
            collected.append(card)
        if on_page:
            on_page(page, len(collected))
        if total is not None and len(collected) >= total:
            break
        total = total or None
        page += 1
    if skipped_pages:
        LOG.warning('category=%s 本轮有 %d 页抓取失败未覆盖: %s',
                    category['name'], len(skipped_pages), skipped_pages)
    return collected


def _meta(source: str, key: str, attr: str = 'name') -> str:
    pattern = rf'<meta[^>]+{attr}=["\']{re.escape(key)}["\'][^>]+content=["\']([^"\']*)["\']'
    match = re.search(pattern, source, re.I)
    if not match:
        pattern = rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]+{attr}=["\']{re.escape(key)}["\']'
        match = re.search(pattern, source, re.I)
    return unescape(match.group(1)).strip() if match else ''


def _json_ld_nodes(source: str) -> list[dict]:
    nodes: list[dict] = []
    for raw in re.findall(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', source, re.I | re.S):
        try:
            payload = json.loads(unescape(raw))
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            graph = payload.get('@graph')
            candidates = graph if isinstance(graph, list) else [graph] if isinstance(graph, dict) else [payload]
        elif isinstance(payload, list):
            candidates = payload
        else:
            candidates = []
        nodes.extend(node for node in candidates if isinstance(node, dict))
    return nodes


def _json_ld_series(source: str) -> dict:
    return next((node for node in _json_ld_nodes(source)
                 if node.get('@type') == 'TVSeries'), {})


def _json_ld_video(source: str) -> dict:
    return next((node for node in _json_ld_nodes(source)
                 if node.get('@type') == 'VideoObject'), {})


_COVER_HOST_HINT = re.compile(r'data-src=["\'](https?://[^"\']+\.(?:jpe?g|png|webp)[^"\']*)["\']', re.I)


def signed_cover_url(source: str, relative: str = '') -> str:
    """取封面直链。

    站点在 ``data-history`` 的 ``cover`` 字段给出本剧封面的相对路径
    （如 ``/upload_01/xiao/20260929/xxx.jpeg``），但不带签名；页面上
    渲染的是同一个路径加上 ``auth_key`` 的完整 URL。因此优先用相对路径
    去精确匹配，匹配不到才退回「页面第一张图」。

    早先无条件取第一张 ``data-src``，拿到的是首屏推荐位那部剧的封面，
    导致大批专辑共用同一张图。
    """
    candidates = [unescape(url).strip() for url in _COVER_HOST_HINT.findall(source)]
    candidates = [c for c in candidates
                  if 'cover-placeholder' not in c and '/static/' not in c]
    if not candidates:
        return ''
    rel = (relative or '').strip().lstrip('/')
    if rel:
        for candidate in candidates:
            if rel in candidate:
                return candidate
    return candidates[0]


def cover_paths(source: str) -> list[str]:
    paths: list[str] = []
    history_match = re.search(r'<body[^>]+data-history=(["\'])(.*?)\1', source, re.I | re.S)
    if history_match:
        try:
            history = json.loads(unescape(history_match.group(2)))
        except json.JSONDecodeError:
            history = {}
        cover = str(history.get('cover') or '').strip()
        match = re.search(r'(/upload(?:_01)?/[^"\'?#]+)', cover, re.I)
        if match:
            paths.append(match.group(1))
    values = re.findall(r'\b(?:data-src|poster)=["\']([^"\']+)["\']', source, re.I)
    values += re.findall(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', source, re.I)
    values += re.findall(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image', source, re.I)
    for value in values:
        match = re.search(r'(/upload(?:_01)?/[^"\'?#]+)', unescape(value), re.I)
        if match and match.group(1) not in paths:
            paths.append(match.group(1))
    return paths


def webp_cover_url(relative: str, host: str = WEBP_HOSTS[0]) -> str:
    value = (relative or '').strip()
    if not value:
        return ''
    if value.startswith(('http://', 'https://')):
        value = urlsplit(value).path
    if not value.startswith('/'):
        value = '/' + value
    if not re.search(r'/upload(?:_01)?/', value, re.I):
        return ''
    if value.lower().endswith('.webp'):
        return host.rstrip('/') + value
    if not re.search(r'\.(?:jpe?g|png|bmp)$', value, re.I):
        return ''
    return host.rstrip('/') + value + '.webp'


def parse_detail_html(album_id: int, category: str, source: str) -> Album:
    # Capture the attribute up to its matching quote: the payload may be
    # HTML-escaped (&quot;) or contain raw quotes of the other kind.
    history_match = re.search(r'<body[^>]+data-history=(["\'])(.*?)\1', source, re.I | re.S)
    history = {}
    if history_match:
        try:
            history = json.loads(unescape(history_match.group(2)))
        except json.JSONDecodeError:
            history = {}
    numbers = [int(x) for x in re.findall(r'data-ep-id=["\'](\d+)', source, re.I)]
    title = str(history.get('title') or '').strip()
    if not title:
        raw_title = re.search(r'<title[^>]*>(.*?)</title>', source, re.I | re.S)
        title = unescape(raw_title.group(1)).split(' - ')[0].strip() if raw_title else ''
    series = _json_ld_series(source)
    video = _json_ld_video(source)
    plot = str(history.get('desc') or '').strip() or _meta(source, 'description')
    # 页面把简介末尾的截断省略号混进正文；去掉它，避免下游把完整简介误判为截断。
    plot = plot.rstrip('…').rstrip()
    # og:image 和签名 data-src 经常返回空内容；保留相对路径匹配逻辑，
    # 让新的 WebP 下载链路能从 history.cover 精确找到本剧封面。
    cover = signed_cover_url(source, str(history.get('cover') or '')) \
        or _meta(source, 'og:image', 'property')
    # A real detail page always carries at least one of these structures. When
    # none is present the response is an anti-bot challenge or an error page,
    # and parsing it would fabricate an album titled "huangguo-<id>".
    if not title and not numbers and not plot and not cover:
        raise ValueError(
            f'album {album_id}: detail page has no recognizable metadata '
            '(blocked by anti-bot or site layout changed)')
    actual_category = str(history.get('cat') or category).strip()
    genre = series.get('genre')
    if isinstance(genre, list):
        tags = [str(x).strip() for x in genre if str(x).strip()]
        tags = [tag for tag in tags if tag not in {actual_category, 'AI成人短剧', 'AI成人漫剧'}]
    else:
        tags = [x.strip() for x in str(history.get('tags') or '').split(',') if x.strip()]
    episode_label = str(history.get('episode') or '')
    if not numbers:
        numbers = [int(x) for x in re.findall(r'(?:更新至|全)\s*(\d+)\s*集', episode_label)]
    episode_count = max(numbers, default=1)
    ended = bool(re.search(r'全\s*\d+\s*集|已完结|完结', episode_label))
    # 封面路径形如 /upload_01/xiao/20260929/xxx.jpeg，日期在倒数第二段。
    start_date = str(series.get('startDate') or '').strip()
    year = int(start_date[:4]) if re.match(r'^20\d{2}-\d{2}-\d{2}', start_date) else 0
    if not year:
        year_match = re.search(r'/upload[^/]*/[^/]*/(20\d{2})\d{4}/', cover) or re.search(r'/(20\d{2})\d{4}/', cover)
        year = int(year_match.group(1)) if year_match else 0
    language = str(series.get('inLanguage') or '').strip()
    content_rating = str(video.get('contentRating') or '').strip()
    try:
        score = float(str(history.get('score') or 0).strip())
    except ValueError:
        score = 0.0
    return Album(album_id, actual_category, title or f'huangguo-{album_id}', plot,
                 year, tags, episode_count, ended, cover, score,
                 start_date[:10] if re.match(r'^\d{4}-\d{2}-\d{2}', start_date) else '',
                 language, content_rating)


def _write_xml(path: Path, root: Element) -> None:
    indent(root, space='  ')
    buffer = BytesIO()
    ElementTree(root).write(buffer, encoding='utf-8', xml_declaration=True)
    data = buffer.getvalue()
    # Skip rewriting when content is unchanged so Emby does not rescan.
    if path.is_file() and path.read_bytes() == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _sub(root: Element, name: str, value: object) -> None:
    node = SubElement(root, name)
    node.text = str(value)


def write_tvshow_nfo(path: Path, album: Album) -> None:
    root = Element('tvshow')
    _sub(root, 'title', album.title)
    _sub(root, 'originaltitle', album.title)
    _sub(root, 'sorttitle', album.title)
    _sub(root, 'plot', album.plot)
    if album.premiered:
        _sub(root, 'premiered', album.premiered)
    if album.language:
        _sub(root, 'language', album.language)
    if album.content_rating:
        _sub(root, 'mpaa', album.content_rating)
    if album.year:
        _sub(root, 'year', album.year)
    _sub(root, 'status', 'Ended' if album.ended else 'Continuing')
    if album.score:
        rating = SubElement(root, 'rating', {'max': '10', 'default': 'true'})
        _sub(rating, 'value', album.score)
        _sub(rating, 'votes', 1)
    _sub(root, 'genre', album.category)
    for tag in album.tags:
        _sub(root, 'genre', tag)
    _sub(root, 'studio', '黄果短剧')
    _sub(root, 'thumb', 'poster.jpg')
    uid = SubElement(root, 'uniqueid', {'type': 'huangguoai', 'default': 'true'})
    uid.text = str(album.id)
    _write_xml(path, root)


def write_episode_nfo(path: Path, album: Album, episode: Episode) -> None:
    root = Element('episodedetails')
    _sub(root, 'title', episode.title)
    _sub(root, 'showtitle', album.title)
    _sub(root, 'season', 1)
    _sub(root, 'episode', episode.number)
    _sub(root, 'plot', episode.plot or album.plot)
    if album.premiered:
        _sub(root, 'aired', album.premiered)
    _sub(root, 'studio', '黄果短剧')
    uid = SubElement(root, 'uniqueid', {'type': 'huangguoai', 'default': 'true'})
    uid.text = f'{album.id}-{episode.number}'
    _write_xml(path, root)


def cover_relative_path(source: str) -> str:
    """从 data-history 里取本剧封面的相对路径（不带签名）。

    站点把它作为权威标识：``/upload_01/xiao/20260929/xxx.jpeg``。
    页面上渲染的完整 URL 就是这个路径再加上 auth_key 签名。
    """
    match = re.search(r'<body[^>]+data-history=(["\'])(.*?)\1', source, re.I | re.S)
    if not match:
        return ''
    try:
        history = json.loads(unescape(match.group(2)))
    except json.JSONDecodeError:
        return ''
    return str(history.get('cover') or '').strip()
