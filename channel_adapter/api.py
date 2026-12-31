"""QQ 频道服务端接口封装

覆盖官方文档「频道管理」下的子频道、成员、身份组与权限、接口授权、
发言管理、内容管理接口。小程序相关接口属于前端 SDK，不在此模块内。
"""

import asyncio
import json
import mimetypes
import os
import re
from collections import OrderedDict
from copy import deepcopy
from time import monotonic
from weakref import WeakValueDictionary

from core.application import get_app
from core.message.response import extract_message_id, extract_reference_id

from .context import current_appid

_PERMISSION_TTL = 60
_PERMISSION_RETRY_DELAY = 5
_PERMISSION_CACHE_LIMIT = 256

try:
    import httpx as _httpx  # noqa: F401
    _HAS_HTTPX = True
except ImportError:
    _HAS_HTTPX = False


class GuildAccessPaused(ValueError):
    def __init__(self, guild_id):
        super().__init__(f'频道 {guild_id} 未授权，已暂停获取数据。机器人重新加入该频道后恢复。')


class ChannelPermissionUnavailable(ValueError):
    """当前机器人在指定频道无法调用该接口。"""


class ChannelAPIError(RuntimeError):
    """频道接口调用失败"""

    def __init__(self, action, data, *, method, endpoint, appid, payload=None):
        self.action = action
        self.raw = data
        self.data = data if isinstance(data, dict) else {'message': str(data)}
        self.code = self.data.get('code', self.data.get('err_code'))
        self.method = method
        self.endpoint = endpoint
        self.appid = appid
        self.payload = payload
        message = self.data.get('message') or self.data.get('msg') or '未知错误'
        parts = [f'{action}失败: {message}', f'{method} {endpoint}']
        if self.code not in (None, ''):
            parts.append(f'code={self.code}')
        if appid:
            parts.append(f'appid={appid}')
        if payload is not None:
            parts.append(f'payload={_json_text(payload)}')
        parts.append(f'response={_json_text(data)}')
        super().__init__(' | '.join(parts))


def _json_text(value):
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = repr(value)
    return text if len(text) <= 1200 else f'{text[:1200]}...'


def _require_id(value, name):
    text = '' if value is None else str(value).strip()
    if not text:
        raise ValueError(f'{name} 不能为空')
    return text


def _optional(value):
    if value is None:
        return None
    return str(value).strip()


_CREATE_CHANNEL_TYPES = frozenset({0, 2, 4})


def _int_field(value, name, *, default=None):
    """把接口数值字段统一转成 int，避免字符串导致平台报参数错误。"""
    if value is None or value == '':
        return default
    if isinstance(value, bool):
        raise TypeError(f'{name} 必须是整数')
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{name} 必须是整数') from exc


def _payload(**fields):
    return {key: value for key, value in fields.items() if value is not None}


def _list_items(raw, *keys):
    """从接口响应中取出列表，兼容直接列表与 {key: [...]} 包装。"""
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        for key in keys:
            value = raw.get(key)
            if isinstance(value, list):
                return value
        data = raw.get('data')
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in keys:
                value = data.get(key)
                if isinstance(value, list):
                    return value
    return []


def _require_payload(payload, message):
    if not payload:
        raise ValueError(message)
    return payload


def _page_limit(limit, *, default=None):
    if limit is None:
        return default
    try:
        value = int(limit)
    except (TypeError, ValueError) as exc:
        raise ValueError('limit 必须是整数') from exc
    if not 1 <= value <= 400:
        raise ValueError('limit 必须在 1-400 之间')
    return value


def _mute_payload(mute_end_timestamp=None, mute_seconds=None):
    payload = _payload(
        mute_end_timestamp=_optional(mute_end_timestamp),
        mute_seconds=_optional(mute_seconds),
    )
    return _require_payload(payload, 'mute_end_timestamp 与 mute_seconds 至少提供一个')


def _permission_payload(add=None, remove=None):
    payload = _payload(
        add=_optional(add),
        remove=_optional(remove),
    )
    return _require_payload(payload, 'add 与 remove 至少提供一个')


def _form_fields(fields):
    """把 multipart 字段序列化为字符串，对象/数组按文档要求转 JSON。"""
    result = {}
    for key, value in fields.items():
        if value is None:
            continue
        if isinstance(value, (dict, list, tuple)):
            result[key] = json.dumps(value, ensure_ascii=False)
        elif isinstance(value, bool):
            result[key] = 'true' if value else 'false'
        else:
            result[key] = str(value)
    return result


def _guess_mime(file_name):
    return mimetypes.guess_type(file_name or '')[0] or 'application/octet-stream'


def _read_image_file(value, file_name=None):
    """返回 (bytes, 文件名)；URL 由调用方单独处理。"""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value), file_name or 'image'
    if hasattr(value, 'read'):
        data = value.read()
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError('file_image 必须返回 bytes')
        name = file_name or os.path.basename(str(getattr(value, 'name', '') or '')) or 'image'
        return bytes(data), name
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError('file_image 不能为空')
        if text.startswith(('http://', 'https://')):
            raise ValueError('URL 图片请使用 image 参数')
        with open(text, 'rb') as fp:
            return fp.read(), file_name or os.path.basename(text)
    raise TypeError('file_image 仅支持 bytes、文件对象或本地路径')


