from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import argparse
import json
import logging
import logging.handlers
import os
import threading
import time
import re

from .core import (Album, Episode, build_episode_filename, cover_paths,
                   parse_category_panel, parse_detail_html, sanitize_filename,
                   scan_category_pages, write_episode_nfo, write_tvshow_nfo)
from .download import download_hls, probe_media, validate_media
from .cover import valid_cover, write_cover
from .site import HuangguoClient
from .state import StateDB
from .imagehost import ImageHostPool
from .publisher import PLAYBACK_SAMPLE, fetch_cdn_config
from .version import __version__

LOG = logging.getLogger('HGXZ')


def _is_permanent_failure(error: Exception) -> bool:
    """判断一次下载失败是否值得重试。

    原来的实现是拿 ``'404'`` / ``'403'`` 这类裸数字做子串匹配，结果
    「加密接口请求失败 (HTTP 404)」这种**临时**故障也被判成永久失败，
    直接放弃整集不重试——实测同一个域名紧接着连续 5 次都能成功。

    现在只认明确的业务语义：剧集被下架、播放地址为空这类重试多少次都
    不会变的情况。网络层、加密层的 4xx 一律当作可重试。
    """
    message = str(error).lower()
    permanent_markers = (
        'empty video_url', 'play endpoint failed',
        '已下架', '下架', '不存在',
        'no such episode', 'episode not found',
    )
    return any(marker in message for marker in permanent_markers)


