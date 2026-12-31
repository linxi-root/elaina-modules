"""频道指令拦截层

在事件进入核心通用分发之前截获频道指令，并按模块独立配置的机器人主人
列表判断权限。群聊与好友聊天的指令不再由本模块接管。

权限判定：
1. 主人使用本模块自己的 owner_ids（机器人主人），按 appid 分组；
   不读取框架 bot.yaml 的 owner_ids，也不读取群黑名单，这些数据对频道无效。
2. 频道身份组（d.member.roles）：角色权限从高到低为
   主人 > 频道主(4) > 管理员(2) > 普通用户。
   接口类 owner_only 指令默认只允许主人执行，频道主、管理员与普通用户
   均无权操作；显式声明 role_ids 时改为只放行声明的身份组，
   声明空集合同样表示只允许主人。

owner_only 指令只有在主人命中时才执行，否则回复 denied_reply。
"""

from __future__ import annotations

import asyncio
import inspect

from core.application import get_app
from core.base.config import cfg as framework_cfg
from core.base.logger import EXTENSION, get_logger, report_error
from core.base.tasks import spawn
from core.message._sender_log import ReplyLogCallback
from .events import AT_MESSAGE_CREATE, CHANNEL_MESSAGE_EVENTS, DIRECT_MESSAGE_CREATE, MESSAGE_CREATE

log = get_logger(EXTENSION, '频道指令')

GROUP_AT_MESSAGE_CREATE = 'GROUP_AT_MESSAGE_CREATE'
GROUP_MESSAGE_CREATE = 'GROUP_MESSAGE_CREATE'
C2C_MESSAGE_CREATE = 'C2C_MESSAGE_CREATE'

CHANNEL_EVENTS = CHANNEL_MESSAGE_EVENTS
COMMAND_EVENTS = CHANNEL_EVENTS

# 场景位掩码，与 core/plugin/_dispatch.py 保持一致
_S_GROUP = 1
_S_DIRECT = 2
_S_CHANNEL = 4

_EVENT_SCENES = {
    AT_MESSAGE_CREATE: _S_CHANNEL,
    MESSAGE_CREATE: _S_CHANNEL,
    DIRECT_MESSAGE_CREATE: _S_CHANNEL | _S_DIRECT,
    GROUP_AT_MESSAGE_CREATE: _S_GROUP,
    GROUP_MESSAGE_CREATE: _S_GROUP,
    C2C_MESSAGE_CREATE: _S_DIRECT,
}

# 这些事件天然带 @，允许省略前缀
_NO_PREFIX_EVENTS = frozenset({AT_MESSAGE_CREATE, DIRECT_MESSAGE_CREATE})
# 公开场景无权限时不回复，避免刷屏
_SILENT_DENIED_EVENTS = frozenset({MESSAGE_CREATE})

COMMAND_DEFAULTS = {
    'enabled': True,
    'prefixes': ['/'],
    'at_without_prefix': True,
    'only_channel_handlers': False,
    'denied_reply': '暂无指令权限',
}

_HANDLER_TIMEOUT = 300
_MAX_PREFIXES = 10


def _as_bool(value, default):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ('1', 'true', 'yes', 'on'):
            return True
        if text in ('0', 'false', 'no', 'off'):
            return False
    return default


def normalize_command_config(raw):
    """规范化指令配置，补齐缺失字段并清理前缀。"""
    source = raw if isinstance(raw, dict) else {}
    enabled = _as_bool(source.get('enabled'), COMMAND_DEFAULTS['enabled'])
    at_without_prefix = _as_bool(source.get('at_without_prefix'), COMMAND_DEFAULTS['at_without_prefix'])
    only_channel_handlers = _as_bool(source.get('only_channel_handlers'), COMMAND_DEFAULTS['only_channel_handlers'])

    raw_prefixes = source.get('prefixes') if 'prefixes' in source else COMMAND_DEFAULTS['prefixes']
    if isinstance(raw_prefixes, str):
        raw_prefixes = [raw_prefixes]
    prefixes = []
    if isinstance(raw_prefixes, (list, tuple)):
        for item in raw_prefixes:
            text = str(item).strip()
            if text and text not in prefixes:
                prefixes.append(text)
    prefixes = prefixes[:_MAX_PREFIXES]

    denied_reply = source.get('denied_reply', COMMAND_DEFAULTS['denied_reply'])
    denied_reply = '' if denied_reply is None else str(denied_reply).strip()

    return {
        'enabled': enabled,
        'prefixes': prefixes,
        'at_without_prefix': at_without_prefix,
        'only_channel_handlers': only_channel_handlers,
        'denied_reply': denied_reply,
    }


