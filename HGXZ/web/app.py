from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock

from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from ..state import StateDB
from .log_handler import LogBuffer

LOG = logging.getLogger('HGXZ')

from ..version import __version__

STATIC_DIR = Path(__file__).parent / 'static'

_state_db: StateDB | None = None
_cover_cache_dir: Path | None = None
_log_buffer: LogBuffer | None = None
_archiver_ref: list = []
_sync_status: dict = {'running': False, 'last_sync': None, 'last_error': None}
# 域名发现独立的状态位：它和同步是两件事，不该抢 _sync_status，
# 否则界面会在「正在发现域名」时显示成「正在同步」。
_discovery_status: dict = {'running': False, 'last_run': None,
                           'last_error': None, 'last_result': None}
# 定时同步独占：它扫全站并写库，不该和手动下载抢带宽。
_sync_lock = Lock()
# 手动下载按专辑 id 上锁：不同剧可以并行，同一部剧重复点击仍被挡住，
# 避免两个线程往同一个 .part 文件里写。
_album_locks: dict[int, Lock] = {}
_album_locks_guard = Lock()
_running_albums: set[int] = set()


def try_acquire_sync() -> bool:
    """Claim the single sync slot. False means one is already running."""
    if not _sync_lock.acquire(blocking=False):
        return False
    _sync_status['running'] = True
    _sync_status['last_error'] = None
    return True


def release_sync() -> None:
    _sync_status['running'] = False
    try:
        _sync_lock.release()
    except RuntimeError:
        pass


def try_acquire_album(album_id: int) -> bool:
    """按专辑 id 抢锁。同一部剧已在下载时返回 False。"""
    with _album_locks_guard:
        if album_id in _running_albums:
            return False
        _running_albums.add(album_id)
        _album_locks.setdefault(album_id, Lock())
    _sync_status['running'] = True
    return True


def release_album(album_id: int) -> None:
    with _album_locks_guard:
        _running_albums.discard(album_id)
        if not _running_albums:
            _sync_status['running'] = False


def running_album_ids() -> list[int]:
    with _album_locks_guard:
        return sorted(_running_albums)


