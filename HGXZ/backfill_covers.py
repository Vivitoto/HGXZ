"""给已发现但缺封面的专辑补抓海报。

封面直链就写在分类列表页的卡片里，所以整站扫一遍列表页
（几十页）就能拿到全部封面地址，比逐部抓详情页快一个数量级。

用法：
    python -m HGXZ.backfill_covers            # 补齐缺的
    python -m HGXZ.backfill_covers --dry-run  # 只看缺多少
"""
from __future__ import annotations

from pathlib import Path
import argparse
import json
import logging

from .cli import Archiver
from .core import scan_category_pages

LOG = logging.getLogger('HGXZ')


def backfill(archiver: Archiver, *, dry_run: bool = False,
             limit: int | None = None) -> dict:
    state = archiver.state
    cover_dir = archiver.cover_cache
    cover_dir.mkdir(parents=True, exist_ok=True)

    # 先从列表页把所有封面直链收集起来，一次扫完。
    wanted: dict[int, str] = {}
    for category in archiver.config['site']['categories']:
        try:
            cards = scan_category_pages(
                archiver.client.get_text, category,
                max_pages=archiver.MAX_CATEGORY_PAGES)
        except Exception as exc:
            LOG.error('category=%s scan failed: %s', category['name'], exc)
            continue
        LOG.info('category=%s cards=%d', category['name'], len(cards))
        for card in cards:
            if card.cover_url:
                wanted[card.id] = card.cover_url

    total = state_album_count(state)
    have = {int(p.stem) for p in cover_dir.glob('*.jpg')}
    missing = [aid for aid in wanted if aid not in have]
    if limit:
        missing = missing[:limit]

    stats = {'albums': total, 'cached': len(have),
             'missing': len(wanted) - len(have & set(wanted)),
             'queued': len(missing), 'saved': 0, 'failed': 0}
    LOG.info('封面情况: 共 %d 部, 已有 %d, 待补 %d',
             stats['albums'], stats['cached'], stats['queued'])
    if dry_run:
        return stats

    from .cover import write_cover
    for index, album_id in enumerate(missing, 1):
        url = wanted[album_id]
        try:
            write_cover(archiver.client.get_bytes(url), cover_dir / f'{album_id}.jpg')
            stats['saved'] += 1
            if index % 25 == 0:
                LOG.info('已补 %d/%d', index, len(missing))
        except Exception as exc:
            stats['failed'] += 1
            LOG.warning('album=%s cover failed: %s', album_id, exc)
    return stats


def state_album_count(state) -> int:
    row = state.conn.execute('SELECT COUNT(*) FROM albums').fetchone()
    return int(row[0]) if row else 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default='/config/config.json')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--limit', type=int, default=None)
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text(encoding='utf-8'))
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

    archiver = Archiver(config)
    try:
        stats = backfill(archiver, dry_run=args.dry_run, limit=args.limit)
        print(json.dumps(stats, ensure_ascii=False))
    finally:
        archiver.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