def normalize_owners(raw):
    """规范化机器人主人配置，返回 {appid: [user_id]}；* 表示所有机器人共用。

    支持 dict 形式 {appid: [id]} 与列表形式 [{appid: ..., user_ids: [...]}]，
    也接受纯字符串列表表示所有机器人共用。
    """
    owners = {}
    if isinstance(raw, str):
        raw = [raw]
    if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        raw = [{'appid': '*', 'user_ids': raw}]
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            appid = str(item.get('appid') or '*').strip() or '*'
            value = item.get('user_ids')
            if value is None:
                value = item.get('owners')
            if isinstance(value, str):
                value = [value]
            ids = []
            if isinstance(value, (list, tuple, set)):
                for uid in value:
                    text = str(uid).strip()
                    if text and text not in ids:
                        ids.append(text)
            owners.setdefault(appid, [])
            for uid in ids:
                if uid not in owners[appid]:
                    owners[appid].append(uid)
    elif isinstance(raw, dict):
        for key, value in raw.items():
            appid = str(key).strip() or '*'
            if isinstance(value, str):
                value = [value]
            ids = []
            if isinstance(value, (list, tuple, set)):
                for uid in value:
                    text = str(uid).strip()
                    if text and text not in ids:
                        ids.append(text)
            owners.setdefault(appid, [])
            for uid in ids:
                if uid not in owners[appid]:
                    owners[appid].append(uid)
    owners.setdefault('*', [])
    return owners


def owners_to_config(owners):
    """把 {appid: [id]} 转成便于 YAML 渲染的列表形式。"""
    result = []
    for appid, ids in normalize_owners(owners).items():
        result.append({'appid': appid, 'user_ids': list(ids)})
    return result


def owners_for(owners, appid):
    """合并全局主人与该机器人的主人列表。"""
    target = str(appid or '').strip()
    universal = owners.get('*') or []
    specific = owners.get(target) or []
    merged = []
    for item in [*universal, *specific]:
        text = str(item).strip()
        if text and text not in merged:
            merged.append(text)
    return merged


# ==================== 场景判定 ====================


def event_scene(event):
    """返回事件的场景位掩码。"""
    return _EVENT_SCENES.get(getattr(event, 'event_type', ''), 0)


def scene_name(event):
    """返回便于插件判断的场景名: channel / group / direct / unknown。"""
    scene = event_scene(event)
    if scene & _S_GROUP:
        return 'group'
    if scene & _S_CHANNEL:
        return 'channel'
    if scene & _S_DIRECT:
        return 'direct'
    return 'unknown'


def handler_scene(handler):
    """返回 handler 声明的场景位掩码；未声明表示全场景。"""
    if not isinstance(handler, dict):
        return 0
    return (
        (_S_GROUP if handler.get('group_only') else 0)
        | (_S_DIRECT if handler.get('direct_only') else 0)
        | (_S_CHANNEL if handler.get('channel_only') else 0)
    )


# ==================== 身份组放行 ====================
# 频道角色权限从高到低为：主人 > 频道主(4) > 管理员(2) > 普通用户。
# 主人拥有全部权限；接口类 owner_only 指令默认只由主人操作，频道主、
# 管理员与普通用户都没有权限。确需放行某个身份组时，给 handler 显式
# 声明 role_ids；声明空集合（() 或 []）表示仍然只允许主人执行。
_DEFAULT_ALLOWED_ROLE_IDS = frozenset()


def _event_roles(event):
    """读取事件里的身份标识: 频道 d.member.roles 与群聊 author.member_role。"""
    result = set()

    role = str(getattr(event, 'member_role', '') or '').strip()
    if role:
        result.add(role)

    raw = getattr(event, 'raw', None)
    if not isinstance(raw, dict):
        return result

    data = raw.get('d') if isinstance(raw.get('d'), dict) else raw
    member = data.get('member') if isinstance(data.get('member'), dict) else None
    if not member:
        return result

    roles = member.get('roles')
    if not isinstance(roles, (list, tuple, set)):
        return result

    for item in roles:
        text = str(item).strip() if item is not None else ''
        if text:
            result.add(text)
    return result