def mark_sync_finished() -> None:
    from datetime import datetime
    _sync_status['last_sync'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def set_shared_state(state: StateDB, log_buf: LogBuffer, archiver_holder: list) -> None:
    global _state_db, _log_buffer, _archiver_ref, _cover_cache_dir
    _state_db = state
    _log_buffer = log_buf
    _archiver_ref = archiver_holder
    archiver = archiver_holder[0] if archiver_holder else None
    _cover_cache_dir = getattr(archiver, 'cover_cache', None) if archiver else None


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield


def create_app() -> FastAPI:
    app = FastAPI(title='HGXZ - 黄果下载', lifespan=lifespan)

    app.mount('/static', StaticFiles(directory=str(STATIC_DIR)), name='static')

    @app.get('/', response_class=HTMLResponse)
    async def index():
        return FileResponse(STATIC_DIR / 'index.html')

    @app.get('/api/dashboard')
    async def dashboard():
        if not _state_db:
            return JSONResponse({'error': 'not ready'}, 503)
        stats = _state_db.dashboard_stats()
        stats['sync'] = _sync_status
        return stats

    @app.get('/api/albums')
    async def albums(
        category: str | None = Query(None),
        status: str | None = Query(None),
        search: str | None = Query(None),
        limit: int | None = Query(None, ge=1, le=5000),
        offset: int = Query(0, ge=0),
        sort: str = Query('recent'),
    ):
        """专辑列表。

        支持分页与排序：库里有近两千部剧，之前一次性全返回、前端只展示前
        六条，等于其余全看不见。``limit`` 不传时保持旧行为（全量返回）。
        """
        if not _state_db:
            return JSONResponse({'error': 'not ready'}, 503)
        return _state_db.all_albums(category=category, status=status,
                                    search=search, limit=limit,
                                    offset=offset, sort=sort)

    @app.get('/api/albums/counts')
    async def album_counts(
        category: str | None = Query(None),
        search: str | None = Query(None),
    ):
        """各状态专辑数量，供筛选器直接显示数字。"""
        if not _state_db:
            return JSONResponse({'error': 'not ready'}, 503)
        return _state_db.album_counts(category=category, search=search)

    @app.get('/api/albums/{album_id}')
    async def album_detail(album_id: int):
        if not _state_db:
            return JSONResponse({'error': 'not ready'}, 503)
        result = _state_db.album_with_episodes(album_id)
        if not result:
            return JSONResponse({'error': 'not found'}, 404)
        result.update(_state_db.episode_stats(album_id))
        directory = result.get('directory') or ''
        result['poster_available'] = bool(directory) and (Path(directory) / 'poster.jpg').is_file()
        return result

    @app.get('/api/albums/{album_id}/poster')
    async def album_poster(album_id: int):
        """Serve the poster for the library list.

        已下载的专辑用媒体库里的 poster.jpg；只发现没下载的，回落到
        state 目录下的封面缓存，这样没订阅的剧在列表里也有图。
        """
        if not _state_db:
            return JSONResponse({'error': 'not ready'}, 503)
        row = _state_db.album_row(album_id)
        if not row:
            return JSONResponse({'error': 'not found'}, 404)
        candidates = []
        directory = row['directory'] if row['directory'] else ''
        if directory:
            candidates.append(Path(directory) / 'poster.jpg')
        if _cover_cache_dir:
            candidates.append(_cover_cache_dir / f'{album_id}.jpg')
        for poster in candidates:
            try:
                if poster.is_file() and poster.stat().st_size > 0:
                    return FileResponse(poster, media_type='image/jpeg',
                                        headers={'Cache-Control': 'max-age=3600'})
            except OSError:
                continue
        return JSONResponse({'error': 'not found'}, 404)

    def _start_background(name: str, work):
        """Run a blocking job once, refusing to start while another is active."""
        if not try_acquire_sync():
            return False

        def _run():
            try:
                work()
                mark_sync_finished()
            except Exception as exc:
                _sync_status['last_error'] = str(exc)
                LOG.exception('%s failed: %s', name, exc)
            finally:
                release_sync()

        import threading
        threading.Thread(target=_run, daemon=True, name=name).start()
        return True

    @app.post('/api/sync')
    async def trigger_sync(album_id: int | None = None,
                           all_subscribed: bool = False):
        """手动同步。

        album_id 指定时只下载那一部（挑着下），不同专辑可以并行；
        all_subscribed=True 时只下载订阅中的专辑；
        都不给则全量同步（发现 + 下载全部，原行为），这种走全局独占锁。
        """
        if not _archiver_ref:
            return JSONResponse({'error': 'not ready'}, 503)
        archiver = _archiver_ref[0]

        if album_id is None:
            # 全量/订阅同步会扫全站并写库，保持独占。
            if not _start_background(
                    'manual-sync',
                    lambda: archiver.scan(subscribed_only=all_subscribed)):
                return JSONResponse({'error': '同步正在进行中'}, 409)
            return {'status': 'started', 'album_id': None,
                    'subscribed_only': all_subscribed}

        # 单部下载：只按专辑 id 上锁，不同剧可并行；同一部重复点击被挡住。
        # 不占用全局锁——那个是给全量/定时同步用的，否则并行无从谈起。
        if not _sync_lock.locked() and try_acquire_album(album_id):
            pass
        elif _sync_lock.locked():
            return JSONResponse({'error': '全量同步正在进行中'}, 409)
        else:
            return JSONResponse(
                {'error': f'专辑 {album_id} 正在下载中'}, 409)

        def _run():
            try:
                archiver.scan(only_id=album_id)
                mark_sync_finished()
            except Exception as exc:
                _sync_status['last_error'] = str(exc)
                LOG.exception('album %s download failed: %s', album_id, exc)
            finally:
                release_album(album_id)

        import threading
        threading.Thread(target=_run, daemon=True,
                         name=f'album-{album_id}').start()
        return {'status': 'started', 'album_id': album_id,
                'subscribed_only': False}

    @app.post('/api/albums/{album_id}/subscribe')
    async def set_subscribe(album_id: int, subscribed: bool = True):
        """订阅/取消订阅。订阅中的专辑会被定时任务自动追更下载。"""
        if not _state_db:
            return JSONResponse({'error': 'not ready'}, 503)
        if not _state_db.album_row(album_id):
            return JSONResponse({'error': 'not found'}, 404)
        _state_db.set_subscribed(album_id, subscribed)
        LOG.info('album=%s subscribed=%s', album_id, subscribed)
        return {'album_id': album_id, 'subscribed': bool(subscribed)}

    @app.post('/api/retry-failed')
    async def retry_failed(album_id: int | None = None):
        if not _state_db:
            return JSONResponse({'error': 'not ready'}, 503)
        count = _state_db.reset_failed(album_id)
        return {'reset': count}

    @app.post('/api/scan-existing')
    async def scan_existing_api():
        if not _archiver_ref:
            return JSONResponse({'error': 'not ready'}, 503)
        archiver = _archiver_ref[0]

        def work():
            from ..scanner import scan_existing
            result = scan_existing(archiver.root, archiver.state,
                                   archiver.minimum_duration)
            LOG.info('scan existing result: %s', result)

        if not _start_background('scan-existing', work):
            return JSONResponse({'error': '同步正在进行中'}, 409)
        return {'status': 'started'}

    @app.get('/api/logs')
    async def get_logs(n: int = Query(200, ge=1, le=2000)):
        if not _log_buffer:
            return []
        return _log_buffer.recent(n)

    @app.get('/api/settings')
    async def settings():
        """Read-only runtime settings for the WebUI footer/settings panel."""
        if not _archiver_ref:
            return JSONResponse({'error': 'not ready'}, 503)
        archiver = _archiver_ref[0]
        return {
            'version': __version__,
            'base_url': archiver.client.base_url,
            'base_urls': archiver.client.base_urls,
            'media_root': str(archiver.root),
            'categories': [c['name'] for c in archiver.config['site']['categories']],
            'retries': archiver.retries,
            'minimum_duration': archiver.minimum_duration,
            'recheck_days': archiver.recheck_days,
            'failure_cooldown_hours': archiver.failure_cooldown_hours,
            'episode_timeout': archiver.episode_timeout,
        }

    @app.get('/api/sync-status')
    async def sync_status():
        return _sync_status

    # -- 站点域名管理 ---------------------------------------------------
    @app.get('/api/site/domains')
    async def get_domains():
        """当前域名配置与发现状态。"""
        if not _archiver_ref:
            return JSONResponse({'error': 'not ready'}, 503)
        archiver = _archiver_ref[0]
        site = archiver.config.get('site', {})
        return {
            'base_url': archiver.client.base_url,
            'base_urls': list(archiver.client.base_urls),
            'manual_override': bool(site.get('manual_override')),
            'publish_page': site.get('publish_page', ''),
            'auto_discover': site.get('auto_discover', True),
            'discovery': _discovery_status,
        }

    @app.put('/api/site/domains')
    async def put_domains(payload: dict):
        """手动设置站点域名。

        手动改过就置 manual_override，自动发现不再覆盖；用户在界面上点
        「恢复自动」才会清掉，避免今天手动救急、明天又被自动流程顶回去。
        """
        if not _archiver_ref:
            return JSONResponse({'error': 'not ready'}, 503)
        archiver = _archiver_ref[0]

        base_url = str(payload.get('base_url') or '').strip()
        backups = payload.get('backup_urls') or []
        if not isinstance(backups, list):
            return JSONResponse({'error': 'backup_urls 必须是数组'}, 400)

        def _bad(url: str) -> bool:
            return not url.startswith(('http://', 'https://'))

        if not base_url or _bad(base_url):
            return JSONResponse({'error': 'base_url 必须以 http:// 或 https:// 开头'}, 400)
        for url in backups:
            if not isinstance(url, str) or not url.strip() or _bad(url.strip()):
                return JSONResponse({'error': f'备用域名非法: {url!r}'}, 400)

        manual = bool(payload.get('manual_override', True))
        site = archiver.config.setdefault('site', {})
        previous = site.get('base_url')
        site['base_url'] = base_url.rstrip('/')
        site['backup_urls'] = [u.strip().rstrip('/') for u in backups if u.strip()]
        site['manual_override'] = manual
        try:
            archiver.client.replace_urls(site['base_url'], site['backup_urls'])
            archiver._write_config(Path('/config/config.json'))
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({'error': f'应用失败: {exc}'}, 500)
        LOG.warning('域名已手动修改: %s -> %s（手动锁定=%s）',
                    previous, site['base_url'], manual)
        return {
            'base_url': archiver.client.base_url,
            'base_urls': list(archiver.client.base_urls),
            'manual_override': manual,
        }

    @app.post('/api/site/domains/test')
    async def test_domains(payload: dict | None = None):
        """并发探测一组域名，不修改任何配置。"""
        if not _archiver_ref:
            return JSONResponse({'error': 'not ready'}, 503)
        archiver = _archiver_ref[0]
        body = payload or {}
        urls = body.get('urls')
        if urls is None:
            # 没传就测当前配置里的，方便界面点一下看全貌
            urls = list(archiver.client.base_urls)
        if not isinstance(urls, list):
            return JSONResponse({'error': 'urls 必须是数组'}, 400)
        cleaned = [str(u).strip() for u in urls if str(u).strip()]
        if not cleaned:
            return JSONResponse({'error': 'urls 不能为空'}, 400)
        from ..publisher import probe_sites
        return {'results': probe_sites(cleaned)}

    @app.post('/api/site/domains/discover')
    async def discover_domains():
        """手动触发一次发布页域名同步：抓发布页 → 探测 → 落库。"""
        if not _archiver_ref:
            return JSONResponse({'error': 'not ready'}, 503)
        if _discovery_status.get('running'):
            return JSONResponse({'error': '域名同步正在进行中'}, 409)
        archiver = _archiver_ref[0]

        def work():
            import datetime
            _discovery_status['running'] = True
            _discovery_status['last_error'] = None
            try:
                result = archiver.refresh_site_urls(
                    Path('/config/config.json'), force=True)
                _discovery_status['last_result'] = {
                    'ok': result.get('ok'), 'base_url': result.get('base_url'),
                    'alive': result.get('alive'), 'probed': result.get('probed'),
                    'error': result.get('error'),
                }
                if not result.get('ok'):
                    _discovery_status['last_error'] = result.get('error')
            except Exception as exc:  # noqa: BLE001
                _discovery_status['last_error'] = str(exc)
                LOG.exception('域名发现失败: %s', exc)
            finally:
                _discovery_status['running'] = False
                _discovery_status['last_run'] = datetime.datetime.now().strftime(
                    '%Y-%m-%d %H:%M:%S')

        import threading
        threading.Thread(target=work, daemon=True, name='domain-discover').start()
        return {'status': 'started'}

    @app.websocket('/ws/logs')
    async def ws_logs(websocket: WebSocket):
        if not _log_buffer:
            await websocket.close(code=1011)
            return
        await websocket.accept()
        loop, q = _log_buffer.subscribe()
        # Push whatever is already buffered so a fresh page is not blank until
        # the next log line happens to arrive.
        for entry in _log_buffer.recent(200):
            await websocket.send_json(entry)
        try:
            while True:
                try:
                    entry = await asyncio.wait_for(q.get(), timeout=30.0)
                except asyncio.TimeoutError:
                    # Keepalive: the client reconnects if this ever fails.
                    await websocket.send_json({'level': 'PING', 'message': '',
                                               'timestamp': 0, 'keepalive': True})
                    continue
                await websocket.send_json(entry)
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        except Exception:
            LOG.debug('log websocket closed unexpectedly', exc_info=True)
        finally:
            _log_buffer.unsubscribe(loop, q)

    return app
