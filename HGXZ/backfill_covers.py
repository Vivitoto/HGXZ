"""给已发现但缺封面的专辑补抓海报。

封面地址只能从「站点图床配置 + 详情页里的相对路径」拼出来：签名直链一律
返回空 body，拿它下载等于白跑。所以先锁一次图床，再逐部补。

**为什么不扫分类页**：早先的实现要把所有分类页翻一遍（40 多页、四百多秒）
才凑齐封面地址，而实际缺封面的往往只有几十部。为了几十张图跑一遍全站扫描，
既慢又容易在站点抖动时反复卡死——实测那一次全部卡在 TLS 中断和 404 上，
四十分钟没能跑完。现在直接按专辑 id 取详情页，缺多少跑多少。

用法：
    python -m HGXZ.backfill_covers            # 补齐缺的
    python -m HGXZ.backfill_covers --dry-run  # 只看缺多少
    python -m HGXZ.backfill_covers --limit 10 # 单批最多补 10 张
"""
from __future__ import annotations

from pathlib import Path
import argparse
import json
import logging

from .cli import Archiver
from .cover import valid_cover, write_cover
from .publisher import fetch_cdn_config

LOG = logging.getLogger('HGXZ')


def _scanned_covers(cover_dir: Path) -> tuple[set[int], list[int]]:
    """扫一遍封面缓存目录，区分「正常」和「文件在但内容是坏的」。

    不能只看文件在不在：早先版本在图床返回 200 + 空 body 时照样落盘，
    于是文件存在、WebUI 却显示不出图。只按 is_file() 判断会把这类漏掉，
    永远补不上。valid_cover 校验大小和图片魔数，两种都能捞出来。
    """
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
    return have, broken


def backfill(archiver: Archiver, *, dry_run: bool = False,
             limit: int | None = None) -> dict:
    state = archiver.state
    cover_dir = archiver.cover_cache
    cover_dir.mkdir(parents=True, exist_ok=True)

    album_ids = [int(row[0]) for row in
                 state.conn.execute('SELECT id FROM albums ORDER BY id')]
    have, broken = _scanned_covers(cover_dir)
    broken_set = set(broken)

    # 缺文件的排前面，损坏的排后面一起重下。
    missing = [aid for aid in album_ids if aid not in have and aid not in broken_set]
    missing.extend(aid for aid in album_ids if aid in broken_set)
    if limit:
        missing = missing[:limit]

    stats = {'albums': len(album_ids), 'cached': len(have),
             'missing': len(album_ids) - len(have),
             'broken': len(broken), 'queued': len(missing),
             'saved': 0, 'failed': 0, 'skipped_no_url': 0}
    LOG.info('封面情况: 共 %d 部, 正常 %d, 待补 %d, 损坏重下 %d',
             stats['albums'], stats['cached'], stats['queued'],
             stats['broken'])
    if dry_run:
        return stats

    # 整批补封面只锁一次图床，逐张探测会拖很久。
    sample = _sample_cover_path(archiver, missing[0]) if missing else ''
    if not archiver.image_hosts.status()['probes']:
        archiver.image_hosts.refresh(fetch_cdn_config(archiver.client),
                                     sample_path=sample)
    host = archiver.image_hosts.active
    LOG.info('使用图床 %s，开始补 %d 张', host, len(missing))

    for index, album_id in enumerate(missing, 1):
        destination = cover_dir / f'{album_id}.jpg'
        try:
            url = archiver.client.cover_url(album_id, host)
            if not url:
                stats['skipped_no_url'] += 1
                LOG.warning('album=%s 详情页没有可用的封面路径', album_id)
                continue
            write_cover(archiver.client.get_bytes(url), destination)
            archiver.image_hosts.report_success()
            stats['saved'] += 1
            if index % 10 == 0:
                LOG.info('已补 %d/%d', index, len(missing))
        except Exception as exc:
            archiver.image_hosts.report_failure()
            stats['failed'] += 1
            LOG.warning('album=%s cover failed: %s', album_id, exc)
    return stats


def _sample_cover_path(archiver: Archiver, album_id: int) -> str:
    """给图床探测取一个真实封面路径，取不到就返回空串（退化为根路径探测）。"""
    try:
        return archiver.client.cover_url(album_id, '') or ''
    except Exception:  # noqa: BLE001
        return ''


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
    return 0 if stats['failed'] == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
