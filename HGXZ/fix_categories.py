"""修正分类写错的专辑：库里的分类字段 + 媒体库里放错位置的目录。

站点详情页的 cat 是泛化名（「短剧」「漫剧」），而配置里的分类是目录名
（「AI成人短剧」「AI成人漫剧」）。早期挑着下载时按第一个分类顶替，
导致漫剧被建进了短剧目录。

用法：
    python -m HGXZ.fix_categories --dry-run
    python -m HGXZ.fix_categories
"""
from __future__ import annotations

from pathlib import Path
import argparse
import json
import logging
import re
import shutil

from .core import sanitize_filename
from .state import StateDB

LOG = logging.getLogger('HGXZ')
ALBUM_DIR_RE = re.compile(r'^(.*?)\s*\[huangguo-(\d+)\]$')


def resolve_bucket(label: str, categories: list[dict]) -> dict | None:
    """把站点的泛化分类名（短剧/漫剧）映射到配置里的分类桶。"""
    label = (label or '').strip()
    if not label:
        return None
    for category in categories:
        if category['name'] == label:
            return category
    for category in categories:
        if label in category['name']:
            return category
    return None


def fix(state: StateDB, root: Path, categories: list[dict], dry_run: bool = False) -> dict:
    stats = {'albums_fixed': 0, 'dirs_moved': 0, 'dirs_missing': 0, 'failed': 0}
    rows = state.conn.execute(
        'SELECT id, category, title, directory FROM albums').fetchall()
    for row in rows:
        album_id = int(row['id'])
        current = (row['category'] or '').strip()
        bucket = resolve_bucket(current, categories)
        if bucket is None or bucket['name'] == current:
            continue  # 已经是对的，或匹配不到

        new_category = bucket['name']
        library = sanitize_filename(bucket['library'])
        old_dir = (row['directory'] or '').strip()
        new_dir = ''

        if old_dir:
            src = Path(old_dir)
            if src.is_dir():
                # 目录当前在哪个 library 下，就说明它被建错了位置。
                parent = src.parent
                if parent.name != library:
                    dst = root / library / src.name
                    if dst.exists():
                        LOG.warning('album=%s 目标目录已存在，跳过搬移: %s', album_id, dst)
                    else:
                        if not dry_run:
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(src), str(dst))
                        LOG.info('album=%s 目录搬移 %s -> %s', album_id, src, dst)
                        stats['dirs_moved'] += 1
                    new_dir = str(dst)
                else:
                    new_dir = str(src)
            else:
                stats['dirs_missing'] += 1
                new_dir = str(root / library / src.name)

        if dry_run:
            LOG.info('[dry-run] album=%s 分类 %r -> %r', album_id, current, new_category)
        else:
            state.conn.execute(
                'UPDATE albums SET category = ?, directory = ? WHERE id = ?',
                (new_category, new_dir, album_id))
            state.conn.commit()
        stats['albums_fixed'] += 1
    return stats


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default='/config/config.json')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text(encoding='utf-8'))
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

    state = StateDB(Path(config['state']['database']))
    try:
        stats = fix(state, Path(config['download']['root']),
                    config['site']['categories'], dry_run=args.dry_run)
        print(json.dumps(stats, ensure_ascii=False))
    finally:
        state.close()
    return 0 if stats['failed'] == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
