"""给已下载的剧补全元数据：重写 tvshow.nfo / 每集 .nfo，补 poster.jpg。

背景：早期版本抓简介走的是 meta description，字数被站点截断在 150 字左右，
末尾还挂着省略号；标签也只取了列表卡片上的粗分类，缺 startDate / 语言 /
分级。这些 NFO 现在还在媒体库里，Emby 上就是短简介、错标签。

本模块对媒体库里已经下载的剧逐部重抓详情页，和现有 NFO 逐字段比对，
只有**确实更完整**才重写：

- 简介更长（不拿短的覆盖长的，避免站点回退时造成倒退）
- 补上原来缺的 startDate / 语言 / 分级
- 标签更全

同时补齐缺的或损坏的 poster.jpg。

只处理带 [huangguo-<id>] 后缀且包含视频的目录，不碰其他内容。

用法（容器内）：
    python -m HGXZ.refresh_metadata --dry-run   # 只列出要修的
    python -m HGXZ.refresh_metadata             # 实际修复
    python -m HGXZ.refresh_metadata --force     # 不看比对结果，全部重写
    python -m HGXZ.refresh_metadata --limit 5   # 单批最多处理 5 部
"""
from __future__ import annotations

from pathlib import Path
import argparse
import json
import logging
import re

from .cli import Archiver
from .core import Album, Episode, write_episode_nfo, write_tvshow_nfo
from .cover import valid_cover, write_cover
from .publisher import fetch_cdn_config

LOG = logging.getLogger('HGXZ')
PATTERN = re.compile(r'\[huangguo-(\d+)\]$')
VIDEO_SUFFIXES = ('.mp4', '.mkv', '.ts')

# 低于这个字数基本可以确定是被站点截断的 meta description。
# 早期 NFO 的简介普遍在 150 字上下且带省略号，正常简介多为 200 字以上。
MIN_PLOT_CHARS = 60
# 新简介比旧的短这么多就算退化，宁可保留旧的。
PLOT_REGRESSION = 10


def _sample_cover_path_for(archiver: Archiver, album_id: int) -> str:
    """给图床探测取一个真实封面路径，失败时返回空串（退化为根路径探测）。"""
    try:
        from .core import cover_paths
        return cover_paths(archiver.client.get_text(f'/video/{album_id}/'))[0]
    except Exception:  # noqa: BLE001
        return ''


def _parse_nfo(path: Path) -> dict:
    """读出 NFO 里我们关心的字段，用于和详情页比对。"""
    info = {'plot': '', 'genres': [], 'premiered': '',
            'language': '', 'mpaa': '', 'exists': False}
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return info
    info['exists'] = True
    plot_match = re.search(r'<plot[^>]*/>|<plot[^>]*>(.*?)</plot>', text, re.S)
    info['plot'] = (plot_match.group(1) or '').strip() if plot_match else ''
    info['genres'] = [g for g in re.findall(r'<genre>(.*?)</genre>', text)]
    for key, tag in (('premiered', 'premiered'), ('language', 'language'),
                     ('mpaa', 'mpaa')):
        match = re.search(rf'<{tag}[^>]*>(.*?)</{tag}>', text, re.S)
        info[key] = match.group(1).strip() if match else ''
    return info


def _plot_looks_cut(plot: str) -> bool:
    """简介是否值得去详情页重抓。

    三种情况都算：空的、短到不可能是完整简介、结尾挂着省略号。
    """
    text = plot.strip()
    if not text:
        return True
    if len(text) < MIN_PLOT_CHARS:
        return True
    return text.endswith(('…', '...'))


def _why_refresh(album: Album, old: dict) -> list[str]:
    """比对详情页结果和现有 NFO，返回需要重写的理由。空列表表示不用动。"""
    reasons: list[str] = []
    new_plot = (album.plot or '').strip()
    old_plot = (old.get('plot') or '').strip()
    if new_plot and len(new_plot) >= len(old_plot) + PLOT_REGRESSION:
        reasons.append(f'简介 {len(old_plot)}->{len(new_plot)} 字')
    elif not old_plot and new_plot:
        reasons.append('简介原为空')
    if album.premiered and not old.get('premiered'):
        reasons.append(f'补首播 {album.premiered}')
    if album.language and not old.get('language'):
        reasons.append('补语言')
    if album.content_rating and not old.get('mpaa'):
        reasons.append(f'补分级 {album.content_rating}')
    old_genres = {g.strip() for g in old.get('genres') or [] if g.strip()}
    new_genres = {g.strip() for g in (album.tags or []) if g.strip()}
    new_genres.add(album.category)
    missing = new_genres - old_genres
    if missing:
        reasons.append(f'补标签 {"/".join(sorted(missing)[:3])}')
    return reasons


def _rewrite_nfos(album_dir: Path, album: Album) -> None:
    write_tvshow_nfo(album_dir / 'tvshow.nfo', album)
    # 每集的 .nfo 也用剧集简介重写，Emby 单集页才有内容。
    for nfo in sorted(album_dir.glob('Season */*.nfo')):
        ep_match = re.search(r'\.S01E(\d+)\.nfo$', nfo.name, re.I)
        if not ep_match:
            continue
        number = int(ep_match.group(1))
        write_episode_nfo(nfo, album, Episode(album.id, number,
                                              f'S01E{number:02d}', album.plot))


