"""频道适配模块 Web 面板

注册频道适配模块的配置页面与 /api/ext 路由，用于管理频道指令开关、
前缀、事件日志显示名和机器人主人列表，并合并展示本地快照与接口返回的
频道/子频道数据，同时支持按 ID 实时查询。
"""

from __future__ import annotations

import asyncio
import json
import re
import traceback

from aiohttp import web

from core.application import get_app
from core.base.config import cfg
from core.base.logger import EXTENSION, get_logger, report_error_raw
from core.message.response import raw_response_text
from core.plugin.web_pages import register_page, register_route, unregister_page, unregister_route

from .api import GuildAccessPaused, is_channel_bot
from .commands import normalize_command_config, normalize_owners

log = get_logger(EXTENSION, '频道适配面板')

PAGE_KEY = 'channel-adapter'
_ROUTE_PREFIX = '/api/ext/channel-adapter'
_ROUTES = (
    ('GET', f'{_ROUTE_PREFIX}/config'),
    ('POST', f'{_ROUTE_PREFIX}/config'),
    ('GET', f'{_ROUTE_PREFIX}/guild'),
    ('GET', f'{_ROUTE_PREFIX}/subchannel'),
    ('GET', f'{_ROUTE_PREFIX}/channels'),
)
_LIVE_TIMEOUT = 12
_CHANNEL_LIST_TIMEOUT = 30
_LIVE_GUILDS_TIMEOUT = 30
_LIVE_CONCURRENCY = 6
_MEMBER_PAGE_SIZE = 10


def _running_bots():
    """返回 {appid: 运行时名称}，只包含已启动的 QQ 频道机器人。"""
    running = {}
    app = get_app()
    registry = getattr(app, 'bot_registry', None) if app is not None else None
    if registry is None:
        return running

    raw_bots = getattr(registry, 'bots', None)
    if isinstance(raw_bots, dict):
        iterable = raw_bots.values()
    elif isinstance(raw_bots, (list, tuple, set)):
        iterable = raw_bots
    else:
        iterable = []

    for bot in iterable:
        if not is_channel_bot(bot):
            continue
        appid = str(getattr(bot, 'appid', '') or '').strip()
        if not appid:
            continue
        running[appid] = str(getattr(bot, 'name', '') or appid)
    return running


def _bot_list():
    """合并配置文件与运行中的 QQ 频道机器人，排除云湖机器人。"""
    running = _running_bots()
    bots = []
    seen = set()

    for item in cfg.get_bot_configs() or []:
        if not isinstance(item, dict):
            continue
        platform = str(item.get('platform') or item.get('adapter') or '').strip().lower()
        if platform in ('yunhu', '云湖') or item.get('is_yunhu'):
            continue
        appid = str(item.get('appid') or '').strip()
        if not appid or appid in seen:
            continue
        seen.add(appid)
        name = running.get(appid) or str(item.get('name') or '').strip() or appid
        bots.append({'appid': appid, 'name': name, 'running': appid in running})

    for appid, name in running.items():
        if appid not in seen:
            bots.append({'appid': appid, 'name': name, 'running': True})
    return bots


def _snapshot(adapter):
    config = adapter.get_config() or {}
    return {
        'channel_commands': normalize_command_config(config.get('channel_commands')),
        'owner_ids': normalize_owners(config.get('owner_ids')),
        'snapshots_enabled': config.get('snapshots_enabled', True),
        'log_show_name': bool(config.get('log_show_name', True)),
        'log_show_channel_name': bool(config.get('log_show_channel_name', True)),
    }


def _type_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _text(value):
    return '' if value is None else str(value).strip()


def _brief_error(exc, limit=260):
    text = _text(exc).replace('\n', ' ') or type(exc).__name__
    return text if len(text) <= limit else f'{text[:limit]}...'


def _live_items(raw):
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get('data'), list):
        return raw['data']
    return None


def _live_guild_entry(item, appid):
    if not isinstance(item, dict):
        return None
    guild_id = _text(item.get('id') or item.get('guild_id'))
    if not guild_id:
        return None
    return {
        'guild_id': guild_id,
        'name': _text(item.get('name')) or guild_id,
        'icon': _text(item.get('icon')),
        'appid': appid,
        'appids': [appid] if appid else [],
        'channels_loaded': False,
    }


