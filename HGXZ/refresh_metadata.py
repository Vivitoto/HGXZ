"""给已下载的剧补全元数据：重写 tvshow.nfo / 每集 .nfo，补 poster.jpg。

背景：发现阶段为了提速改成直接读列表页卡片，卡片上只有标题/集数/评分/
封面，没有简介和精确标签。订阅追更时卡片被直接传进 sync_album，跳过了
详情页，于是 tvshow.nfo 的 <plot> 是空的。本模块对媒体库里已经下载的剧
逐部重抓详情页，用完整信息重写 NFO；顺带把缺的 poster.jpg 补上。

只处理带 [huangguo-<id>] 后缀且包含视频的目录，不碰其他内容。

用法（容器内）：
    python -m HGXZ.refresh_metadata --dry-run   # 只列出要修的
    python -m HGXZ.refresh_metadata             # 实际修复
    python -m HGXZ.refresh_metadata --force     # 连简介已完整的也重写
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


def _sample_cover_path_for(archiver: Archiver, album_id: int) -> str:
    """给图床探测取一个真实封面路径，失败时返回空串（退化为根路径探测）。"""
    try:
        from .core import cover_paths
        return cover_paths(archiver.client.get_text(f'/video/{album_id}/'))[0]
    except Exception:  # noqa: BLE001
        return ''


def _parse_nfo(path: Path) -> tuple[str, list[str]]:
    """返回 (plot 文本, genre 列表)。"""
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return '', []
    plot_match = re.search(r'<plot[^>]*/>|<plot[^>]*>(.*?)</plot>', text, re.S)
    plot = (plot_match.group(1) or '').strip() if plot_match else ''
    genres = re.findall(r'<genre>(.*?)</genre>', text)
    return plot, genres


def refresh(archiver: Archiver, *, dry_run: bool = False,
            force: bool = False) -> dict:
    root = archiver.root
    stats = {'checked': 0, 'nfo_fixed': 0, 'poster_fixed': 0,
             'ok': 0, 'failed': 0, 'skipped': 0}
    categories = archiver.config['site']['categories']
    for album_dir in sorted(root.glob('*/*[[]huangguo-*')):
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
        plot, genres = _parse_nfo(tvshow) if tvshow.is_file() else ('', [])
        needs_nfo = force or not tvshow.is_file() or not plot
        needs_poster = not valid_cover(poster)
        if not needs_nfo and not needs_poster:
            stats['ok'] += 1
            continue
        if dry_run:
            LOG.info('[dry-run] album=%s %s  nfo=%s poster=%s',
                     album_id, album_dir.name,
                     '需重写' if needs_nfo else 'ok',
                     '需补' if needs_poster else 'ok')
            stats['nfo_fixed' if needs_nfo else 'ok'] += 1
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

        if needs_nfo:
            try:
                write_tvshow_nfo(tvshow, album)
                # 每集的 .nfo 也用剧集简介重写，Emby 单集页才有内容。
                for nfo in sorted(album_dir.glob('Season */*.nfo')):
                    ep_match = re.search(r'\.S01E(\d+)\.nfo$', nfo.name, re.I)
                    number = int(ep_match.group(1)) if ep_match else None
                    if number is None:
                        continue
                    episode = Episode(album.id, number,
                                      f'S01E{number:02d}', album.plot)
                    write_episode_nfo(nfo, album, episode)
                stats['nfo_fixed'] += 1
                LOG.info('album=%s NFO 已重写 (%d 字简介, %d 标签)',
                         album_id, len(album.plot), len(album.tags))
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
                LOG.info('album=%s poster 已补', album_id)
            except Exception as exc:
                LOG.warning('album=%s poster 补齐失败: %s', album_id, exc)
        stats['ok'] += 1
    return stats


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default='/config/config.json')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--force', action='store_true',
                        help='简介已完整的也重写 NFO')
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text(encoding='utf-8'))
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

    archiver = Archiver(config)
    try:
        stats = refresh(archiver, dry_run=args.dry_run, force=args.force)
        print(json.dumps(stats, ensure_ascii=False))
    finally:
        archiver.close()
    return 0 if stats['failed'] == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
