"""给已发现但缺封面的专辑补抓海报。

封面地址现在只能从「站点图床配置 + 卡片上的相对路径」拼出来：签名直链
一律返回空 body，拿它下载等于白跑。所以这里先锁一次图床，再逐部补。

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
from .cover import valid_cover, write_cover
from .publisher import fetch_cdn_config

LOG = logging.getLogger('HGXZ')


def backfill(archiver: Archiver, *, dry_run: bool = False,
             limit: int | None = None) -> dict:
    state = archiver.state
    cover_dir = archiver.cover_cache
    cover_dir.mkdir(parents=True, exist_ok=True)

    # 先从列表页把所有封面地址收集起来，一次扫完。
    # 卡片解析时已经把签名直链换算成可下载的 webp 地址。
    wanted: dict[int, str] = {}
    sample = ''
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
                if not sample:
                    sample = card.cover_url

    if not wanted:
        LOG.error('没有从列表页拿到任何封面地址，退出')
        return {'albums': 0, 'cached': 0, 'missing': 0, 'queued': 0,
                'saved': 0, 'failed': 0}

    total = state_album_count(state)
    # 不能只看文件在不在：早先版本写坏过 0 字节和 HTML 错误页，文件存在
    # 但根本不是图。valid_cover 同时校验大小和图片魔数，两种都捞出来。
    have: set[int] = set()
    broken: list[int] = []
    for path in cover_dir.glob('*.jpg'):
        try:
            album_id = int(path.stem)
        except ValueError:
            continue
        if valid_cover(path):
            have.add(album_id)
        else:
            broken.append(album_id)

    missing = [aid for aid in wanted if aid not in have]
    # 损坏的封面也要重下，排在缺的后面
    missing.extend(aid for aid in broken if aid in wanted and aid not in set(missing))
    if limit:
        missing = missing[:limit]

    stats = {'albums': total, 'cached': len(have),
             'missing': len(wanted) - len(have & set(wanted)),
             'broken': len(broken),
             'queued': len(missing), 'saved': 0, 'failed': 0}
    LOG.info('封面情况: 共 %d 部, 正常 %d, 待补 %d, 损坏重下 %d',
             stats['albums'], stats['cached'], stats['queued'],
             stats['broken'])
    if dry_run:
        return stats

    # 整批补封面只需要锁一次图床，逐张探测会拖很久。
    host = archiver.image_hosts.active
    if not archiver.image_hosts.status()['probes']:
        archiver.image_hosts.refresh(fetch_cdn_config(archiver.client),
                                     sample_path=sample)
        host = archiver.image_hosts.active
    LOG.info('使用图床 %s', host)

    for index, album_id in enumerate(missing, 1):
        url = wanted[album_id]
        destination = cover_dir / f'{album_id}.jpg'
        try:
            write_cover(archiver.client.get_bytes(url), destination)
            archiver.image_hosts.report_success()
            stats['saved'] += 1
            if index % 25 == 0:
                LOG.info('已补 %d/%d', index, len(missing))
        except Exception as exc:
            archiver.image_hosts.report_failure()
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
