"""清理媒体库里「已发现但没下载」的空剧集目录。

只发现不下载的剧以前会在媒体库里建出 Season 01/ + nfo + poster，
结果是 Emby 里一堆 0 集的空剧。这个脚本把它们清掉：
- 目录下有真实视频文件：保留，什么都不动
- 目录下没有任何视频：整目录删除

海报先搬到 /data/covers 缓存，WebUI 的列表图不会因为清理而丢失。
"""
from __future__ import annotations

from pathlib import Path
import argparse
import json
import logging
import shutil

from .cover import valid_cover
from .state import StateDB

LOG = logging.getLogger('HGXZ')
VIDEO_SUFFIXES = {'.mp4', '.mkv', '.ts', '.avi', '.mov', '.flv', '.webm', '.m4v'}


def has_video(album_dir: Path) -> bool:
    try:
        for path in album_dir.rglob('*'):
            if path.is_file() and path.suffix.lower() in VIDEO_SUFFIXES:
                return True
    except OSError:
        # 读不了就当它有内容，宁可不删。
        return True
    return False


def prune(root: Path, cover_cache: Path, dry_run: bool = False) -> dict:
    stats = {'scanned': 0, 'kept_video': 0, 'removed': 0,
             'covers_moved': 0, 'failed': 0}
    if not root.is_dir():
        LOG.error('媒体库根目录不存在: %s', root)
        return stats
    cover_cache.mkdir(parents=True, exist_ok=True)

    # 只处理带 [huangguo-<id>] 后缀的目录，别碰用户自己的媒体。
    candidates = [p for p in root.rglob('*')
                  if p.is_dir() and p.name.startswith('[') is False
                  and p.name.rstrip().endswith(']')
                  and '[huangguo-' in p.name]
    for album_dir in sorted(candidates):
        stats['scanned'] += 1
        try:
            album_id = album_dir.name.rsplit('[huangguo-', 1)[1].rstrip(']')
        except (IndexError, ValueError):
            continue
        if has_video(album_dir):
            stats['kept_video'] += 1
            continue
        # 没下载过：把海报搬进缓存，再删目录。
        poster = album_dir / 'poster.jpg'
        if not dry_run and valid_cover(poster):
            target = cover_cache / f'{album_id}.jpg'
            if not target.exists():
                try:
                    shutil.copy2(poster, target)
                    stats['covers_moved'] += 1
                except OSError as exc:
                    LOG.warning('move cover failed album=%s: %s', album_id, exc)
        if dry_run:
            LOG.info('[dry-run] would remove %s', album_dir)
            stats['removed'] += 1
            continue
        try:
            shutil.rmtree(album_dir)
            stats['removed'] += 1
        except OSError as exc:
            stats['failed'] += 1
            LOG.error('remove failed album=%s dir=%s: %s', album_id, album_dir, exc)
    return stats


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default='/config/config.json')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text(encoding='utf-8'))
    root = Path(config['download']['root'])
    cache_setting = config.get('state', {}).get('cover_cache')
    cover_cache = Path(cache_setting) if cache_setting else Path(config['state']['database']).parent / 'covers'
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

    stats = prune(root, cover_cache, dry_run=args.dry_run)
    print(json.dumps(stats, ensure_ascii=False))

    # 删完把库里指向空目录的记录清空，WebUI 才不会显示不存在的路径。
    if not args.dry_run and stats['removed']:
        state = StateDB(Path(config['state']['database']))
        try:
            cleared = state.clear_missing_directories()
            print(json.dumps({'cleared_directories': cleared}, ensure_ascii=False))
        finally:
            state.close()
    return 0 if stats['failed'] == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