class Archiver:
    MAX_CATEGORY_PAGES = 100
    # 站点封面接口 TLS 抖动是常态，实测单次成功率仅 75%。
    # 单张图重试 3 次可到 95%，重试间隔取 1 秒即可跨过瞬时抖动。
    COVER_RETRY = 3
    COVER_RETRY_DELAY = 1

    def __init__(self, config: dict):
        self.config = config
        site = config['site']
        self.client = HuangguoClient(
            site['base_url'],
            float(site.get('request_interval', 2)),
            int(site.get('timeout', 30)),
            backup_urls=site.get('backup_urls', []),
        )
        self.root = Path(config['download']['root'])
        self.state = StateDB(Path(config['state']['database']))
        self.retries = int(config['download'].get('retries', 3))
        self.minimum_duration = float(config['download'].get('minimum_duration', 3))
        self.recheck_days = float(config['download'].get('recheck_days', 7))
        self.failure_cooldown_hours = float(config['download'].get('failure_cooldown_hours', 24))
        self.episode_timeout = float(config['download'].get('episode_timeout', 1800))
        # 已发现但没下载的剧，书签图集中放这里，供 WebUI 列表显示；
        # 不再往媒体库里塞空目录。
        cache_dir = config.get('state', {}).get('cover_cache')
        if cache_dir:
            self.cover_cache = Path(cache_dir)
        else:
            self.cover_cache = Path(config['state']['database']).parent / 'covers'
        self.cover_cache.mkdir(parents=True, exist_ok=True)
        # 图床主机在一次任务内锁定，探测只发生在 scan() 开头。
        self.image_hosts = ImageHostPool()

    def close(self):
        self.state.close()

    def _sample_episode(self) -> tuple[int, int] | None:
        """挑一部剧的一集做播放接口探测样本。

        优先用库里已下载过的——它一定存在且通常还在架上；没有历史记录时
        退回探测用的固定样本。拿不到就返回 None，此时域名探测只看首页。
        """
        try:
            rows = self.state.all_albums(status='downloaded', limit=5)
        except Exception:  # noqa: BLE001
            rows = []
        for row in rows:
            album_id = row.get('id')
            if album_id:
                return (int(album_id), 1)
        # 库里还没有任何下载记录时用一个固定样本；它不存在也不影响，
        # 探测失败会自动退回「只看首页」的判定。
        return (PLAYBACK_SAMPLE[0], PLAYBACK_SAMPLE[1])

    def refresh_site_urls(self, config_path: Path | None = None,
                          *, force: bool = False,
                          current_ok: bool = True) -> dict:
        """跑一次发布页发现，成功后写回 config 并热替换域名。

        手动锁定（``site.manual_override``）时默认跳过——用户明确指定过域名，
        自动流程不该覆盖。``force=True`` 用于 WebUI 上「立即发现」按钮。

        ``current_ok=False`` 表示现有域名已经不可用，此时才值得花二十几秒
        做一轮完整发现；域名还能用时跳过，避免每次同步都白等一轮。

        发现失败一律不改动现有配置：发布页偶尔返回半截内容，拿它覆盖配置
        会让容器在下一轮同步时彻底失去可用域名。
        """
        site = self.config.setdefault('site', {})
        if site.get('manual_override') and not force:
            return {'skipped': True, 'reason': 'manual_override'}
        if not current_ok and not force:
            LOG.info('当前域名不可用，触发自动发现')
        elif not force:
            return {'skipped': True, 'reason': 'current_url_healthy'}

        from .publisher import PUBLISH_JS_URL, discover
        result = discover(site.get('publish_page') or PUBLISH_JS_URL,
                          sample_episode=self._sample_episode())
        if not result.get('ok'):
            LOG.warning('站点域名自动发现失败，保留现有配置: %s', result.get('error'))
            return result

        previous = (site.get('base_url'), list(site.get('backup_urls') or []))
        site['base_url'] = result['base_url']
        site['backup_urls'] = result['backup_urls']
        if previous == (site['base_url'], site['backup_urls']):
            LOG.info('站点域名无变化，仍是 %s', self.client.base_url)
            return result

        self.client.replace_urls(site['base_url'], site['backup_urls'])
        if config_path is not None:
            self._write_config(config_path)
        LOG.warning('站点域名已更新: %s -> %s（可用 %d/%d）',
                    previous[0], site['base_url'],
                    result.get('alive', 0), result.get('probed', 0))
        return result

    def site_reachable(self) -> bool:
        """快速判断当前站点域名还能不能用。

        一次请求、几百毫秒，用来决定要不要花二十秒跑完整的发布页发现。

        关键在于：``get_text`` 走的是带阶梯切换的 ``_request``，主域名挂了它会
        自动换成备用域名。所以只看「请求有没有成功」会得出错误结论——主域名
        明明已经废了，请求照样返回内容，判定就永远是健康，启动时永远跳过自动
        纠正。这里比对请求前后的 ``base_url``：一旦在请求过程中被换掉，就说明
        首选域名本身已经不可用，即便内容取到了也要触发重新发现。
        """
        before = self.client.base_url
        try:
            html = self.client.get_text('/')
        except Exception as exc:  # noqa: BLE001
            LOG.warning('当前站点 %s 不可用: %s', self.client.base_url, exc)
            return False
        if self.client.base_url != before:
            LOG.warning('首选域名 %s 不可用，已自动切到 %s',
                        before, self.client.base_url)
            return False
        return len(html) > 1024

    def _write_config(self, config_path: Path) -> None:
        """原子写回 config.json。

        直接覆盖写会在容器被重启时留下半截 JSON，届时整个服务起不来。
        先写临时文件再 os.replace，保证读到的永远是完整内容。
        """
        import os
        import tempfile
        payload = json.dumps(self.config, ensure_ascii=False, indent=2) + '\n'
        directory = config_path.parent
        directory.mkdir(parents=True, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(dir=str(directory), prefix='.config-', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                handle.write(payload)
            os.replace(temp_path, config_path)
        except Exception:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise

    def discover(self) -> list[tuple[int, dict]]:
        seen: set[int] = set()
        out: list[tuple[int, dict]] = []
        for category in self.config['site']['categories']:
            page = 1
            category_ids: list[int] = []
            known_total: int | None = None
            while page <= self.MAX_CATEGORY_PAGES:
                path = category['path'] if page == 1 else category['path'].rstrip('/') + f'/{page}/'
                try:
                    html = self.client.get_text(path)
                except Exception as exc:
                    # 单页抓取失败不该让整个分类（乃至整轮同步）颗粒无收：
                    # 已经拿到的结果照样入库，下一页继续试。
                    LOG.warning('category=%s page=%d fetch failed, stopping this category: %s',
                                category['name'], page, exc)
                    break
                ids, page_total = parse_category_panel(html)
                if page_total is not None:
                    known_total = page_total
                fresh = [i for i in ids if i not in category_ids]
                category_ids.extend(fresh)
                if not fresh:
                    # Last page reached, or the site ignored our page number
                    # and re-served the same content; stop either way.
                    break
                if known_total is not None and len(category_ids) >= known_total:
                    break
                page += 1
            else:
                LOG.warning('category=%s hit the %d-page cap, results may be incomplete',
                            category['name'], self.MAX_CATEGORY_PAGES)
            LOG.info('category=%s discovered=%d', category['name'], len(category_ids))
            for album_id in category_ids:
                if album_id not in seen:
                    seen.add(album_id)
                    out.append((album_id, category))
        return out

    def _album_dir(self, album, category: dict) -> Path:
        library = sanitize_filename(category['library'])
        row = self.state.album_row(album.id)
        stored = (row['directory'] if row else '') or ''
        if stored:
            stored_path = Path(stored)
            # Prefer the directory recorded in the state DB so a title change
            # on the site does not strand the old folder (and duplicate the
            # album in Emby). Only trust paths that still exist inside the
            # current media root and library.
            try:
                if (stored_path.is_dir() and stored_path.is_relative_to(self.root)
                        and stored_path.parent.name == library):
                    return stored_path
            except OSError:
                pass
        return self.root / library / f'{sanitize_filename(album.title)} [huangguo-{album.id}]'

    def _complete_and_fresh(self, album_id: int) -> bool:
        row = self.state.album_row(album_id)
        if row is None or not row['ended'] or row['episode_count'] < 1:
            return False
        if not self.state.album_is_complete(album_id, row['episode_count']):
            return False
        if not row['last_checked_at']:
            return False
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(row['last_checked_at'])
        except ValueError:
            return False
        return age.total_seconds() < self.recheck_days * 86400

    def _sync_cover(self, album, poster: Path) -> None:
        # 详情页 WebP 是当前可用链路，列表卡片旧直链只作为兜底。
        #
        # 封面失败基本都是单张图的问题（站点 TLS 抖动或该条记录本身封面损坏），
        # 与来源是否可用无关。因此不设全轮熔断，改为对单张图重试。
        if self.image_hosts.webp_disabled:
            LOG.warning('album=%s 跳过封面：图床链路已判定不可用', album.id)
            return
        try:
            detail_url = self.client.cover_url(album.id, self.image_hosts.active)
        except Exception as exc:
            LOG.warning('album=%s cover url via detail failed: %s', album.id, exc)
            detail_url = ''
        for source, url in (('detail', detail_url), ('card', album.cover_url)):
            if not url:
                continue
            if self._write_cover_with_retry(url, poster):
                self.image_hosts.report_success()
                return
            LOG.warning('album=%s cover via %s failed after %d attempts',
                        album.id, source, self.COVER_RETRY)
            if source == 'detail':
                # 详情页链路失败才可能是图床的问题，换下一个主机再试一次。
                if self._retry_cover_on_next_host(album, poster):
                    return
                continue
        self.image_hosts.report_failure()

    def _cache_preview_cover(self, album) -> None:
        """未下载的专辑只把封面存进缓存目录，供 WebUI 列表预览。

        媒体库保持干净：没人订阅的剧不该在 Emby 里生成任何文件。

        优先级：卡片自带的 webp 地址 -> 详情页。列表卡片解析时已经算好 webp
        地址了，先去抓详情页等于每部剧白跑一次 8-12 秒的请求——全量发现时
        这部分就是几百秒。
        """
        poster = self.cover_cache / f'{album.id}.jpg'
        if valid_cover(poster):
            return
        if self.image_hosts.webp_disabled:
            return
        # 卡片上的地址已经是可下载的 webp，直接用它，不必再抓详情页。
        if album.cover_url and self._write_cover_with_retry(album.cover_url, poster):
            self.image_hosts.report_success()
            return
        try:
            url = self.client.cover_url(album.id, self.image_hosts.active)
        except Exception as exc:
            LOG.warning('album=%s preview detail cover skipped: %s', album.id, exc)
            url = ''
        if not url:
            return
        if self._write_cover_with_retry(url, poster):
            self.image_hosts.report_success()
            return
        LOG.warning('album=%s preview cover failed after %d attempts',
                    album.id, self.COVER_RETRY)
        self._retry_cover_on_next_host(album, poster)

    def _retry_cover_on_next_host(self, album, poster: Path) -> bool:
        """某张图在重试耗尽后失败时，记一次图床失败并换主机重试一次。

        连续失败达到阈值会切换到下一个图床主机，此时这张图不该直接算丢，
        用新主机再试一轮。并行下载下多个线程同时走到这里，切换动作本身在
        ImageHostPool 内部加锁，只会推进一格。

        :return: 换主机后是否成功写入封面
        """
        previous = self.image_hosts.active
        current = self.image_hosts.report_failure()
        if not current or current == previous or self.image_hosts.webp_disabled:
            return False
        LOG.warning('album=%s 换用 %s 重试封面', album.id, current)
        try:
            url = self.client.cover_url(album.id, current)
        except Exception as exc:
            LOG.debug('album=%s 新图床取址失败: %s', album.id, exc)
            return False
        if url and self._write_cover_with_retry(url, poster):
            self.image_hosts.report_success()
            return True
        return False

    def _write_cover_with_retry(self, url: str, poster: Path) -> bool:
        """下载并写入封面，失败时短暂退避后重试。

        站点 TLS 抖动是常态：实测单次成功率只有 75%，重试 3 次可达 95%，
        重试 5 次基本能到 100%。因此单张图必须重试，否则每四张就会丢一张。

        :param url: 封面直链
        :param poster: 封面写入路径
        :return: 是否写入成功；重试耗尽时返回 False
        """
        for attempt in range(1, self.COVER_RETRY + 1):
            try:
                write_cover(self.client.get_bytes(url), poster)
                return True
            except Exception as exc:
                if attempt == self.COVER_RETRY:
                    LOG.warning('cover write failed (final attempt %d): %s', attempt, exc)
                    return False
                time.sleep(self.COVER_RETRY_DELAY)
        return False

    def _recorded_video_path(self, album_id: int, number: int) -> Path | None:
        """Path the episode was actually downloaded to, if it still exists."""
        row = self.state.episode_row(album_id, number)
        if not row or not row['path']:
            return None
        path = Path(row['path'])
        return path if path.exists() else None

    @staticmethod
    def _find_episode_video(season_dir: Path, number: int) -> Path | None:
        """Locate an already-downloaded episode regardless of its title prefix.

        The site occasionally renames a show; the existing files keep the old
        name, so matching on the episode number alone avoids downloading a
        second copy into the same folder.
        """
        pattern = re.compile(rf'\.S01E{number:02d}\.(mp4|mkv|ts)$', re.I)
        try:
            for candidate in season_dir.iterdir():
                if candidate.is_file() and pattern.search(candidate.name):
                    return candidate
        except OSError:
            return None
        return None

    def _fetch_detail(self, album_id: int, category: dict, attempts: int = 4) -> Album | None:
        """抓详情页并解析；站点 TLS 抖动频繁，失败多次才放弃。

        详情页才有的字段：简介（plot）、精确标签（tags）、更新文案。
        列表卡片只有标题/集数/评分/封面，没有简介。
        """
        html = ''
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                html = self.client.get_text(f'/video/{album_id}/')
                break
            except Exception as error:
                last_error = error
                if attempt < attempts - 1:
                    time.sleep(1.5 * (attempt + 1))
        if not html:
            if last_error is not None:
                LOG.warning('album=%s 详情页获取失败: %s', album_id, last_error)
            return None
        try:
            return parse_detail_html(album_id, category['name'], html)
        except Exception as error:
            LOG.warning('album=%s 详情页解析失败: %s', album_id, error)
            return None

    def sync_album(self, album_id: int, category: dict, *,
                   metadata_only: bool = False,
                   max_episodes: int | None = None,
                   force: bool = False,
                   album: Album | None = None) -> dict:
        if album is None:
            detail = self._fetch_detail(album_id, category)
            if detail is None:
                raise RuntimeError(f'album {album_id} 详情页获取失败')
            album = detail
        elif not album.plot and not metadata_only:
            # 订阅追更时传入的是列表卡片，卡片上没有简介字段。要下载的剧
            # 必须写 tvshow.nfo，没有简介 Emby 里就是一片空白——补抓一次详情页，
            # 失败就用卡片信息照常下载（简介可以下次再补，视频不能等）。
            detail = self._fetch_detail(album_id, category, attempts=2)
            if detail is not None:
                # 卡片上的分类是配置目录名，比详情页的泛化名「短剧」准确，保留。
                album = Album(detail.id, album.category or detail.category,
                              detail.title or album.title, detail.plot,
                              detail.year or album.year, detail.tags or album.tags,
                              detail.episode_count or album.episode_count,
                              detail.ended, detail.cover_url or album.cover_url,
                              detail.score or album.score,
                              detail.premiered or album.premiered,
                              detail.language or album.language,
                              detail.content_rating or album.content_rating)
        # 无论分类来源如何，都按专辑的真实分类归桶。挑着下载时传入的是
        # 占位桶，这里必须纠正，否则漫剧会被建进短剧目录。
        category = self._resolve_category(album, category)
        if metadata_only:
            # 只发现：信息进库，媒体库一个文件都不碰。
            # 没下载的剧在 Emby 里就是一堆 0 集的空目录，没有任何意义；
            # WebUI 仍然能看到标题、集数、分类，想看的再点订阅。
            # 分类写配置里的目录名，别写站点的泛化名，否则 WebUI 会多出
            # 「短剧」「漫剧」这种重复分类。
            self.state.upsert_album(album.id, category['name'], album.title,
                                    album.episode_count, album.ended, '')
            self._cache_preview_cover(album)
            return {'album': asdict(album), 'directory': '',
                    'episodes_done': 0, 'metadata_only': True}
        album_dir = self._album_dir(album, category)
        self.state.upsert_album(album.id, category['name'], album.title,
                                album.episode_count, album.ended,
                                str(album_dir))
        season_dir = album_dir / 'Season 01'
        season_dir.mkdir(parents=True, exist_ok=True)
        write_tvshow_nfo(album_dir / 'tvshow.nfo', album)
        poster = album_dir / 'poster.jpg'
        if not valid_cover(poster):
            self._sync_cover(album, poster)
        limit = album.episode_count if max_episodes is None else min(album.episode_count, max_episodes)
        done = 0
        failed_episodes: list[int] = []
        pending = [n for n in range(1, limit + 1) if not self.state.episode_done(album.id, n)]
        if pending and not metadata_only:
            LOG.info('album=%s [%s] 开始同步: 待下载 %d/%d 集', album.id, album.title, len(pending), limit)
        for number in range(1, limit + 1):
            video = season_dir / build_episode_filename(album.title, number)
            ep = Episode(album.id, number, f'S01E{number:02d}', album.plot)
            if metadata_only:
                write_episode_nfo(video.with_suffix('.nfo'), album, ep)
                continue
            if self.state.episode_done(album.id, number):
                # The file was downloaded under an older title, so its name no
                # longer matches the one derived from the current title; keep
                # the sidecar next to the video it actually describes.
                recorded = self._recorded_video_path(album.id, number) or video
                if not recorded.with_suffix('.nfo').exists():
                    write_episode_nfo(recorded.with_suffix('.nfo'), album, ep)
                done += 1
                continue
            # A rename on the site must not trigger a re-download of episodes
            # that are already sitting in this folder under the old name.
            existing = self._find_episode_video(season_dir, number)
            if existing is None:
                write_episode_nfo(video.with_suffix('.nfo'), album, ep)
                if video.exists():
                    existing = video
            if existing is not None:
                try:
                    info = probe_media(existing)
                    if validate_media(info, self.minimum_duration):
                        self.state.mark_episode(album.id, number, str(existing), 'done',
                                                info.get('size', 0))
                        if not existing.with_suffix('.nfo').exists():
                            write_episode_nfo(existing.with_suffix('.nfo'), album, ep)
                        done += 1
                        continue
                except Exception:
                    pass
            if not force:
                failed_at = self.state.episode_failed_at(album.id, number)
                if failed_at:
                    try:
                        age = datetime.now(timezone.utc) - datetime.fromisoformat(failed_at)
                    except ValueError:
                        age = None
                    if age is not None and age.total_seconds() < self.failure_cooldown_hours * 3600:
                        LOG.info('album=%s ep=%s in cooldown, skipping', album.id, number)
                        continue
            LOG.info('album=%s [%s] 第 %d/%d 集 开始下载...', album.id, album.title, number, limit)
            last = None
            succeeded = False
            for attempt in range(1, self.retries + 1):
                try:
                    url, cdn_headers = self.client.play_url(album.id, number)
                    info = download_hls(url, video, self.client.base_url + '/',
                                        self.minimum_duration, timeout=self.episode_timeout,
                                        cdn_headers=cdn_headers)
                    self.state.mark_episode(album.id, number, str(video), 'done',
                                            info.get('size', 0))
                    done += 1
                    succeeded = True
                    size_mb = (info.get('size', 0) or 0) / (1024 * 1024)
                    LOG.info('album=%s [%s] 第 %d/%d 集 下载完成 (时长 %.0f秒, 大小 %.1fMB)',
                             album.id, album.title, number, limit, info.get('duration', 0), size_mb)
                    break
                except Exception as exc:
                    last = exc
                    is_permanent = _is_permanent_failure(exc)
                    LOG.warning('album=%s ep=%s attempt=%s failed=%s',
                                album.id, number, attempt, exc)
                    if is_permanent:
                        LOG.error('album=%s ep=%s permanent failure, skipping retries: %s',
                                  album.id, number, exc)
                        break
                    if attempt < self.retries:
                        time.sleep([5, 15, 30][min(attempt - 1, 2)])
            if not succeeded:
                # Recorded even for permanent failures so the cooldown applies,
                # the WebUI shows the episode as failed, and later syncs do not
                # keep hammering a withdrawn episode.
                self.state.mark_episode(album.id, number, str(video), 'failed')
                failed_episodes.append(number)
                LOG.error('album=%s ep=%s giving up after %s attempt(s): %s',
                          album.id, number, attempt, last)
        if pending and done == limit and not metadata_only:
            LOG.info('album=%s [%s] 全部 %d 集已下载完毕', album.id, album.title, limit)
        result = {'album': asdict(album), 'directory': str(album_dir),
                  'episodes_done': done, 'metadata_only': metadata_only}
        if failed_episodes:
            result['failed_episodes'] = failed_episodes
            LOG.error('album=%s finished with %d failed episodes: %s',
                      album.id, len(failed_episodes), failed_episodes)
        return result

    def _sample_cover_path(self, album_id: int | None = None) -> str:
        """取一张真实封面的相对路径，供图床探测使用。

        优先用指定专辑的详情页；没有的话从分类列表首页拿卡片上的第一张图。
        探测只需要「一个确实存在的封面路径」，不必是特定的某部剧。都拿不到
        时返回空字符串，探测退化为根路径连通性判断。
        """
        if album_id:
            try:
                return cover_paths(self.client.get_text(f'/video/{album_id}/'))[0]
            except Exception as exc:  # noqa: BLE001
                LOG.debug('album=%s 取探测样本失败: %s', album_id, exc)
        categories = self.config.get('site', {}).get('categories') or []
        for category in categories:
            try:
                paths = cover_paths(self.client.get_text(category['path']))
            except Exception as exc:  # noqa: BLE001
                LOG.debug('分类 %s 取探测样本失败: %s', category.get('name'), exc)
                continue
            if paths:
                return paths[0]
        return ''

    def scan(self, *, metadata_only=False, only_id=None,
             max_albums=None, max_episodes=None, subscribed_only=False):
        """扫描并同步。

        metadata_only=True  只发现：抓详情写库、生成 NFO/封面，不下载视频。
        only_id=<id>        只处理这一部（手动挑着下）。
        subscribed_only=True 只下载已订阅的专辑（定时追更），未订阅的仍会更新元数据
                             但不下视频。
        """
        force = bool(only_id)
        # 图床主机在一次任务内锁定：开头探测一次，之后整轮都用它。
        # 逐图探测会让同一批封面在不同域名之间来回跳，失败根本没法复现。
        # 探测必须打真实封面路径：图床白名单里混着源站域名，用根路径探
        # 会把 huangguoai.com 这种取不到图的域名判成可用。
        self.image_hosts.refresh(fetch_cdn_config(self.client),
                                 sample_path=self._sample_cover_path(only_id))
        if only_id:
            # 挑着下载时不能拿第一个分类顶替：漫剧会被建进短剧目录。
            # 先用库里已记录的分类，没有就等详情页解析出真实分类再定。
            bucket = self._category_bucket(only_id)
            if bucket is None:
                bucket = self.config['site']['categories'][0]
            found = [(only_id, bucket)]
            cards: dict[int, Album] = {}
        else:
            # 列表页的卡片已经带齐标题/集数/评分/封面，直接拿来做发现，
            # 不必逐部抓详情页（每部要 8-12 秒，几千部就是几小时）。
            cards = {}
            for category in self.config['site']['categories']:
                try:
                    parsed = scan_category_pages(
                        self.client.get_text, category,
                        max_pages=self.MAX_CATEGORY_PAGES)
                except Exception as exc:
                    LOG.warning('category=%s scan failed: %s', category['name'], exc)
                    continue
                LOG.info('category=%s discovered=%d', category['name'], len(parsed))
                for album in parsed:
                    cards.setdefault(album.id, album)
            found = [(album.id, self._category_for(album)) for album in cards.values()]
        if max_albums:
            found = found[:max_albums]
        results = []
        failures = 0
        skipped_complete = 0
        skipped_known = 0
        for album_id, category in found:
            # 追更是靠「卡片集数 vs 库里集数」判断的，这条只对未订阅的剧生效：
            # 订阅中的剧每轮都要走下去，由 sync_album 内部判断哪些集已下过。
            # 一旦把这条放宽到订阅剧，它们下完第一轮后就再也发现不到新集数。
            if (not force and subscribed_only
                    and not self.state.is_subscribed(album_id)
                    and self._unchanged_known(album_id, cards.get(album_id))):
                skipped_known += 1
                continue
            if not force and self._complete_and_fresh(album_id):
                skipped_complete += 1
                continue
            # 只有订阅中的专辑才自动下载；其余仅更新元数据（发现新剧）。
            # 手动指定 only_id 时一律下载——那是用户明确点了「下载」。
            ep_meta_only = metadata_only
            if not force and subscribed_only and not self.state.is_subscribed(album_id):
                ep_meta_only = True
            try:
                result = self.sync_album(
                    album_id, category, metadata_only=ep_meta_only,
                    max_episodes=max_episodes, force=force,
                    album=cards.get(album_id))
                results.append(result)
                if result.get('failed_episodes'):
                    failures += 1
            except Exception as exc:
                failures += 1
                LOG.exception('sync album %s failed: %s', album_id, exc)
        episodes_done = sum(r.get('episodes_done', 0) for r in results)
        LOG.info('sync finished synced=%d failures=%d skipped=%d unchanged=%d episodes=%d',
                 len(results), failures, skipped_complete, skipped_known, episodes_done)
        return results, failures

    def _resolve_category(self, album: Album, fallback: dict) -> dict:
        """按专辑的真实分类匹配配置里的分类桶。

        站点详情页/卡片上的 cat 是泛化名（「短剧」「漫剧」），配置里用的是
        目录名（「AI成人短剧」「AI成人漫剧」），直接等值比对必然落空，
        进而沿用调用方传入的桶——挑着下载时就可能把漫剧建进短剧目录。
        这里退一步做包含匹配。
        """
        categories = self.config['site']['categories']
        label = (album.category or '').strip()
        if label:
            for category in categories:
                if category['name'] == label:
                    return category
            for category in categories:
                name = category['name']
                if label in name or name in label:
                    return category
        return fallback

    def _category_bucket(self, album_id: int) -> dict | None:
        """取某部专辑在配置里对应的分类桶（优先用库里已记录的分类）。"""
        categories = self.config['site']['categories']
        row = self.state.album_row(album_id)
        if row and row['category']:
            for category in categories:
                if category['name'] == row['category']:
                    return category
        return None

    def _category_for(self, album: Album) -> dict:
        for category in self.config['site']['categories']:
            if category['name'] == album.category:
                return category
        return self._resolve_category(album, self.config['site']['categories'][0])

    def _unchanged_known(self, album_id: int, card: Album | None) -> bool:
        """列表页的集数与库里一致时，判定这部剧本轮无需再处理。"""
        if card is None:
            return False
        row = self.state.album_row(album_id)
        if row is None:
            return False
        if not self._cached_cover_ok(album_id):
            # 封面缓存缺失时不能算「无需处理」。否则上一轮因站点 TLS 抖动
            # 丢掉的封面会永久停在缺图状态：集数不变就永远进不了补封面分支。
            return False
        return (int(row['episode_count']) == card.episode_count
                and bool(row['ended']) == card.ended
                and bool(row['title']) == bool(card.title))

    def _cached_cover_ok(self, album_id: int) -> bool:
        """封面缓存里是否已有这部专辑的可用图片。"""
        return valid_cover(self.cover_cache / f'{album_id}.jpg')


def load_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


def run_daemon(config: dict, schedule: str, web_port: int = 8099,
               args_config_path: str = '/config/config.json') -> int:
    from .web.app import (create_app, mark_sync_finished, release_sync,
                          set_shared_state, try_acquire_sync)
    from .web.log_handler import LogBuffer
    import uvicorn

    log_buf = LogBuffer()
    formatter = logging.Formatter('%(asctime)s %(levelname)s %(message)s')
    log_buf.setFormatter(formatter)
    root_logger = logging.getLogger('HGXZ')
    root_logger.addHandler(log_buf)

    log_dir_str = config.get('log', {}).get('directory', '')
    if log_dir_str:
        log_dir = Path(log_dir_str)
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.TimedRotatingFileHandler(
            log_dir / 'hgxz.log', when='midnight', backupCount=30,
            encoding='utf-8')
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)

    archiver = Archiver(config)
    archiver_ref = [archiver]
    set_shared_state(archiver.state, log_buf, archiver_ref)

    # 启动时先对齐一次站点域名：现有配置里的主域名可能早就被墙了，
    # 此时直接跑同步会连首页都抓不到。
    config_path = Path(args_config_path)
    if config.get('site', {}).get('auto_discover', True):
        try:
            archiver.refresh_site_urls(config_path,
                                       current_ok=archiver.site_reachable())
        except Exception as exc:  # noqa: BLE001 - 发现失败不该拦住启动
            LOG.warning('启动时站点域名发现失败，沿用配置值: %s', exc)

    from .web.app import _sync_status

    try:
        hour, minute = (int(part) for part in schedule.split(':'))
    except ValueError:
        LOG.error('invalid --schedule %r, expected HH:MM', schedule)
        return 1

    def sync_loop():
        while True:
            # Manual syncs (WebUI) and this loop must never run concurrently:
            # they would download the same episode into the same .part file.
            if not try_acquire_sync():
                LOG.warning('scheduled sync skipped: another sync is already running')
            else:
                try:
                    # 每轮同步前先对齐站点域名：上一轮到现在可能已经换了域名，
                    # 直接扫会用被墙的域名空转一整轮。
                    if archiver.config.get('site', {}).get('auto_discover', True):
                        try:
                            # 先花几百毫秒探一下当前域名；还能用就不做完整发现，
                            # 否则每天同步前都要空等二十几秒。
                            archiver.refresh_site_urls(
                                Path(args_config_path),
                                current_ok=archiver.site_reachable())
                        except Exception as exc:  # noqa: BLE001
                            LOG.warning('同步前域名发现失败，沿用当前值: %s', exc)
                    # 定时任务只下载订阅中的专辑，未订阅的仅更新元数据，
                    # 这样每天都能发现新剧而不会把硬盘塞满。
                    archiver.scan(subscribed_only=True)
                    mark_sync_finished()
                except Exception as exc:
                    _sync_status['last_error'] = str(exc)
                    LOG.exception('sync failed')
                finally:
                    release_sync()

            now = datetime.now()
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            wait_seconds = (target - now).total_seconds()
            LOG.info('next sync at %s (%.0f seconds from now)',
                     target.strftime('%Y-%m-%d %H:%M:%S'), wait_seconds)
            deadline = time.monotonic() + wait_seconds
            while time.monotonic() < deadline:
                time.sleep(30)

    sync_thread = threading.Thread(target=sync_loop, daemon=True, name='sync-daemon')
    sync_thread.start()

    LOG.info('WebUI starting on port %s', web_port)
    app = create_app()
    uvicorn.run(app, host='0.0.0.0', port=web_port, log_level='warning')
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog='HGXZ', description='黄果下载',
                                     epilog=f'{__version__}')
    parser.add_argument('--version', action='version',
                        version=f'HGXZ {__version__}')
    parser.add_argument('--config', default='/config/config.json')
    parser.add_argument('--metadata-only', action='store_true')
    parser.add_argument('--download-all', action='store_true',
                        help='全量下载所有专辑（默认只发现新剧，不下载）')
    parser.add_argument('--only-id', type=int)
    parser.add_argument('--max-albums', type=int)
    parser.add_argument('--max-episodes', type=int)
    parser.add_argument('--rebuild-covers', action='store_true')
    parser.add_argument('--scan-existing', action='store_true',
                        help='扫描媒体目录，将已有视频注册到状态库')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--daemon', action='store_true',
                        default=os.environ.get('DAEMON', '').lower() in ('1', 'true', 'yes'),
                        help='常驻运行：启动后同步一次，之后每天定时同步，同时开启 WebUI')
    parser.add_argument('--schedule', default=os.environ.get('SCHEDULE', '03:30'),
                        help='--daemon 模式下的每日同步时间 HH:MM')
    parser.add_argument('--port', type=int, default=8099,
                        help='WebUI 端口（默认 8099）')
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s %(levelname)s %(message)s')
    umask_val = os.environ.get('UMASK')
    if umask_val:
        try:
            os.umask(int(umask_val, 8))
        except Exception as exc:
            logging.getLogger('HGXZ').warning('failed to set umask=%s: %s', umask_val, exc)
    config = load_config(Path(args.config))

    if args.daemon:
        return run_daemon(config, args.schedule, args.port, args.config)

    if args.scan_existing:
        from .scanner import scan_existing
        state = StateDB(Path(config['state']['database']))
        try:
            result = scan_existing(
                Path(config['download']['root']), state,
                float(config['download'].get('minimum_duration', 3)))
        finally:
            state.close()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.rebuild_covers:
        from .rebuild_covers import rebuild
        site = config['site']
        client = HuangguoClient(
            site['base_url'],
            float(site.get('request_interval', 2)),
            int(site.get('timeout', 30)),
            backup_urls=site.get('backup_urls', []),
        )
        result = rebuild(Path(config['download']['root']), client)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result['failed'] == 0 else 1

    archiver = Archiver(config)
    try:
        # 首次/手动全量扫描默认只发现不入库下载，除非显式 --download-all。
        # 单部用 --only-id，订阅的交给定时任务。
        results, failures = archiver.scan(
            metadata_only=args.metadata_only or not args.download_all,
            only_id=args.only_id,
            max_albums=args.max_albums, max_episodes=args.max_episodes)
    finally:
        archiver.close()
    if args.json:
        print(json.dumps({'results': results, 'failures': failures},
                         ensure_ascii=False, indent=2))
    return 0 if failures == 0 else 2


if __name__ == '__main__':
    raise SystemExit(main())