def _live_channel_entry(item, guild_id, appid):
    if not isinstance(item, dict):
        return None
    channel_id = _text(item.get('id') or item.get('channel_id'))
    if not channel_id:
        return None
    type_value = _type_int(item.get('type'))
    return {
        'channel_id': channel_id,
        'guild_id': _text(item.get('guild_id')) or guild_id,
        'name': _text(item.get('name')) or channel_id,
        'type': type_value if type_value is not None else item.get('type'),
        'type_name': _text(item.get('type_name')),
        'is_text': type_value == 0,
        'appid': appid,
        'source': 'api',
        'duplicate': False,
    }


def _empty_group(guild_id, name, *, source, orphan=False, appid='', channels_loaded=True, icon=''):
    return {
        'guild_id': guild_id,
        'name': name,
        'icon': icon,
        'channels': [],
        'channel_count': 0,
        'text_channel_count': 0,
        'local_channel_count': 0,
        'api_channel_count': 0,
        'duplicate_channel_count': 0,
        'orphan': orphan,
        'source': source,
        'appid': appid,
        'live_channels_loaded': channels_loaded,
    }


async def _fetch_live(adapter, bots):
    """拉取机器人加入的频道与全部子频道，返回可合并的接口数据。"""
    live_guilds = {}
    guilds_loaded = False
    errors = []
    traces = []
    running_first = sorted(bots, key=lambda item: (not item.get('running'), item.get('name') or item.get('appid') or ''))
    for bot in running_first:
        appid = _text(bot.get('appid'))
        name = _text(bot.get('name')) or appid or '未命名机器人'
        trace = []
        try:
            raw = await asyncio.wait_for(
                adapter.api.fetch_all_bot_guilds(appid=appid, trace=trace),
                timeout=_LIVE_GUILDS_TIMEOUT,
            )
        except asyncio.TimeoutError:
            traces.append({'name': name, 'appid': appid, 'pages': trace})
            errors.append(f'{name} 获取频道列表超时，请重试。')
            continue
        except Exception as exc:
            traces.append({'name': name, 'appid': appid, 'pages': trace})
            errors.append(f'{name} 获取加入的频道失败：{_brief_error(exc)}')
            continue
        traces.append({'name': name, 'appid': appid, 'pages': trace})
        items = _live_items(raw)
        if items is None:
            errors.append(f'{name} 返回的频道列表格式异常')
            continue
        guilds_loaded = True
        for item in items:
            entry = _live_guild_entry(item, appid)
            if entry is None:
                continue
            guild_id = entry['guild_id']
            known = live_guilds.get(guild_id)
            if known is None:
                live_guilds[guild_id] = entry
            elif appid and appid not in known['appids']:
                known['appids'].append(appid)

    semaphore = asyncio.Semaphore(_LIVE_CONCURRENCY)

    async def fetch_channels(guild_id, appid, name):
        async with semaphore:
            for attempt in range(2):
                try:
                    raw = await asyncio.wait_for(
                        adapter.api.fetch_guild_channels(guild_id, appid=appid),
                        timeout=_CHANNEL_LIST_TIMEOUT,
                    )
                    break
                except asyncio.TimeoutError:
                    if attempt:
                        return guild_id, None, f'{name} / {guild_id} 获取子频道两次超时，请稍后重试。'
                except GuildAccessPaused as exc:
                    return guild_id, None, f'{name}：{exc}'
                except Exception as exc:
                    return guild_id, None, f'{name} / {guild_id} 获取子频道失败：{_brief_error(exc)}'
        items = _live_items(raw)
        if items is None:
            return guild_id, None, f'{name} / {guild_id} 返回的子频道列表格式异常'
        entries = []
        for item in items:
            entry = _live_channel_entry(item, guild_id, appid)
            if entry is not None:
                entries.append(entry)
        return guild_id, entries, ''

    tasks = [
        fetch_channels(item['guild_id'], item.get('appid') or '', item.get('name') or item['guild_id'])
        for item in live_guilds.values()
    ]
    live_channels = {}
    if tasks:
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                errors.append(f'子频道查询异常：{_brief_error(result)}')
                continue
            guild_id, entries, error = result
            if error:
                errors.append(error)
                continue
            if entries is None:
                continue
            live_guilds[guild_id]['channels_loaded'] = True
            for entry in entries:
                live_channels.setdefault(entry['channel_id'], entry)

    return {
        'guilds': list(live_guilds.values()),
        'guilds_loaded': guilds_loaded,
        'channels': list(live_channels.values()),
        'errors': errors,
        'guild_traces': traces,
    }