def is_channel_bot(bot):
    """判断注册表中的对象是否为可调用频道接口的 QQ 机器人。

    云湖机器人只挂载了日志视图，没有 QQ 机器人的 sender/token_manager，
    需要与频道能力隔离。
    """
    if bot is None:
        return False
    platform = str(getattr(bot, 'platform', '') or '').strip().lower()
    if platform in ('yunhu', '云湖') or getattr(bot, 'is_yunhu', False):
        return False
    if type(bot).__name__ == '_YunhuLogView':
        return False
    return getattr(bot, 'sender', None) is not None and getattr(bot, 'token_manager', None) is not None


class ChannelAPI:
    """按机器人 appid 调用频道管理接口"""

    __slots__ = ('_adapter', '_channel_guilds', '_permission_cache', '_permission_locks')

    def __init__(self, adapter):
        self._adapter = adapter
        self._channel_guilds = {}
        self._permission_cache = OrderedDict()
        self._permission_locks = WeakValueDictionary()

    def remember_channel(self, appid, channel_id, guild_id):
        if appid and channel_id and guild_id:
            self._channel_guilds[str(appid), str(channel_id)] = str(guild_id)

    async def _check_permission(self, appid, method, parts):
        if len(parts) < 2 or parts[0] not in ('guilds', 'channels'):
            return
        if method == 'GET' and parts[0] == 'guilds' and parts[2:] == ['api_permission']:
            return
        if parts[0] == 'channels':
            gid = self._channel_guilds.get((appid, parts[1]))
            if not gid:
                raise ChannelPermissionUnavailable('无法确认子频道所属频道，已跳过请求')
        else:
            gid = parts[1]
        data = await self._guild_permissions(appid, gid)
        for item in data['apis']:
            if not isinstance(item, dict) or str(item.get('method', '')).upper() != method:
                continue
            template = str(item.get('path', '')).strip('/')
            segments = template.split('/')
            if len(segments) != len(parts) or not all(
                a == b or (a.startswith('{') and a.endswith('}') and bool(b)) for a, b in zip(segments, parts)
            ):
                continue
            if str(item.get('auth_status')) != '1':
                raise ChannelPermissionUnavailable('已跳过（频道未授权此接口）')
            return
        raise ChannelPermissionUnavailable('已跳过（当前机器人的频道权限清单未列出此接口）')

    def _resolve_bot(self, appid=None):
        app = get_app()
        if app is None:
            raise RuntimeError('应用尚未启动，无法调用频道接口')

        target = '' if appid is None else str(appid).strip()
        # 优先级: 显式 appid > 当前事件来源机器人 > 配置 default_appid > 唯一机器人。
        # 这样多机器人时，收到指令的机器人会自动成为接口调用方。
        if not target:
            target = current_appid()
        if not target:
            target = str(self._adapter.get_config('default_appid', '') or '').strip()

        if target:
            bot = app.get_bot(target)
            if bot is None:
                raise RuntimeError(f'机器人未启动: appid={target}')
            if not is_channel_bot(bot):
                raise RuntimeError(f'该机器人不是 QQ 频道机器人: appid={target}')
            return bot

        registry = app.bot_registry
        bots = [bot for bot in (registry.bots.values() if registry is not None else []) if is_channel_bot(bot)]
        if not bots:
            raise RuntimeError('没有已启动的 QQ 频道机器人，无法调用频道接口')
        if len(bots) > 1:
            raise RuntimeError('当前有多个 QQ 频道机器人，请传入 appid 或配置 default_appid')
        return bots[0]

    def resolve_appid(self, appid=None):
        """解析实际使用的机器人 appid"""
        return str(self._resolve_bot(appid).appid)

    async def request(self, method, endpoint, payload=None, *, params=None, appid=None):
        """调用任意频道接口，返回响应 JSON（对象或数组）"""
        verb = str(method or 'GET').strip().upper()
        path = str(endpoint or '').strip()
        if not path:
            raise ValueError('endpoint 不能为空')
        if not path.startswith('/'):
            path = f'/{path}'

        bot = self._resolve_bot(appid)
        parts = path.partition('?')[0].strip('/').split('/')
        await self._check_permission(str(bot.appid), verb, parts)
        kwargs = {}
        if params:
            kwargs['params'] = params
        if payload is not None:
            kwargs['json'] = payload

        ok, data = await bot.sender._request(verb, path, **kwargs)
        if not ok:
            raise ChannelAPIError(
                '频道接口调用',
                data,
                method=verb,
                endpoint=path,
                appid=bot.appid,
                payload=payload,
            )
        if verb == 'POST' and (target := re.fullmatch(r'/(channels|dms)/([^/]+)/messages', path)):
            self._log_message(bot.sender, target[1], target[2], payload, data)
        if verb == 'GET' and parts[0] == 'guilds' and parts[2:] == ['channels']:
            items = data.get('data') if isinstance(data, dict) else data
            for item in items if isinstance(items, list) else ():
                if isinstance(item, dict) and item.get('id'):
                    self._channel_guilds[str(bot.appid), str(item['id'])] = parts[1]
        elif verb == 'GET' and parts[0] == 'channels' and len(parts) == 2 and isinstance(data, dict) and data.get('guild_id'):
            self._channel_guilds[str(bot.appid), parts[1]] = str(data['guild_id'])
        if isinstance(data, (dict, list)):
            return data
        return {'data': data}

    @staticmethod
    def _log_message(sender, kind, target, payload, response, *, upload=False):
        payload = payload if isinstance(payload, dict) else {}
        markdown = payload.get('markdown')
        text = markdown.get('content') if isinstance(markdown, dict) else ''
        text = text or payload.get('content') or ''
        if upload or payload.get('image'):
            text = f'[图片] {text}'.rstrip()
        text = text or ('[embed]' if 'embed' in payload else '[ark]' if 'ark' in payload else '[消息]')
        store_raw = sender._store_raw()
        reference = payload.get('message_reference')
        ref_id = reference.get('message_id') if isinstance(reference, dict) else ''
        sender._emit_log(
            text, target if kind == 'dms' else '', target if kind == 'channels' else '',
            json.dumps(payload, ensure_ascii=False) if store_raw else '',
            plugin_name='频道适配', message_id=extract_message_id(response),
            reference_id=ref_id or extract_reference_id(response),
            context=response if store_raw else '',
        )

    async def _post_channel_form(self, path, payload, file_bytes, file_name, *, appid, action):
        """multipart 发送子频道图片，兼容 httpx 与 aiohttp。"""
        bot = self._resolve_bot(appid)
        await self._check_permission(str(bot.appid), 'POST', path.strip('/').split('/'))
        fields = _form_fields(payload)
        if _HAS_HTTPX:
            files = {'file_image': (file_name, file_bytes, _guess_mime(file_name))}
            ok, data = await bot.sender._request('POST', path, data=fields, files=files)
        else:
            from aiohttp import FormData

            form = FormData()
            for key, value in fields.items():
                form.add_field(key, value)
            form.add_field(
                'file_image',
                file_bytes,
                filename=file_name,
                content_type=_guess_mime(file_name),
            )
            ok, data = await bot.sender._request('POST', path, data=form)
        if not ok:
            raise ChannelAPIError(
                action,
                data,
                method='POST',
                endpoint=path,
                appid=bot.appid,
                payload=fields,
            )
        kind, target, _ = path.strip('/').split('/')
        self._log_message(bot.sender, kind, target, payload, data, upload=True)
        if isinstance(data, (dict, list)):
            return data
        return {'data': data}

    # ==================== 频道与子频道 ====================

    async def fetch_bot_guilds(self, *, before=None, after=None, limit=None, appid=None):
        """获取机器人加入的频道列表"""
        params = _payload(before=_optional(before) or None, after=_optional(after) or None)
        if limit is not None:
            value = int(limit)
            if not 1 <= value <= 100:
                raise ValueError('limit 必须在 1-100 之间')
            params['limit'] = value
        return await self.request('GET', '/users/@me/guilds', params=params, appid=appid)

    async def fetch_all_bot_guilds(self, *, limit=100, max_pages=100, appid=None, trace=None):
        """分页拉取机器人加入的全部频道。

        接口的初始页可能只是整体列表中的一段，只向后翻页会漏掉前面的频道。
        因此在初始页之后同时用 after 向后、用 before 向前翻页，按频道 ID
        去重合并；空页、游标未推进或游标重复时停止。传入 trace 列表可收集
        每页的数量与新增数量，便于核对分页是否多算。
        """
        size = 100 if limit is None else int(limit)
        if not 1 <= size <= 100:
            raise ValueError('limit 必须在 1-100 之间')
        try:
            pages = int(max_pages)
        except (TypeError, ValueError) as exc:
            raise ValueError('max_pages 必须是整数') from exc
        if pages < 1:
            raise ValueError('max_pages 必须大于 0')

        guilds = []
        seen = set()

        def note(direction, count, new_count):
            if trace is not None:
                trace.append({'direction': direction, 'count': count, 'new': new_count})

        def collect(items):
            first = last = None
            new_count = 0
            for item in items:
                if not isinstance(item, dict):
                    continue
                guild_id = _optional(item.get('id') or item.get('guild_id'))
                if not guild_id:
                    continue
                if first is None:
                    first = guild_id
                last = guild_id
                if guild_id in seen:
                    continue
                seen.add(guild_id)
                guilds.append(item)
                new_count += 1
            return first, last, new_count

        raw = await self.fetch_bot_guilds(limit=size, appid=appid)
        items = _list_items(raw, 'guilds')
        if not items:
            note('initial', 0, 0)
            return []
        first_cursor, last_cursor, new_count = collect(items)
        note('initial', len(items), new_count)

        async def walk(direction, cursor):
            visited = {cursor} if cursor else set()
            for _ in range(pages):
                if not cursor:
                    break
                raw_page = await self.fetch_bot_guilds(
                    **{direction: cursor, 'limit': size},
                    appid=appid,
                )
                page_items = _list_items(raw_page, 'guilds')
                if not page_items:
                    break
                page_first, page_last, page_new = collect(page_items)
                note(direction, len(page_items), page_new)
                next_cursor = page_last if direction == 'after' else page_first
                if not next_cursor or next_cursor == cursor or next_cursor in visited:
                    break
                visited.add(next_cursor)
                cursor = next_cursor

        await walk('after', last_cursor)
        await walk('before', first_cursor)
        return guilds

    async def fetch_bot_profile(self, *, appid=None):
        return await self.request('GET', '/users/@me', appid=appid)

    async def fetch_gateway(self, *, appid=None):
        return await self.request('GET', '/gateway', appid=appid)

    async def fetch_shard_gateway(self, *, appid=None):
        return await self.request('GET', '/gateway/bot', appid=appid)

    async def fetch_channel_message(self, channel_id, message_id, *, appid=None):
        cid = _require_id(channel_id, 'channel_id')
        mid = _require_id(message_id, 'message_id')
        return await self.request('GET', f'/channels/{cid}/messages/{mid}', appid=appid)

    @staticmethod
    def _reaction_path(channel_id, message_id, emoji_type, emoji_id):
        cid = _require_id(channel_id, 'channel_id')
        mid = _require_id(message_id, 'message_id')
        kind = _int_field(emoji_type, 'emoji_type')
        if kind not in (1, 2):
            raise ValueError('emoji_type 应为 1（系统表情）或 2（Emoji）')
        eid = _require_id(emoji_id, 'emoji_id')
        return f'/channels/{cid}/messages/{mid}/reactions/{kind}/{eid}'

    async def add_reaction(self, channel_id, message_id, emoji_type, emoji_id, *, appid=None):
        path = self._reaction_path(channel_id, message_id, emoji_type, emoji_id)
        return await self.request('PUT', path, appid=appid)

    async def remove_reaction(self, channel_id, message_id, emoji_type, emoji_id, *, appid=None):
        path = self._reaction_path(channel_id, message_id, emoji_type, emoji_id)
        return await self.request('DELETE', path, appid=appid)

    async def fetch_reaction_users(self, channel_id, message_id, emoji_type, emoji_id, *, cookie=None, limit=None, appid=None):
        path = self._reaction_path(channel_id, message_id, emoji_type, emoji_id)
        params = _payload(cookie=cookie or None)
        if limit is not None:
            if cookie or not 1 <= int(limit) <= 50:
                raise ValueError('limit 仅用于第一页，范围为 1 至 50')
            params['limit'] = int(limit)
        return await self.request('GET', path, params=params, appid=appid)

    async def acknowledge_interaction(self, interaction_id, code=0, *, appid=None):
        iid = _require_id(interaction_id, 'interaction_id')
        code = _int_field(code, 'code')
        if code not in range(6):
            raise ValueError('code 应为 0 至 5')
        return await self.request('PUT', f'/interactions/{iid}', {'code': code}, appid=appid)

    @staticmethod
    def _panel_scope(scope):
        if scope not in ('channel', 'dm'):
            raise ValueError('频道指令面板的 scope 应为 channel 或 dm')
        return scope

    async def fetch_command_panels(self, scope='channel', *, cursor=None, limit=None, appid=None):
        params = _payload(scope=self._panel_scope(scope), cursor=cursor or None)
        if limit is not None:
            if not 1 <= int(limit) <= 50:
                raise ValueError('limit 应为 1 至 50')
            params['limit'] = int(limit)
        return await self.request('GET', '/v2/panels', params=params, appid=appid)

    async def create_command_panel(self, scope, panel, *, appid=None):
        if not isinstance(panel, dict):
            raise ValueError('panel 必须是 JSON 对象')
        data = {'scope': self._panel_scope(scope), 'target_type': 'all', 'panel': panel}
        return await self.request('POST', '/v2/panels', data, appid=appid)

    async def fetch_command_panel(self, panel_id, *, appid=None):
        pid = _require_id(panel_id, 'panel_id')
        return await self.request('GET', f'/v2/panels/{pid}', appid=appid)

    async def update_command_panel(self, panel_id, panel, *, appid=None):
        pid = _require_id(panel_id, 'panel_id')
        if not isinstance(panel, dict):
            raise ValueError('panel 必须是 JSON 对象')
        return await self.request('PUT', f'/v2/panels/{pid}', {'panel': panel}, appid=appid)

    async def delete_command_panel(self, panel_id, *, appid=None):
        pid = _require_id(panel_id, 'panel_id')
        return await self.request('DELETE', f'/v2/panels/{pid}', appid=appid)

    async def fetch_guild(self, guild_id, *, appid=None):
        """获取频道详情"""
        gid = _require_id(guild_id, 'guild_id')
        bot_id = self.resolve_appid(appid)
        generation = self._adapter.check_guild_access(bot_id, gid)
        try:
            return await self.request('GET', f'/guilds/{gid}', appid=bot_id)
        except ChannelAPIError as exc:
            message = exc.data.get('message') or exc.data.get('msg') or ''
            if '频道未授权机器人调用该接口' in str(message):
                self._adapter.pause_guild_access(bot_id, gid, generation)
                raise GuildAccessPaused(gid) from exc
            raise

    async def fetch_guild_channels(self, guild_id, *, appid=None):
        """获取子频道列表"""
        gid = _require_id(guild_id, 'guild_id')
        bot_id = self.resolve_appid(appid)
        self._adapter.check_guild_access(bot_id, gid)
        return await self.request('GET', f'/guilds/{gid}/channels', appid=bot_id)

    async def create_guild_channel(
        self,
        guild_id,
        *,
        name=None,
        channel_type=None,
        sub_type=None,
        position=None,
        parent_id=None,
        private_type=None,
        private_user_ids=None,
        speak_permission=None,
        application_id=None,
        appid=None,
    ):
        """创建子频道；未指定类型时默认创建文字子频道。"""
        gid = _require_id(guild_id, 'guild_id')
        if private_user_ids is not None:
            if not isinstance(private_user_ids, (list, tuple)):
                raise TypeError('private_user_ids 必须是列表')
            private_user_ids = [str(item) for item in private_user_ids]
        channel_type = _int_field(channel_type, 'channel_type', default=0)
        if channel_type not in _CREATE_CHANNEL_TYPES:
            raise ValueError('channel_type 只支持 0（文字）、2（语音）、4（分组）')
        position = _int_field(position, 'position')
        if channel_type == 4 and position is not None and position < 2:
            raise ValueError('分组子频道的 position 至少为 2')
        payload = _require_payload(
            _payload(
                name=name,
                type=channel_type,
                sub_type=_int_field(sub_type, 'sub_type'),
                position=position,
                parent_id=parent_id,
                private_type=_int_field(private_type, 'private_type'),
                private_user_ids=private_user_ids,
                speak_permission=_int_field(speak_permission, 'speak_permission'),
                application_id=application_id,
            ),
            '至少需要提供一个子频道字段',
        )
        return await self.request('POST', f'/guilds/{gid}/channels', payload, appid=appid)

    async def fetch_channel(self, channel_id, *, appid=None):
        """获取子频道详情"""
        cid = _require_id(channel_id, 'channel_id')
        return await self.request('GET', f'/channels/{cid}', appid=appid)

    async def update_channel(
        self,
        channel_id,
        *,
        name=None,
        position=None,
        parent_id=None,
        private_type=None,
        speak_permission=None,
        appid=None,
    ):
        """修改子频道"""
        cid = _require_id(channel_id, 'channel_id')
        payload = _require_payload(
            _payload(
                name=name,
                position=_int_field(position, 'position'),
                parent_id=parent_id,
                private_type=_int_field(private_type, 'private_type'),
                speak_permission=_int_field(speak_permission, 'speak_permission'),
            ),
            '至少需要提供一个要修改的字段',
        )
        return await self.request('PATCH', f'/channels/{cid}', payload, appid=appid)

    async def delete_channel(self, channel_id, *, appid=None):
        """删除子频道"""
        cid = _require_id(channel_id, 'channel_id')
        return await self.request('DELETE', f'/channels/{cid}', appid=appid)

    # ==================== 频道消息与图片 ====================

    async def send_channel_message(self, channel_id, content=None, **fields):
        """发送子频道消息，支持 JSON 和本地图片。"""
        cid = _require_id(channel_id, 'channel_id')
        return await self._send_message(f'/channels/{cid}/messages', content, **fields)

    async def create_dm(self, recipient_id, source_guild_id, *, appid=None):
        """与共同频道内的成员创建频道私信会话。"""
        payload = {
            'recipient_id': _require_id(recipient_id, 'recipient_id'),
            'source_guild_id': _require_id(source_guild_id, 'source_guild_id'),
        }
        return await self.request('POST', '/users/@me/dms', payload, appid=appid)

    async def send_dm(self, guild_id, content=None, **fields):
        """guild_id 使用私信会话返回的频道 ID。"""
        gid = _require_id(guild_id, 'guild_id')
        return await self._send_message(f'/dms/{gid}/messages', content, **fields)

    async def recall_channel_message(self, channel_id, message_id, *, hidetip=False, appid=None):
        cid = _require_id(channel_id, 'channel_id')
        mid = _require_id(message_id, 'message_id')
        return await self.request('DELETE', f'/channels/{cid}/messages/{mid}',
                                  params={'hidetip': 'true' if hidetip else 'false'}, appid=appid)

    async def recall_dm(self, guild_id, message_id, *, hidetip=False, appid=None):
        gid = _require_id(guild_id, 'guild_id')
        mid = _require_id(message_id, 'message_id')
        return await self.request('DELETE', f'/dms/{gid}/messages/{mid}',
                                  params={'hidetip': 'true' if hidetip else 'false'}, appid=appid)

    async def fetch_online_nums(self, channel_id, *, appid=None):
        cid = _require_id(channel_id, 'channel_id')
        return await self.request('GET', f'/channels/{cid}/online_nums', appid=appid)

    async def _send_message(
        self,
        path,
        content=None,
        *,
        embed=None,
        ark=None,
        image=None,
        file_image=None,
        file_name=None,
        message_reference=None,
        msg_id=None,
        event_id=None,
        keyboard=None,
        markdown=None,
        appid=None,
    ):
        """发送子频道消息

        image 传图片 URL，file_image 传 bytes、文件对象或本地路径。
        file_image 走 multipart/form-data，其余字段按 docs 序列化。
        """
        if image is not None and file_image is not None:
            raise ValueError('image 与 file_image 不能同时使用')
        if isinstance(file_image, str) and file_image.strip().startswith(('http://', 'https://')):
            image = file_image
            file_image = None
        if not any((content, embed, ark, markdown, image, file_image)):
            raise ValueError('content、embed、ark、markdown、image、file_image 至少提供一个')

        payload = _payload(
            content=content,
            embed=embed,
            ark=ark,
            image=str(image) if image is not None else None,
            message_reference=message_reference,
            msg_id=msg_id,
            event_id=event_id,
            keyboard=keyboard,
            markdown=markdown,
        )

        if file_image is None:
            return await self.request('POST', path, payload, appid=appid)

        data, name = _read_image_file(file_image, file_name)
        if not data:
            raise ValueError('file_image 不能为空')
        return await self._post_channel_form(
            path,
            payload,
            data,
            name,
            appid=appid,
            action='发送子频道图片',
        )

    async def send_channel_image(
        self,
        channel_id,
        image,
        content='',
        *,
        msg_id=None,
        event_id=None,
        file_name=None,
        appid=None,
    ):
        """发送子频道图片；URL 直接传给 image，本地数据走 multipart。"""
        cid = _require_id(channel_id, 'channel_id')
        if isinstance(image, str) and image.strip().startswith(('http://', 'https://')):
            return await self.send_channel_message(
                cid,
                content,
                image=image.strip(),
                msg_id=msg_id,
                event_id=event_id,
                appid=appid,
            )
        return await self.send_channel_message(
            cid,
            content,
            file_image=image,
            file_name=file_name,
            msg_id=msg_id,
            event_id=event_id,
            appid=appid,
        )

    # ==================== 频道成员 ====================

    async def fetch_guild_members(self, guild_id, *, after='0', limit=None, appid=None):
        """获取频道成员列表"""
        gid = _require_id(guild_id, 'guild_id')
        params = {'after': _optional(after) or '0'}
        size = _page_limit(limit)
        if size is not None:
            params['limit'] = size
        return await self.request('GET', f'/guilds/{gid}/members', params=params, appid=appid)

    async def fetch_role_members(self, guild_id, role_id, *, start_index='0', limit=None, appid=None):
        """获取频道身份组成员列表"""
        gid = _require_id(guild_id, 'guild_id')
        rid = _require_id(role_id, 'role_id')
        params = {'start_index': _optional(start_index) or '0'}
        size = _page_limit(limit)
        if size is not None:
            params['limit'] = size
        return await self.request('GET', f'/guilds/{gid}/roles/{rid}/members', params=params, appid=appid)

    async def fetch_guild_member(self, guild_id, user_id, *, appid=None):
        """获取频道成员详情"""
        gid = _require_id(guild_id, 'guild_id')
        uid = _require_id(user_id, 'user_id')
        return await self.request('GET', f'/guilds/{gid}/members/{uid}', appid=appid)

    async def delete_guild_member(
        self,
        guild_id,
        user_id,
        *,
        add_blacklist=None,
        delete_history_msg_days=None,
        appid=None,
    ):
        """删除频道成员"""
        gid = _require_id(guild_id, 'guild_id')
        uid = _require_id(user_id, 'user_id')
        if delete_history_msg_days is not None:
            days = int(delete_history_msg_days)
            if days not in (-1, 0, 3, 7, 15, 30):
                raise ValueError('delete_history_msg_days 仅支持 -1、0、3、7、15、30')
            delete_history_msg_days = days
        payload = _payload(
            add_blacklist=add_blacklist,
            delete_history_msg_days=delete_history_msg_days,
        )
        return await self.request(
            'DELETE',
            f'/guilds/{gid}/members/{uid}',
            payload or None,
            appid=appid,
        )

    # ==================== 身份组 ====================

    async def fetch_guild_roles(self, guild_id, *, appid=None):
        """获取频道身份组列表"""
        gid = _require_id(guild_id, 'guild_id')
        return await self.request('GET', f'/guilds/{gid}/roles', appid=appid)

    async def create_guild_role(self, guild_id, *, name=None, color=None, hoist=None, appid=None):
        """创建频道身份组"""
        gid = _require_id(guild_id, 'guild_id')
        payload = _require_payload(
            _payload(name=name, color=color, hoist=hoist),
            '至少需要提供一个身份组字段',
        )
        return await self.request('POST', f'/guilds/{gid}/roles', payload, appid=appid)

    async def update_guild_role(
        self,
        guild_id,
        role_id,
        *,
        name=None,
        color=None,
        hoist=None,
        appid=None,
    ):
        """修改频道身份组"""
        gid = _require_id(guild_id, 'guild_id')
        rid = _require_id(role_id, 'role_id')
        payload = _require_payload(
            _payload(name=name, color=color, hoist=hoist),
            '至少需要提供一个要修改的字段',
        )
        return await self.request('PATCH', f'/guilds/{gid}/roles/{rid}', payload, appid=appid)

    async def delete_guild_role(self, guild_id, role_id, *, appid=None):
        """删除频道身份组"""
        gid = _require_id(guild_id, 'guild_id')
        rid = _require_id(role_id, 'role_id')
        return await self.request('DELETE', f'/guilds/{gid}/roles/{rid}', appid=appid)

    async def add_guild_member_role(
        self,
        guild_id,
        user_id,
        role_id,
        *,
        channel_id=None,
        appid=None,
    ):
        """创建频道身份组成员"""
        gid = _require_id(guild_id, 'guild_id')
        uid = _require_id(user_id, 'user_id')
        rid = _require_id(role_id, 'role_id')
        payload = {}
        if channel_id is not None:
            payload['channel'] = {'id': _require_id(channel_id, 'channel_id')}
        return await self.request(
            'PUT',
            f'/guilds/{gid}/members/{uid}/roles/{rid}',
            payload,
            appid=appid,
        )

    async def remove_guild_member_role(
        self,
        guild_id,
        user_id,
        role_id,
        *,
        channel_id=None,
        appid=None,
    ):
        """删除频道身份组成员"""
        gid = _require_id(guild_id, 'guild_id')
        uid = _require_id(user_id, 'user_id')
        rid = _require_id(role_id, 'role_id')
        payload = {}
        if channel_id is not None:
            payload['channel'] = {'id': _require_id(channel_id, 'channel_id')}
        return await self.request(
            'DELETE',
            f'/guilds/{gid}/members/{uid}/roles/{rid}',
            payload or None,
            appid=appid,
        )

    # ==================== 子频道权限 ====================

    async def fetch_channel_member_permissions(self, channel_id, user_id, *, appid=None):
        """获取子频道用户权限"""
        cid = _require_id(channel_id, 'channel_id')
        uid = _require_id(user_id, 'user_id')
        return await self.request('GET', f'/channels/{cid}/members/{uid}/permissions', appid=appid)

    async def update_channel_member_permissions(
        self,
        channel_id,
        user_id,
        *,
        add=None,
        remove=None,
        appid=None,
    ):
        """修改子频道用户权限"""
        cid = _require_id(channel_id, 'channel_id')
        uid = _require_id(user_id, 'user_id')
        payload = _permission_payload(add, remove)
        return await self.request('PUT', f'/channels/{cid}/members/{uid}/permissions', payload, appid=appid)

    async def fetch_channel_role_permissions(self, channel_id, role_id, *, appid=None):
        """获取子频道身份组权限"""
        cid = _require_id(channel_id, 'channel_id')
        rid = _require_id(role_id, 'role_id')
        return await self.request('GET', f'/channels/{cid}/roles/{rid}/permissions', appid=appid)

    async def update_channel_role_permissions(
        self,
        channel_id,
        role_id,
        *,
        add=None,
        remove=None,
        appid=None,
    ):
        """修改子频道身份组权限"""
        cid = _require_id(channel_id, 'channel_id')
        rid = _require_id(role_id, 'role_id')
        payload = _permission_payload(add, remove)
        return await self.request('PUT', f'/channels/{cid}/roles/{rid}/permissions', payload, appid=appid)

    # ==================== 接口授权 ====================

    async def fetch_bot_api_permissions(self, guild_id, *, appid=None):
        """获取机器人在频道可用权限列表"""
        gid = _require_id(guild_id, 'guild_id')
        return deepcopy(await self._guild_permissions(self.resolve_appid(appid), gid))

    async def _guild_permissions(self, appid, gid):
        generation = self._adapter.check_guild_access(appid, gid)
        key = (appid, gid, generation)
        lock = self._permission_locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._permission_cache.get(key)
            if cached is None or monotonic() >= cached[0]:
                try:
                    data = await self._read_permissions(appid, gid)
                    cached = (monotonic() + _PERMISSION_TTL, data)
                except ChannelPermissionUnavailable as exc:
                    cached = (monotonic() + _PERMISSION_RETRY_DELAY, str(exc))
                self._permission_cache[key] = cached
            self._permission_cache.move_to_end(key)
            if len(self._permission_cache) > _PERMISSION_CACHE_LIMIT:
                self._permission_cache.popitem(last=False)
            if self._adapter.check_guild_access(appid, gid) != generation:
                raise ChannelPermissionUnavailable('频道加入状态已变更，已跳过请求')
            _, data = cached
            if isinstance(data, str):
                raise ChannelPermissionUnavailable(data)
            return data

    async def _read_permissions(self, appid, gid):
        try:
            data = await self.request('GET', f'/guilds/{gid}/api_permission', appid=appid)
        except (ChannelAPIError, TimeoutError) as exc:
            raise ChannelPermissionUnavailable('读取频道接口权限清单失败，已跳过请求') from exc
        if not isinstance(data, dict) or not isinstance(data.get('apis'), list):
            raise ChannelPermissionUnavailable('频道接口权限清单格式异常，已跳过请求')
        return data

    async def create_api_permission_demand(
        self,
        guild_id,
        channel_id,
        path,
        method,
        desc,
        *,
        appid=None,
    ):
        """发送机器人在频道接口权限的授权链接"""
        gid = _require_id(guild_id, 'guild_id')
        payload = {
            'channel_id': _require_id(channel_id, 'channel_id'),
            'api_identify': {
                'path': _require_id(path, 'path'),
                'method': str(method or '').strip().upper(),
            },
            'desc': str(desc or ''),
        }
        if not payload['api_identify']['method']:
            raise ValueError('method 不能为空')
        return await self.request('POST', f'/guilds/{gid}/api_permission/demand', payload, appid=appid)

    # ==================== 发言管理 ====================

    async def fetch_message_setting(self, guild_id, *, appid=None):
        """获取频道消息频率设置详情"""
        gid = _require_id(guild_id, 'guild_id')
        return await self.request('GET', f'/guilds/{gid}/message/setting', appid=appid)

    async def mute_guild(self, guild_id, *, mute_end_timestamp=None, mute_seconds=None, appid=None):
        """频道全员禁言或解除禁言"""
        gid = _require_id(guild_id, 'guild_id')
        payload = _mute_payload(mute_end_timestamp, mute_seconds)
        return await self.request('PATCH', f'/guilds/{gid}/mute', payload, appid=appid)

    async def mute_guild_member(
        self,
        guild_id,
        user_id,
        *,
        mute_end_timestamp=None,
        mute_seconds=None,
        appid=None,
    ):
        """频道指定成员禁言或解除禁言"""
        gid = _require_id(guild_id, 'guild_id')
        uid = _require_id(user_id, 'user_id')
        payload = _mute_payload(mute_end_timestamp, mute_seconds)
        return await self.request('PATCH', f'/guilds/{gid}/members/{uid}/mute', payload, appid=appid)

    async def mute_guild_members(
        self,
        guild_id,
        user_ids,
        *,
        mute_end_timestamp=None,
        mute_seconds=None,
        appid=None,
    ):
        """频道批量成员禁言或解除禁言"""
        gid = _require_id(guild_id, 'guild_id')
        if not isinstance(user_ids, (list, tuple)) or not user_ids:
            raise ValueError('user_ids 必须是非空列表')
        payload = _mute_payload(mute_end_timestamp, mute_seconds)
        payload['user_ids'] = [_require_id(item, 'user_ids') for item in user_ids]
        return await self.request('PATCH', f'/guilds/{gid}/mute', payload, appid=appid)

    # ==================== 精华消息 ====================

    async def fetch_pins(self, channel_id, *, appid=None):
        """获取子频道精华消息"""
        cid = _require_id(channel_id, 'channel_id')
        return await self.request('GET', f'/channels/{cid}/pins', appid=appid)

    async def fetch_pinned_messages(self, channel_id, *, appid=None):
        pins = await self.fetch_pins(channel_id, appid=appid)
        messages = []
        for mid in pins.get('message_ids') or []:
            try:
                raw = await self.fetch_channel_message(channel_id, mid, appid=appid)
                messages.append(raw.get('message', raw))
            except ChannelAPIError as exc:
                messages.append({'message_id': mid, 'code': exc.code, 'errors': exc.data.get('message') or '读取失败'})
        return messages

    async def add_pin(self, channel_id, message_id, *, appid=None):
        """添加精华消息"""
        cid = _require_id(channel_id, 'channel_id')
        mid = _require_id(message_id, 'message_id')
        return await self.request('PUT', f'/channels/{cid}/pins/{mid}', appid=appid)

    async def delete_pin(self, channel_id, message_id='all', *, appid=None):
        """删除精华消息，message_id 设为 all 可删除全部"""
        cid = _require_id(channel_id, 'channel_id')
        mid = _require_id(message_id, 'message_id')
        return await self.request('DELETE', f'/channels/{cid}/pins/{mid}', appid=appid)

    # ==================== 论坛帖子 ====================

    async def fetch_threads(self, channel_id, *, appid=None):
        """获取帖子列表"""
        cid = _require_id(channel_id, 'channel_id')
        return await self.request('GET', f'/channels/{cid}/threads', appid=appid)

    async def fetch_thread(self, channel_id, thread_id, *, appid=None):
        """获取帖子详情"""
        cid = _require_id(channel_id, 'channel_id')
        tid = _require_id(thread_id, 'thread_id')
        return await self.request('GET', f'/channels/{cid}/threads/{tid}', appid=appid)

    async def create_thread(self, channel_id, title, content, *, format=1, appid=None):
        """发表帖子"""
        cid = _require_id(channel_id, 'channel_id')
        value = int(format)
        if value not in (1, 2, 3, 4):
            raise ValueError('format 仅支持 1(文本)、2(HTML)、3(Markdown)、4(JSON)')
        payload = {
            'title': str(title or '').strip(),
            'content': str(content or ''),
            'format': value,
        }
        if not payload['title']:
            raise ValueError('title 不能为空')
        if not payload['content']:
            raise ValueError('content 不能为空')
        return await self.request('PUT', f'/channels/{cid}/threads', payload, appid=appid)

    async def delete_thread(self, channel_id, thread_id, *, appid=None):
        """删除帖子"""
        cid = _require_id(channel_id, 'channel_id')
        tid = _require_id(thread_id, 'thread_id')
        return await self.request('DELETE', f'/channels/{cid}/threads/{tid}', appid=appid)