def _wanted_roles(handler):
    """返回 handler 声明的角色 ID 集合。

    优先级：handler['role_ids'] > handler['func']._role_ids > 默认空集合。
    默认空集合表示 owner_only 指令只允许主人执行；显式声明空集合（() 或 []）
    同样只允许主人。
    """
    roles = handler.get('role_ids')
    if roles is None:
        func = handler.get('func')
        roles = getattr(func, '_role_ids', None)
    if roles is None:
        return _DEFAULT_ALLOWED_ROLE_IDS
    return {
        str(item).strip()
        for item in roles
        if item is not None and str(item).strip()
    }


def _allowed_by_roles(handler, event):
    """非主人是否可以通过身份组执行该 owner_only 指令。"""
    wanted = _wanted_roles(handler)
    if not wanted:
        return False
    return bool(wanted & _event_roles(event))


# ==================== 主人判定 ====================


def _owner_candidates(event):
    """收集事件里可能代表同一用户的所有标识。

    不同机器人、不同事件类型可能把用户 ID 放在 user_id、member_openid、
    union_openid 或原始 author.id 中；任一标识命中机器人主人白名单即可。
    """
    result = []

    def add(value):
        text = '' if value is None else str(value).strip()
        if text and text not in result:
            result.append(text)

    for attr in ('user_id', 'raw_user_id', 'union_openid', 'member_openid', 'user_openid', 'op_member_openid'):
        add(getattr(event, attr, ''))

    raw = getattr(event, 'raw', None)
    if isinstance(raw, dict):
        data = raw.get('d') if isinstance(raw.get('d'), dict) else raw
        for key in ('author', 'member', 'user'):
            item = data.get(key)
            if isinstance(item, dict):
                for field in ('id', 'member_openid', 'union_openid', 'user_openid', 'openid'):
                    add(item.get(field))
        for field in ('author_id', 'user_id', 'member_openid', 'union_openid', 'user_openid', 'openid'):
            add(data.get(field))

    return result


def _is_owner(event, owners):
    """只按本模块的 owner_ids 判断主人，框架 owner_ids 与群黑名单对频道无效。"""
    candidates = _owner_candidates(event)
    if not candidates:
        return False
    allowed = owners_for(owners, getattr(event, 'appid', ''))
    return any(item in allowed for item in candidates)


def _strip_prefix(text, prefixes):
    """去掉最长的命中前缀，返回 (候选匹配文本, 是否命中前缀)。"""
    best = ''
    for prefix in prefixes:
        if prefix and text.startswith(prefix) and len(prefix) > len(best):
            best = prefix
    if not best:
        return _slash_variants(text), False
    stripped = text[len(best):].lstrip()
    return [stripped, text], True


def _slash_variants(text):
    """与核心分发保持一致: 原文与去掉/补上斜杠的写法都参与匹配。"""
    alt = text[1:] if text[:1] == '/' else '/' + text
    return [text, alt] if alt and alt != text else [text]