def _channel_groups(adapter, live=None):
    """把本地快照与接口返回合并成按频道分组的面板列表，重复子频道只保留一条。"""
    groups = {}
    for item in adapter.list_guild_snapshots():
        guild_id = _text(item.get('guild_id'))
        if not guild_id:
            continue
        groups[guild_id] = _empty_group(
            guild_id,
            _text(item.get('name')) or guild_id,
            source='local',
            icon=_text(item.get('icon')),
        )

    channels = {}
    for item in adapter.list_channel_snapshots():
        channel_id = _text(item.get('channel_id'))
        if not channel_id:
            continue
        type_value = _type_int(item.get('type'))
        channels[channel_id] = {
            'channel_id': channel_id,
            'guild_id': _text(item.get('guild_id')),
            'name': _text(item.get('name')) or channel_id,
            'type': type_value if type_value is not None else item.get('type'),
            'type_name': _text(item.get('type_name')) or adapter.channel_type_name(item),
            'is_text': type_value == 0,
            'appid': '',
            'source': 'local',
            'duplicate': False,
        }

    live = live or {}
    for item in live.get('guilds') or []:
        guild_id = _text(item.get('guild_id'))
        if not guild_id:
            continue
        name = _text(item.get('name')) or guild_id
        group = groups.get(guild_id)
        if group is None:
            groups[guild_id] = _empty_group(
                guild_id,
                name,
                source='api',
                icon=_text(item.get('icon')),
                appid=_text(item.get('appid')),
                channels_loaded=bool(item.get('channels_loaded')),
            )
            continue
        group['source'] = 'both'
        group['icon'] = _text(item.get('icon')) or group['icon']
        group['appid'] = _text(item.get('appid')) or group.get('appid') or ''
        group['live_channels_loaded'] = bool(item.get('channels_loaded'))
        if name and name != guild_id:
            group['name'] = name

    for item in live.get('channels') or []:
        channel_id = _text(item.get('channel_id'))
        if not channel_id:
            continue
        known = channels.get(channel_id)
        if known is None:
            item['source'] = 'api'
            item['duplicate'] = False
            channels[channel_id] = item
            continue
        for key in ('guild_id', 'name', 'type', 'type_name', 'is_text', 'appid'):
            value = item.get(key)
            if value not in (None, ''):
                known[key] = value
        known['source'] = 'both'
        known['duplicate'] = True

    orphan_groups = {}

    def attach_group(guild_id, source):
        group = groups.get(guild_id)
        if group is not None:
            return group
        group = orphan_groups.get(guild_id)
        if group is not None:
            return group
        group = _empty_group(
            guild_id,
            '未归档子频道' if not guild_id else f'未归档频道 {guild_id}',
            source=source,
            orphan=True,
        )
        orphan_groups[guild_id] = group
        return group

    for entry in channels.values():
        group = attach_group(entry.get('guild_id') or '', entry.get('source') or 'local')
        group['channels'].append(entry)

    def _sort_channel(channel):
        sort_type = channel['type'] if isinstance(channel['type'], int) else 999
        return (sort_type, str(channel.get('name') or '').lower(), channel['channel_id'])

    def _finish(groups_map):
        result = []
        for group in groups_map.values():
            group['channels'].sort(key=_sort_channel)
            group['channel_count'] = len(group['channels'])
            group['text_channel_count'] = sum(1 for item in group['channels'] if item.get('is_text'))
            group['local_channel_count'] = sum(
                1 for item in group['channels'] if item.get('source') in ('local', 'both')
            )
            group['api_channel_count'] = sum(
                1 for item in group['channels'] if item.get('source') in ('api', 'both')
            )
            group['duplicate_channel_count'] = sum(1 for item in group['channels'] if item.get('duplicate'))
            result.append(group)
        result.sort(key=lambda item: (str(item.get('name') or '').lower(), item['guild_id']))
        return result

    guilds = _finish(groups)
    orphans = _finish(orphan_groups)
    all_channels = [item for group in guilds + orphans for item in group['channels']]
    total_text = sum(1 for item in all_channels if item.get('is_text'))
    return {
        'guilds': guilds,
        'orphan_groups': orphans,
        'totals': {
            'guild_count': len(guilds),
            'local_guild_count': sum(1 for group in guilds if group.get('source') in ('local', 'both')),
            'api_guild_count': sum(1 for group in guilds if group.get('source') in ('api', 'both')),
            'local_only_guild_count': sum(1 for group in guilds if group.get('source') == 'local'),
            'api_only_guild_count': sum(1 for group in guilds if group.get('source') == 'api'),
            'both_guild_count': sum(1 for group in guilds if group.get('source') == 'both'),
            'orphan_group_count': len(orphans),
            'channel_count': len(all_channels),
            'text_channel_count': total_text,
            'local_channel_count': sum(1 for item in all_channels if item.get('source') in ('local', 'both')),
            'api_channel_count': sum(1 for item in all_channels if item.get('source') in ('api', 'both')),
            'duplicate_channel_count': sum(1 for item in all_channels if item.get('duplicate')),
            'orphan_channel_count': sum(1 for group in orphans for _ in group['channels']),
        },
    }