def refresh(archiver: Archiver, *, dry_run: bool = False,
            force: bool = False, limit: int | None = None) -> dict:
    root = archiver.root
    stats = {'checked': 0, 'nfo_fixed': 0, 'poster_fixed': 0,
             'ok': 0, 'failed': 0, 'skipped': 0, 'details': []}
    categories = archiver.config['site']['categories']
    changed = 0
    for album_dir in sorted(root.glob('*/*[[]huangguo-*')):
        if limit is not None and changed >= limit:
            LOG.info('已达本批上限 %d 部，剩余留到下一批', limit)
            break
        if not album_dir.is_dir():
            continue
        match = PATTERN.search(album_dir.name)
        if not match:
            continue
        stats['checked'] += 1
        album_id = int(match.group(1))
        # 只处理真的下载了视频的目录
        has_video = any(
            p.suffix.lower() in VIDEO_SUFFIXES
            for p in album_dir.rglob('*') if p.is_file())
        if not has_video:
            stats['skipped'] += 1
            continue

        tvshow = album_dir / 'tvshow.nfo'
        poster = album_dir / 'poster.jpg'
        old = _parse_nfo(tvshow)
        needs_poster = not valid_cover(poster)
        # 提前结束只在「简介够长、标签齐、首播/语言/分级也都有、封面正常」
        # 时才安全。少判后面这几个字段，早期写出来的 NFO（那时候还不写
        # premiered/language/mpaa）会永远跳过详情页，元数据补不上。
        complete = (not _plot_looks_cut(old['plot'])
                    and old['genres']
                    and old['premiered']
                    and old['language']
                    and old['mpaa'])
        if not force and complete and not needs_poster:
            stats['ok'] += 1
            continue

        library_name = album_dir.parent.name
        bucket = next((c for c in categories
                       if c['library'] == library_name), categories[0])
        detail = archiver._fetch_detail(album_id, bucket)
        if detail is None:
            stats['failed'] += 1
            LOG.warning('album=%s 详情页失败，跳过: %s', album_id, album_dir.name)
            continue
        album = Album(detail.id, bucket['name'], detail.title, detail.plot,
                      detail.year, detail.tags, detail.episode_count,
                      detail.ended, detail.cover_url, detail.score,
                      detail.premiered, detail.language, detail.content_rating)

        reasons = ['强制重写'] if force else _why_refresh(album, old)
        needs_nfo = bool(reasons)

        if dry_run:
            LOG.info('[dry-run] album=%s %s | nfo=%s%s | poster=%s',
                     album_id, album_dir.name,
                     '需重写' if needs_nfo else '无需改动',
                     f' ({"；".join(reasons)})' if needs_nfo else '',
                     '需补' if needs_poster else 'ok')
            if needs_nfo:
                stats['nfo_fixed'] += 1
                changed += 1
                stats['details'].append({'id': album_id, 'reasons': reasons})
            elif needs_poster:
                changed += 1
            else:
                stats['ok'] += 1
            continue

        did_change = False
        if needs_nfo:
            try:
                _rewrite_nfos(album_dir, album)
                stats['nfo_fixed'] += 1
                did_change = True
                LOG.info('album=%s NFO 已重写 (%d 字简介, %d 标签) | %s',
                         album_id, len(album.plot), len(album.tags),
                         '；'.join(reasons))
            except Exception as exc:
                stats['failed'] += 1
                LOG.error('album=%s NFO 重写失败: %s', album_id, exc)
                continue

        if needs_poster:
            try:
                # 这条链路不经过 scan()，没有任务级锁定的图床主机，所以这里
                # 单独探一次：整批补齐封面只需要一次探测，比逐张试错便宜。
                if not archiver.image_hosts.status()['probes']:
                    archiver.image_hosts.refresh(
                        fetch_cdn_config(archiver.client),
                        sample_path=_sample_cover_path_for(archiver, album_id))
                host = archiver.image_hosts.active
                url = archiver.client.cover_url(album_id, host) or album.cover_url
                if not url:
                    raise RuntimeError('封面地址为空')
                write_cover(archiver.client.get_bytes(url), poster)
                archiver.image_hosts.report_success()
                stats['poster_fixed'] += 1
                did_change = True
                LOG.info('album=%s poster 已补', album_id)
            except Exception as exc:
                LOG.warning('album=%s poster 补齐失败: %s', album_id, exc)

        if did_change:
            changed += 1
        else:
            stats['ok'] += 1
    return stats


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default='/config/config.json')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--force', action='store_true',
                        help='不比对新旧内容，全部重写 NFO')
    parser.add_argument('--limit', type=int, default=None,
                        help='单批最多处理多少部，用于分批跑')
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text(encoding='utf-8'))
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

    archiver = Archiver(config)
    try:
        stats = refresh(archiver, dry_run=args.dry_run,
                        force=args.force, limit=args.limit)
        print(json.dumps(stats, ensure_ascii=False))
    finally:
        archiver.close()
    return 0 if stats['failed'] == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