class ChannelCommandRouter:
    """频道指令拦截与主人权限控制。"""

    __slots__ = ('_adapter',)

    def __init__(self, adapter):
        self._adapter = adapter

    async def handle(self, event):
        """记录频道消息；返回是否命中频道指令或其权限提示。"""
        event_type = getattr(event, 'event_type', '')
        if event_type not in COMMAND_EVENTS:
            return False
        appid = str(getattr(event, 'appid', '') or '')
        app = get_app()
        bot = app.get_bot(appid) if app is not None else None
        if bot is None:
            return False
        await self._record_message(app, bot, event)
        content = str(getattr(event, 'content', '') or '')
        if not content:
            return False

        if getattr(event, 'is_bot', False) and framework_cfg.get_bot_setting(appid, 'non_at_message.ignore_bot_sender', False):
            return False

        config = self._adapter.get_config() or {}
        settings = normalize_command_config(config.get('channel_commands'))
        if not settings['enabled']:
            return False
        if framework_cfg.get_bot_setting(appid, 'maintenance.enabled', False):
            return False

        at_optional = event_type in _NO_PREFIX_EVENTS
        candidates, prefixed = _strip_prefix(content, settings['prefixes'])
        if not prefixed:
            # 频道普通消息允许不带前缀直接匹配指令；@ 消息由 at_without_prefix 控制。
            if event_type != MESSAGE_CREATE and (not at_optional or not settings['at_without_prefix']):
                return False

        plugin_manager = getattr(app, 'plugin_manager', None)
        if plugin_manager is None:
            return False

        owners = normalize_owners(config.get('owner_ids'))
        matched, denied = self._match(plugin_manager, event, candidates, settings, _is_owner(event, owners))
        if not matched and not denied:
            return False

        event._sender = getattr(bot, 'sender', None)

        log.debug(f'[{appid}] 指令拦截[{scene_name(event)}]: {content[:80]}')
        spawn(self._run(matched, denied, event, settings))
        return True

    async def _run(self, matched, denied, event, settings):
        try:
            if matched:
                await self._execute(matched, event)
            if denied:
                await self._reply_denied(event, settings)
        finally:
            event._reply_plugin_name = ''
            event.raw = None
            event.finish_dispatch()

    @staticmethod
    async def _record_message(app, bot, event):
        """模块接管事件后沿用核心的消息日志与用户追踪。"""
        appid = str(getattr(event, 'appid', '') or '')
        for name, args in (
            ('_record_message_event', (bot, event, appid)),
            ('_enqueue_track', (bot, event, appid)),
        ):
            if name == '_enqueue_track' and not event.user_id:
                continue
            func = getattr(app, name, None)
            if not callable(func):
                continue
            try:
                pending = func(*args)
                if inspect.isawaitable(pending):
                    await pending
            except Exception as exc:
                report_error(EXTENSION, '频道指令', exc, context={'appid': appid, 'event_type': event.event_type})

    def _match(self, plugin_manager, event, candidates, settings, is_owner):
        appid = str(getattr(event, 'appid', '') or '')
        event_type = event.event_type
        scene = event_scene(event)
        only_channel = settings['only_channel_handlers']
        matched = []
        denied = False

        for handler in getattr(plugin_manager, '_all_handlers', []) or []:
            if handler.get('fallback'):
                continue

            if handler_scene(handler) & ~scene:
                continue

            event_types = handler.get('event_types')
            if event_types and event_type not in event_types:
                continue
            if not handler.get('channel_only') and (only_channel or not event_types):
                continue
            allowed_bots = handler.get('_allowed_bots')
            if allowed_bots is not None and appid not in allowed_bots:
                continue

            compiled = handler.get('compiled')
            if compiled is None:
                continue
            match = None
            for text in candidates:
                match = compiled.search(text)
                if match is not None:
                    break
            if match is None:
                continue

            if handler.get('owner_only') and not is_owner:
                # 非主人：只有显式声明了 role_ids 且角色命中才放行
                if not _allowed_by_roles(handler, event):
                    denied = True
                    break
            matched.append((handler, match))
            if handler.get('block', False):
                break
        return matched, denied

    async def _execute(self, matched, event):
        loop = asyncio.get_running_loop()
        for handler, match in matched:
            plugin_name = handler.get('_plugin') or handler.get('name') or ''
            event._reply_plugin_name = plugin_name
            event._reply_log_cb = self._reply_log_cb(plugin_name, event)
            func = handler.get('func')
            if not callable(func):
                continue
            try:
                coro = func(event, match) if handler.get('is_coro') else loop.run_in_executor(None, func, event, match)
                async with asyncio.timeout(_HANDLER_TIMEOUT):
                    await coro
            except TimeoutError:
                report_error(
                    EXTENSION,
                    '频道指令',
                    f'指令处理器 [{handler.get("name") or plugin_name}] 超时({_HANDLER_TIMEOUT}s)',
                    context={'appid': event.appid, 'event_type': event.event_type},
                )
            except Exception as exc:
                report_error(
                    EXTENSION,
                    '频道指令',
                    exc,
                    context={'appid': event.appid, 'event_type': event.event_type, 'handler': handler.get('name') or ''},
                )
            finally:
                event._reply_log_cb = None

    def _reply_log_cb(self, plugin_name, event):
        """复用核心的回复日志回调，保证模块接管的指令也能写入消息日志。"""
        app = get_app()
        if app is None:
            return None
        bot = app.get_bot(str(getattr(event, 'appid', '') or ''))
        log_service = getattr(bot, 'log_service', None) if bot is not None else None
        if log_service is None:
            return None
        return ReplyLogCallback(plugin_name, log_service)

    async def _reply_denied(self, event, settings):
        text = settings.get('denied_reply') or ''
        if not text or event.event_type in _SILENT_DENIED_EVENTS:
            return
        try:
            await event.reply(text, msg_type=0)
        except Exception as exc:
            report_error(EXTENSION, '频道指令', exc, context={'appid': event.appid, 'event_type': event.event_type})