async def _member_page(adapter, gid, appid, after):
    adapter.check_guild_access(appid, gid)
    data = await asyncio.wait_for(
        adapter.api.fetch_guild_members(gid, after=after, limit=_MEMBER_PAGE_SIZE, appid=appid),
        timeout=_LIVE_TIMEOUT,
    )
    items = _live_items(data)
    if items is None:
        raise ValueError('成员列表格式异常')
    cursor = ''
    if len(items) >= _MEMBER_PAGE_SIZE:
        cursor = _text((items[-1].get('user') or {}).get('id'))
        if not cursor or cursor == after:
            cursor = ''
    return {'raw': raw_response_text(data) or json.dumps(data, ensure_ascii=False), 'next_after': cursor,
            'count': len(items)}


async def _extend_id_query(adapter, result, appid, responses):
    gid = result['guild_id']
    try:
        adapter.check_guild_access(appid, gid)
    except GuildAccessPaused:
        return
    api = adapter.api
    errors = result.setdefault('errors', [])

    async def collect(label, call):
        try:
            data = await asyncio.wait_for(call, timeout=_LIVE_TIMEOUT)
        except Exception as exc:
            errors.append(f'{label}：{_brief_error(exc) or "请求超时"}')
            return None
        responses[label] = raw_response_text(data) or json.dumps(data, ensure_ascii=False)
        return data

    async def members():
        try:
            page = await _member_page(adapter, gid, appid, '0')
        except Exception as exc:
            errors.append(f'成员列表：{_brief_error(exc) or "请求超时"}')
            return
        responses['成员列表'] = page['raw']
        result['members_next_after'] = page['next_after']

    calls = [
        members(),
        collect('身份组列表', api.fetch_guild_roles(gid, appid=appid)),
        collect('接口权限', api.fetch_bot_api_permissions(gid, appid=appid)),
        collect('发言设置', api.fetch_message_setting(gid, appid=appid)),
    ]
    cid = result.get('channel_id')
    if cid:
        kind = str(result['channel'].get('type'))

        async def pins():
            listing = await collect('精华列表', api.fetch_pins(cid, appid=appid))
            for mid in (listing or {}).get('message_ids') or []:
                await collect(f'精华消息 · {mid}', api.fetch_channel_message(cid, mid, appid=appid))

        calls.append(pins())
        if kind == '2':
            calls.append(collect('在线人数', api.fetch_online_nums(cid, appid=appid)))
        elif kind == '10007':
            calls.append(collect('帖子列表', api.fetch_threads(cid, appid=appid)))
    await asyncio.gather(*calls)


def register(ctx, adapter):
    channel_indexes = {}
    loading_indexes = set()

    async def get_config(request):
        return web.json_response({'ok': True, 'config': _snapshot(adapter), 'bots': _bot_list()})

    async def save_config(request):
        try:
            payload = await request.json()
        except Exception as exc:
            log.warning(f'频道适配配置保存：请求内容不是 JSON: {exc}')
            return web.json_response({'ok': False, 'error': '请求内容必须是 JSON'}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({'ok': False, 'error': '请求内容必须是对象'}, status=400)

        values = {}
        delete_snapshots = payload.get('delete_snapshots', False)
        if not isinstance(delete_snapshots, bool) or (delete_snapshots and payload.get('snapshots_enabled') is not False):
            return web.json_response({'ok': False, 'error': '只能在关闭频道快照时确认删除数据'}, status=400)
        if 'snapshots_enabled' in payload:
            if not isinstance(payload['snapshots_enabled'], bool):
                return web.json_response({'ok': False, 'error': '频道快照开关必须是布尔值'}, status=400)
            values['snapshots_enabled'] = payload['snapshots_enabled']
        if 'channel_commands' in payload:
            values['channel_commands'] = payload.get('channel_commands')
        if 'owner_ids' in payload:
            values['owner_ids'] = payload.get('owner_ids')
        elif 'channel_owners' in payload:
            values['owner_ids'] = payload.get('channel_owners')
        if 'log_show_name' in payload:
            values['log_show_name'] = bool(payload.get('log_show_name'))
        if 'log_show_channel_name' in payload:
            values['log_show_channel_name'] = bool(payload.get('log_show_channel_name'))
        if not values:
            return web.json_response({'ok': False, 'error': '没有可保存的字段'}, status=400)

        if 'owner_ids' in values:
            raw_owners = values['owner_ids']
            if raw_owners is not None and not isinstance(raw_owners, (dict, list)):
                return web.json_response(
                    {'ok': False, 'error': 'owner_ids 必须是对象或列表'},
                    status=400,
                )

        try:
            adapter.update_settings(values)
        except ValueError as exc:
            log.warning(f'频道适配配置校验失败: {exc}')
            return web.json_response({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            log.exception('频道适配配置保存失败')
            return web.json_response({'ok': False, 'error': f'保存失败：{exc}'}, status=500)

        warning = ''
        if delete_snapshots:
            try:
                await adapter.delete_saved_snapshots()
            except (OSError, ValueError) as exc:
                warning = f'配置已保存，删除快照失败：{exc}'
        return web.json_response({'ok': True, 'config': _snapshot(adapter), 'warning': warning})

    async def get_guild_info(request, *, subchannel=False):
        key = 'channel_id' if subchannel else 'guild_id'
        identifier = (request.query.get(key) or request.query.get('id') or '').strip()
        bots = _bot_list()
        allowed = {str(bot.get('appid') or '').strip() for bot in bots}
        appid = (request.query.get('appid') or '').strip()
        if appid:
            if appid not in allowed:
                return web.json_response(
                    {'ok': False, 'error': '该机器人不是 QQ 频道机器人，无法用于频道查询'},
                    status=400,
                )
        elif len(bots) == 1:
            appid = str(bots[0].get('appid') or '').strip()
        elif len(bots) > 1:
            return web.json_response({'ok': False, 'error': '请选择用于查询的 QQ 频道机器人'}, status=400)
        else:
            return web.json_response({'ok': False, 'error': '没有可用的 QQ 频道机器人，无法查询频道'}, status=400)
        try:
            if subchannel and request.query.get('load') == '1':
                if appid in loading_indexes:
                    raise ValueError('正在获取该机器人的目录，请稍后重试。')
                loading_indexes.add(appid)
                channel_indexes.pop(appid, None)
                try:
                    live = await _fetch_live(adapter, [{'appid': appid}])
                    missing = [g['name'] for g in live['guilds'] if not g['channels_loaded']]
                    if not live['guilds_loaded'] or missing or live['errors']:
                        reason = '；'.join(live['errors']) or '未读取：' + '、'.join(missing)
                        raise ValueError('目录未完整获取。' + reason)
                    index = {c['channel_id']: c['guild_id'] for c in live['channels']}
                    channel_indexes[appid] = index
                    return web.json_response({'ok': True, 'guild_count': len(live['guilds']), 'channel_count': len(index)})
                finally:
                    loading_indexes.discard(appid)
            if not identifier.isascii() or not identifier.isdecimal():
                raise ValueError('请输入数字子频道 ID。' if subchannel else '请输入数字频道 ID。子频道请使用「子频道查询」。')
            if 'after' in request.query:
                after = request.query['after']
                if subchannel or not after:
                    raise ValueError('请提供有效的频道 ID 和成员分页游标')
                page = await _member_page(adapter, identifier, appid, after)
                return web.json_response({'ok': True, **page})
            raw_responses = {}
            if subchannel:
                index = channel_indexes.get(appid)
                if index is None:
                    raise ValueError('请先获取全部频道的子频道列表。')
                if identifier not in index:
                    raise ValueError('当前机器人的目录中没有这个子频道 ID，可重新获取目录后再查。')
                adapter.check_guild_access(appid, index[identifier])
                result = await adapter.probe_channel(identifier, appid=appid, raw_responses=raw_responses)
            else:
                guilds = await adapter.api.fetch_all_bot_guilds(appid=appid)
                if not any(_text(g.get('id') or g.get('guild_id')) == identifier for g in guilds):
                    raise ValueError('该 ID 不在当前机器人的频道列表中。子频道请使用「子频道查询」。')
                if 'member_id' in request.query:
                    member_id = request.query['member_id'].strip()
                    if not re.fullmatch(r'[A-Za-z0-9_-]+', member_id):
                        raise ValueError('请输入有效的频道成员 ID。')
                    adapter.check_guild_access(appid, identifier)
                    member = await asyncio.wait_for(
                        adapter.api.fetch_guild_member(identifier, member_id, appid=appid), timeout=_LIVE_TIMEOUT,
                    )
                    raw_responses['成员详情'] = raw_response_text(member) or json.dumps(member, ensure_ascii=False)
                    errors = []
                    try:
                        roles = await asyncio.wait_for(adapter.api.fetch_guild_roles(identifier, appid=appid), timeout=_LIVE_TIMEOUT)
                        raw_responses['身份组列表'] = raw_response_text(roles) or json.dumps(roles, ensure_ascii=False)
                    except Exception as exc:
                        errors.append(f'读取身份组名称失败：{_brief_error(exc)}')
                    return web.json_response({'ok': True, 'guild_id': identifier, 'errors': errors,
                                              'raw_responses': raw_responses})
                try:
                    result = await adapter.probe_guild(identifier, appid=appid, raw_responses=raw_responses)
                except RuntimeError as exc:
                    result = {'guild_id': identifier, 'errors': [str(exc)]}
            await _extend_id_query(adapter, result, appid, raw_responses)
        except ValueError as exc:
            return web.json_response({'ok': False, 'error': str(exc)})
        except Exception as exc:
            log.warning(f'频道信息查询失败 [{identifier}]: {exc}')
            report_error_raw(
                EXTENSION,
                '频道适配面板',
                content=f'频道信息查询失败 [{identifier}]: {exc}',
                tb=''.join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
                context={
                    'identifier': identifier,
                    'appid': appid,
                    'query': dict(request.query),
                },
                appid=appid,
            )
            return web.json_response({'ok': False, 'error': str(exc)})
        return web.json_response({'ok': True, **result, 'raw_responses': raw_responses})

    async def get_subchannel_info(request):
        return await get_guild_info(request, subchannel=True)

    async def get_channel_list(request):
        with_live = _text(request.query.get('live', '1')).lower() not in ('0', 'false', 'off', 'no')
        appid = _text(request.query.get('appid'))
        if not appid:
            return web.json_response(
                {'ok': False, 'error': '请选择用于查询频道列表的 QQ 频道机器人'},
                status=400,
            )
        bots = _bot_list()
        allowed = {_text(bot.get('appid')) for bot in bots}
        if appid not in allowed:
            return web.json_response(
                {'ok': False, 'error': '该机器人不是 QQ 频道机器人，无法查询频道列表'},
                status=400,
            )
        selected = [bot for bot in bots if _text(bot.get('appid')) == appid]

        live = None
        errors = []
        if with_live:
            if selected:
                live = await _fetch_live(adapter, selected)
                errors.extend(live.get('errors') or [])
            else:
                errors.append('没有可用的 QQ 频道机器人，仅显示本地快照')

        data = _channel_groups(adapter, live)
        data['live'] = {
            'requested': with_live,
            'guilds_loaded': bool((live or {}).get('guilds_loaded')),
            'bots': selected,
            'errors': errors,
            'guild_count': len((live or {}).get('guilds') or []),
            'channel_count': len((live or {}).get('channels') or []),
            'guild_traces': (live or {}).get('guild_traces') or [],
        }
        return web.json_response({'ok': True, **data})

    register_route('GET', f'{_ROUTE_PREFIX}/config', get_config)
    register_route('POST', f'{_ROUTE_PREFIX}/config', save_config)
    register_route('GET', f'{_ROUTE_PREFIX}/guild', get_guild_info)
    register_route('GET', f'{_ROUTE_PREFIX}/subchannel', get_subchannel_info)
    register_route('GET', f'{_ROUTE_PREFIX}/channels', get_channel_list)

    register_page(
        key=PAGE_KEY,
        label='频道适配',
        source='module',
        source_name='channel_adapter',
        html_file=ctx.get_resource_path('assets/panel.html'),
        icon='chatbubbles',
    )


def unregister():
    unregister_page(PAGE_KEY)
    for method, path in _ROUTES:
        unregister_route(method, path)
