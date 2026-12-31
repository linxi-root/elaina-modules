"""可选模块: QQ 频道事件适配

框架核心已处理频道消息收发。本模块补齐 GUILDS / GUILD_MEMBERS 等
intent 下的频道生命周期事件，并把事件按显式 event_types 分发给插件。
同时覆盖机器人频道列表、频道详情、子频道、成员、身份组与权限、接口授权、
禁言、精华消息、论坛帖子与子频道图片等服务端接口。
模块的指令拦截层只接管 QQ 频道指令，群聊与好友聊天的指令仍由框架核心处理。

启用模块后，频道事件会填充 Event 的 guild_id / channel_id / user_id /
content 等字段，插件可通过 event_types 显式订阅，例如:

    @handler(r'.*', event_types=['GUILD_CREATE'])
    async def on_guild_create(event, match):
        ...

接收成员事件需要在 bot.yaml 打开:
    websocket:
      subscribe_channel_events: true

私域机器人会额外订阅 GUILD_MESSAGES / FORUMS_EVENT；公域论坛
OPEN_FORUM_EVENT 可在配置中开启。
网关拒绝未授权 intent 时按组自动回退，无需手动区分公域/私域。
"""

__module_meta__ = {
    'name': '频道事件适配',
    'description': 'QQ 频道全量管理接口与事件适配：子频道、成员、身份组、权限、发言、精华、论坛、审核与图片',
    'version': '1.0.0',
    'author': '独奕',
    'github': 'https://github.com/linxi-root/elaina-modules',
}


import asyncio
import inspect
import json
import os
import re

from core.application import get_app
from core.base.logger import EXTENSION, get_logger, report_error
from core.base.tasks import spawn
from core.message.response import raw_response_text

from .api import ChannelAPI, GuildAccessPaused
from .commands import COMMAND_EVENTS, ChannelCommandRouter, _is_owner, normalize_command_config, normalize_owners, owners_to_config, scene_name
from .context import appid_context, current_appid
from .events import (
    AT_MESSAGE_CREATE, AUDIO_EVENTS, AUDIT_EVENTS, CHANNEL_CREATE, CHANNEL_DELETE, CHANNEL_UPDATE,
    CHANNEL_LIFECYCLE_EVENTS, DIRECT_MESSAGE_CREATE, DIRECT_MESSAGE_DELETE, FORUM_AUDIT_EVENTS, FORUM_POST_EVENTS,
    FORUM_PUBLISH_AUDIT_RESULT, FORUM_REPLY_EVENTS, FORUM_THREAD_EVENTS, GUILD_CREATE,
    GUILD_DELETE, GUILD_MEMBER_ADD, GUILD_MEMBER_REMOVE, GUILD_MEMBER_UPDATE, GUILD_UPDATE,
    MESSAGE_AUDIT_PASS, MESSAGE_AUDIT_REJECT, MESSAGE_CREATE, MESSAGE_DELETE,
    MESSAGE_REACTION_ADD, MESSAGE_REACTION_REMOVE, PUBLIC_MESSAGE_DELETE,
)

log = get_logger(EXTENSION, '频道适配')

CHANNEL_EVENTS = CHANNEL_LIFECYCLE_EVENTS

GUILD_UPSERT_EVENTS = frozenset({GUILD_CREATE, GUILD_UPDATE})
CHANNEL_UPSERT_EVENTS = frozenset({CHANNEL_CREATE, CHANNEL_UPDATE})
GUILD_MEMBER_EVENTS = frozenset({GUILD_MEMBER_ADD, GUILD_MEMBER_UPDATE, GUILD_MEMBER_REMOVE})
MESSAGE_DELETE_EVENTS = frozenset({MESSAGE_DELETE, PUBLIC_MESSAGE_DELETE, DIRECT_MESSAGE_DELETE})
REACTION_EVENTS = frozenset({MESSAGE_REACTION_ADD, MESSAGE_REACTION_REMOVE})

_GUILD_KEYS = (
    'name',
    'icon',
    'owner_id',
    'member_count',
    'max_members',
    'description',
)

_CHANNEL_KEYS = (
    'guild_id',
    'name',
    'type',
    'sub_type',
    'position',
    'owner_id',
    'parent_id',
    'private_type',
    'speak_permission',
    'application_id',
)

_EVENT_TIMEOUT = 10
_CONFIG_ORDER = (
    'dispatch_to_plugins',
    'snapshots_enabled',
    'persist_snapshots',
    'enhance_channel_mentions',
    'default_appid',
    'auto_private_intents',
    'subscribe_open_forum_events',
    'subscribe_audio_live_events',
    'log_show_name',
    'log_show_channel_name',
    'channel_commands',
    'owner_ids',
)
_CONFIG_COMMENTS = {
    'subscribe_audio_live_events': '订阅音视频和直播子频道成员进出事件，未授权时回退',
    'dispatch_to_plugins': '是否把频道事件分发给显式声明 event_types 的插件',
    'snapshots_enabled': '是否使用并更新频道与子频道快照',
    'persist_snapshots': '是否把频道/子频道快照写入 data/snapshots.json',
    'enhance_channel_mentions': '是否补齐频道消息的 mentions/is_at_self 字段',
    'default_appid': '频道接口兜底 appid；留空时优先使用当前事件机器人，事件之外仅在单机器人时自动选择',
    'auto_private_intents': '频道事件开启时是否尝试私域 GUILD_MESSAGES/FORUMS_EVENT，未授权自动回退',
    'subscribe_open_forum_events': '是否尝试公域论坛 OPEN_FORUM_EVENT intent，未授权自动回退',
    'log_show_name': '频道事件日志显示成员名称；关闭后仅显示成员 ID',
    'log_show_channel_name': '频道事件日志显示频道/子频道名称；关闭后仅显示 ID',
    'channel_commands': {
        '__desc__': '频道指令拦截设置；仅作用于 QQ 频道消息',
        'enabled': '是否启用频道指令拦截',
        'prefixes': '指令前缀列表，可配置多个',
        'at_without_prefix': '频道 @机器人 时是否允许省略前缀；频道普通消息始终允许省略前缀',
        'only_channel_handlers': '仅匹配 channel_only 指令；关闭时也匹配显式订阅当前频道消息事件的指令',
        'denied_reply': '无权限时的回复内容；留空则不回复',
    },
    'owner_ids': '机器人主人列表，按 appid 分组；* 表示所有机器人共用；仅本模块使用，不读取框架 owner_ids 与群黑名单',
}
_EVENT_LABELS = {
    **AUDIO_EVENTS,
    GUILD_CREATE: '加入频道',
    GUILD_UPDATE: '频道更新',
    GUILD_DELETE: '离开频道',
    CHANNEL_CREATE: '子频道创建',
    CHANNEL_UPDATE: '子频道更新',
    CHANNEL_DELETE: '子频道删除',
    GUILD_MEMBER_ADD: '成员加入',
    GUILD_MEMBER_UPDATE: '成员更新',
    GUILD_MEMBER_REMOVE: '成员离开',
    MESSAGE_DELETE: '消息撤回',
    PUBLIC_MESSAGE_DELETE: '消息撤回',
    DIRECT_MESSAGE_DELETE: '私信撤回',
    MESSAGE_REACTION_ADD: '添加表态',
    MESSAGE_REACTION_REMOVE: '取消表态',
    MESSAGE_AUDIT_PASS: '消息审核通过',
    MESSAGE_AUDIT_REJECT: '消息审核未通过',
    FORUM_PUBLISH_AUDIT_RESULT: '论坛审核结果',
}


def _event_label(event_type):
    label = _EVENT_LABELS.get(event_type)
    if label:
        return label
    if event_type in FORUM_THREAD_EVENTS:
        return f'{_forum_scope(event_type)}主题{_forum_action(event_type)}'
    if event_type in FORUM_POST_EVENTS:
        return f'{_forum_scope(event_type)}帖子{_forum_action(event_type)}'
    if event_type in FORUM_REPLY_EVENTS:
        return f'{_forum_scope(event_type)}回复{_forum_action(event_type)}'
    return event_type


_CHANNEL_TYPE_NAMES = {
    0: '文字',
    2: '语音',
    4: '分组',
    10005: '直播',
    10006: '应用',
    10007: '论坛',
}


def _event_data(event):
    raw = event.raw
    if not isinstance(raw, dict):
        return None
    data = raw.get('d')
    if isinstance(data, dict):
        return data
    if raw.get('_qqbotRawEvent') == event.event_type:
        return raw
    return None


def _text(value):
    return '' if value is None else str(value)


def _snippet(value, limit=40):
    text = _text(value).replace('\n', ' ').strip()
    return f'「{text[:limit]}」' if text else ''


def _forum_scope(event_type):
    if event_type.startswith('OPEN_FORUM_'):
        return '公域论坛'
    if event_type.startswith('AT_FORUM_'):
        return '论坛@'
    return '论坛'


def _forum_action(event_type):
    if event_type.endswith('_CREATE'):
        return '创建'
    if event_type.endswith('_UPDATE'):
        return '更新'
    if event_type.endswith('_DELETE'):
        return '删除'
    return '变更'


def _channel_type_name(value):
    try:
        return _CHANNEL_TYPE_NAMES.get(int(value), f'类型{value}')
    except (TypeError, ValueError):
        return '未知类型'


def _channel_type_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _text_channels(channels):
    """从子频道集合中筛出文字子频道（type=0）。"""
    if not isinstance(channels, list):
        return []
    return [
        item
        for item in channels
        if isinstance(item, dict) and _channel_type_int(item.get('type')) == 0
    ]


def _channel_summary(channel):
    if not isinstance(channel, dict):
        return {}
    data = dict(channel)
    data['type_name'] = _channel_type_name(data.get('type'))
    return data


_BRACKET_LINK_RE = re.compile(r'\[([^\]]+)\]\(https?://[^)\s]+\)', re.IGNORECASE)
_URL_RE = re.compile(r'''https?://[^\s"'<>\\]+''', re.IGNORECASE)


def strip_urls(content):
    """移除文本中的链接，规避平台“请求参数不允许包含url”的拒发。"""
    if not isinstance(content, str):
        return content
    content = _BRACKET_LINK_RE.sub(r'\1', content)
    return _URL_RE.sub('[url]', content)


def _copy_keys(data, keys):
    return {key: data[key] for key in keys if key in data}


def _guild_entry(data):
    return _copy_keys(data, _GUILD_KEYS)


def _channel_entry(data):
    return _copy_keys(data, _CHANNEL_KEYS)


class ChannelAdapter:
    """频道事件归一化、插件分发与频道/子频道快照"""

    __slots__ = (
        '_ctx',
        '_cfg',
        '_guilds',
        '_channels',
        '_dirty',
        '_snapshot_lock',
        '_paused_guilds',
        '_join_versions',
        'api',
        'commands',
    )

    def __init__(self, ctx, cfg):
        self._ctx = ctx
        self._cfg = cfg
        self._guilds = {}
        self._channels = {}
        self._dirty = False
        self._snapshot_lock = asyncio.Lock()
        self._paused_guilds = {tuple(pair) for pair in json.loads(ctx.read_data('paused_guilds.json') or '[]')}
        self._join_versions = {}
        self.api = ChannelAPI(self)
        self.commands = ChannelCommandRouter(self)
        self._load_snapshots()

    async def handle(self, event):
        # 绑定事件来源机器人；指令处理任务会继承该上下文，
        # 插件不传 appid 时 ChannelAPI 自动使用收到消息的机器人。
        with appid_context(getattr(event, 'appid', '')):
            return await self._handle(event)

    async def _handle(self, event):
        event_type = getattr(event, 'event_type', '')
        if event_type in COMMAND_EVENTS:
            try:
                if self._channel_target(event):
                    self.api.remember_channel(event.appid, event.channel_id, getattr(event, 'guild_id', None))
                if self._cfg.get('enhance_channel_mentions', True):
                    self._enhance_message(event)
                await self.commands.handle(event)
            except Exception as exc:
                report_error(
                    EXTENSION,
                    '频道指令',
                    exc,
                    context={'appid': event.appid, 'event_type': event_type},
                )
            return None
        if event_type not in CHANNEL_EVENTS:
            data = _event_data(event) or {}
            if (getattr(event, 'is_channel', False) or getattr(event, 'guild_id', None)
                    or getattr(event, 'channel_id', None) or data.get('guild_id') or data.get('channel_id')
                    or data.get('scene') in ('channel', 'guild', 'dm')
                    or (event_type == 'INTERACTION_CREATE' and data.get('chat_type') == 0)):
                if event_type == 'INTERACTION_CREATE':
                    event.finish_dispatch()
                return None
            return event
        try:
            async with asyncio.timeout(_EVENT_TIMEOUT):
                return await self._process_event(event)
        except TimeoutError:
            report_error(
                EXTENSION,
                '频道事件适配',
                f'频道事件处理超时({_EVENT_TIMEOUT}s)',
                context={'appid': event.appid, 'event_type': event.event_type},
            )
            return None
        except Exception as exc:
            report_error(
                EXTENSION,
                '频道事件适配',
                exc,
                context={'appid': event.appid, 'event_type': event.event_type},
            )
            return None

    async def _process_event(self, event):
        event_type = event.event_type
        data = _event_data(event)
        if not isinstance(data, dict):
            return None

        self._fill_event(event, event_type, data)
        self.api.remember_channel(event.appid, event.channel_id, event.guild_id)
        if event_type == GUILD_CREATE and data.get('id'):
            key = (_text(event.appid), _text(data['id']))
            self._join_versions[key] = self._join_versions.get(key, 0) + 1
            if key in self._paused_guilds:
                self._paused_guilds.remove(key)
                self._save_paused_guilds()
        if self._cfg.get('snapshots_enabled', True):
            self._update_snapshots(event_type, data)
            await self._persist_snapshots()

        self._log_event(event)

        if self._cfg.get('dispatch_to_plugins', True):
            spawn(self._dispatch(event))

    def _fill_event(self, event, event_type, data):
        event.is_channel = True
        event.is_group = False
        event.is_direct = event_type == DIRECT_MESSAGE_DELETE

        guild_id = ''
        channel_id = ''
        user_id = ''
        username = ''
        message_id = ''
        detail_time = ''

        if event_type in GUILD_UPSERT_EVENTS or event_type == GUILD_DELETE:
            guild_id = _text(data.get('id'))
            user_id = _text(data.get('op_user_id'))
        elif event_type in CHANNEL_UPSERT_EVENTS or event_type == CHANNEL_DELETE:
            guild_id = _text(data.get('guild_id'))
            channel_id = _text(data.get('id'))
            user_id = _text(data.get('op_user_id'))
        elif event_type in AUDIO_EVENTS:
            guild_id = _text(data.get('guild_id'))
            channel_id = _text(data.get('channel_id'))
            user_id = _text(data.get('user_id'))
        elif event_type in GUILD_MEMBER_EVENTS:
            guild_id = _text(data.get('guild_id'))
            member = data.get('user')
            member = member if isinstance(member, dict) else {}
            user_id = _text(member.get('id') or data.get('user_id'))
            username = _text(member.get('username') or data.get('username'))
            event.member_nickname = _text(data.get('nick'))
            event.is_bot = member.get('bot') is True
            avatar = member.get('avatar')
            event.avatar = avatar if isinstance(avatar, str) else ''
        elif event_type in MESSAGE_DELETE_EVENTS:
            message = data.get('message')
            message = message if isinstance(message, dict) else data
            operator = data.get('op_user')
            operator = operator if isinstance(operator, dict) else {}
            guild_id = _text(message.get('guild_id') or data.get('guild_id'))
            channel_id = _text(message.get('channel_id') or data.get('channel_id'))
            message_id = _text(message.get('id'))
            user_id = _text(operator.get('id') or data.get('op_user_id') or data.get('user_id'))
            avatar = operator.get('avatar')
            event.avatar = avatar if isinstance(avatar, str) else ''
        elif event_type in REACTION_EVENTS:
            guild_id = _text(data.get('guild_id'))
            channel_id = _text(data.get('channel_id'))
            target = data.get('target')
            target = target if isinstance(target, dict) else {}
            message_id = _text(target.get('id') or data.get('message_id'))
            user_id = _text(data.get('user_id') or data.get('op_user_id'))
        elif event_type in AUDIT_EVENTS:
            guild_id = _text(data.get('guild_id'))
            channel_id = _text(data.get('channel_id'))
            message_id = _text(data.get('message_id'))
            user_id = _text(data.get('op_user_id') or data.get('user_id'))
        elif event_type in FORUM_THREAD_EVENTS:
            info = data.get('thread_info')
            info = info if isinstance(info, dict) else {}
            guild_id = _text(data.get('guild_id'))
            channel_id = _text(data.get('channel_id'))
            user_id = _text(data.get('author_id') or info.get('author_id'))
            message_id = _text(info.get('thread_id'))
            detail_time = info.get('date_time')
        elif event_type in FORUM_POST_EVENTS:
            info = data.get('post_info')
            info = info if isinstance(info, dict) else {}
            guild_id = _text(data.get('guild_id'))
            channel_id = _text(data.get('channel_id'))
            user_id = _text(data.get('author_id') or info.get('author_id'))
            message_id = _text(info.get('post_id'))
            detail_time = info.get('date_time')
        elif event_type in FORUM_REPLY_EVENTS:
            info = data.get('reply_info')
            info = info if isinstance(info, dict) else {}
            guild_id = _text(data.get('guild_id'))
            channel_id = _text(data.get('channel_id'))
            user_id = _text(data.get('author_id') or info.get('author_id'))
            message_id = _text(info.get('reply_id'))
            detail_time = info.get('date_time')
        elif event_type in FORUM_AUDIT_EVENTS:
            guild_id = _text(data.get('guild_id'))
            channel_id = _text(data.get('channel_id'))
            user_id = _text(data.get('author_id'))
            message_id = _text(
                data.get('reply_id') or data.get('post_id') or data.get('thread_id') or data.get('task_id')
            )

        event.guild_id = guild_id or None
        event.channel_id = channel_id or None
        event.user_id = user_id or None
        event.raw_user_id = event.user_id
        if username:
            event.username = username
        if message_id:
            event.message_id = message_id
        if not event.timestamp:
            event.timestamp = (
                data.get('timestamp')
                or (data.get('joined_at') if event_type in (GUILD_CREATE, GUILD_MEMBER_ADD) else '')
                or detail_time
                or data.get('audit_time')
                or data.get('create_time')
                or data.get('date_time')
                or data.get('apply_at')
                or ''
            )
        event.content = self._describe(event_type, data, guild_id, channel_id, user_id, username, message_id)

    @staticmethod
    def _describe(event_type, data, guild_id, channel_id, user_id, username, message_id):
        name = _text(data.get('name'))
        label = f'「{name}」' if name else ''
        if event_type in AUDIO_EVENTS:
            return f'{AUDIO_EVENTS[event_type]} {channel_id}'
        if event_type == GUILD_CREATE:
            return f'机器人加入频道{label} {guild_id}'
        if event_type == GUILD_UPDATE:
            return f'频道{label} {guild_id} 信息更新'
        if event_type == GUILD_DELETE:
            return f'频道{label} {guild_id} 已解散或机器人被移除'
        if event_type == CHANNEL_CREATE:
            return f'子频道{label} {channel_id} 在频道 {guild_id} 创建'
        if event_type == CHANNEL_UPDATE:
            return f'子频道{label} {channel_id} 在频道 {guild_id} 更新'
        if event_type == CHANNEL_DELETE:
            return f'子频道{label} {channel_id} 在频道 {guild_id} 删除'
        if event_type == GUILD_MEMBER_ADD:
            return f'用户 {username or user_id} 加入频道 {guild_id}'
        if event_type == GUILD_MEMBER_UPDATE:
            return f'频道成员 {username or user_id} 资料更新'
        if event_type == GUILD_MEMBER_REMOVE:
            return f'用户 {username or user_id} 离开频道 {guild_id}'
        if event_type in (MESSAGE_DELETE, PUBLIC_MESSAGE_DELETE):
            return f'频道消息 {message_id} 被撤回'
        if event_type == DIRECT_MESSAGE_DELETE:
            return f'频道私信消息 {message_id} 被撤回'
        if event_type in REACTION_EVENTS:
            emoji = data.get('emoji')
            emoji = emoji if isinstance(emoji, dict) else {}
            emoji_id = _text(emoji.get('id'))
            action = '添加' if event_type == MESSAGE_REACTION_ADD else '移除'
            suffix = f' 表情 {emoji_id}' if emoji_id else '表情'
            target = data.get('target')
            kind = _text(target.get('type')) if isinstance(target, dict) else ''
            label = {'0': '消息', '1': '帖子', '2': '评论', '3': '回复'}.get(kind, '对象')
            return f'用户 {user_id} 在频道 {channel_id} 对{label} {message_id} {action}{suffix}表态'
        if event_type in AUDIT_EVENTS:
            action = '通过' if event_type == MESSAGE_AUDIT_PASS else '未通过'
            return f'频道消息 {message_id} 审核{action}'
        if event_type in FORUM_THREAD_EVENTS:
            info = data.get('thread_info')
            info = info if isinstance(info, dict) else {}
            label = _snippet(info.get('title'))
            return f'{_forum_scope(event_type)}主题 {message_id}{label} {_forum_action(event_type)}'
        if event_type in FORUM_POST_EVENTS:
            info = data.get('post_info')
            info = info if isinstance(info, dict) else {}
            label = _snippet(info.get('content'))
            return f'{_forum_scope(event_type)}帖子 {message_id}{label} {_forum_action(event_type)}'
        if event_type in FORUM_REPLY_EVENTS:
            info = data.get('reply_info')
            info = info if isinstance(info, dict) else {}
            label = _snippet(info.get('content'))
            return f'{_forum_scope(event_type)}回复 {message_id}{label} {_forum_action(event_type)}'
        if event_type in FORUM_AUDIT_EVENTS:
            err = _text(data.get('err_msg'))
            suffix = f': {err}' if err else ''
            return f'论坛内容审核结果 {data.get("result", "")}{suffix}'
        return event_type

    def _save_paused_guilds(self):
        self._ctx.save_data('paused_guilds.json.tmp', json.dumps(sorted(self._paused_guilds)))
        os.replace(self._ctx.get_data_path('paused_guilds.json.tmp'), self._ctx.get_data_path('paused_guilds.json'))

    def check_guild_access(self, appid, guild_id):
        key = (appid, guild_id)
        if key in self._paused_guilds:
            raise GuildAccessPaused(guild_id)
        return self._join_versions.get(key, 0)

    def pause_guild_access(self, appid, guild_id, version):
        key = (appid, guild_id)
        # 加入事件之前发出的请求可能在事件之后才返回。
        if self._join_versions.get(key, 0) == version and key not in self._paused_guilds:
            self._paused_guilds.add(key)
            self._save_paused_guilds()

    def _update_snapshots(self, event_type, data):
        if event_type in GUILD_UPSERT_EVENTS:
            guild_id = _text(data.get('id'))
            if guild_id:
                self._guilds.setdefault(guild_id, {}).update(_guild_entry(data))
                self._dirty = True
        elif event_type == GUILD_DELETE:
            guild_id = _text(data.get('id'))
            if guild_id:
                self._guilds.pop(guild_id, None)
                for channel_id, channel in list(self._channels.items()):
                    if _text(channel.get('guild_id')) == guild_id:
                        self._channels.pop(channel_id, None)
                self._dirty = True
        elif event_type in CHANNEL_UPSERT_EVENTS:
            channel_id = _text(data.get('id'))
            if channel_id:
                self._channels.setdefault(channel_id, {}).update(_channel_entry(data))
                self._dirty = True
        elif event_type == CHANNEL_DELETE:
            channel_id = _text(data.get('id'))
            if channel_id:
                self._channels.pop(channel_id, None)
                self._dirty = True

    def _load_snapshots(self):
        if not self._cfg.get('snapshots_enabled', True) or not self._cfg.get('persist_snapshots', True):
            return
        raw = self._ctx.read_data('snapshots.json')
        if not raw:
            return
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return
        if not isinstance(data, dict):
            return
        guilds = data.get('guilds')
        channels = data.get('channels')
        changed = False
        if isinstance(guilds, dict):
            self._guilds = {}
            for key, value in guilds.items():
                if not isinstance(value, dict):
                    continue
                entry = _copy_keys(value, _GUILD_KEYS)
                if entry != value:
                    changed = True
                self._guilds[str(key)] = entry
        if isinstance(channels, dict):
            self._channels = {}
            for key, value in channels.items():
                if not isinstance(value, dict):
                    continue
                entry = _copy_keys(value, _CHANNEL_KEYS)
                if entry != value:
                    changed = True
                self._channels[str(key)] = entry
        if changed:
            self._dirty = True
            self._save_snapshots_sync()

    def _save_snapshots_sync(self):
        """启动时同步清理旧快照字段，避免残留无关数据。"""
        try:
            self._ctx.save_data(
                'snapshots.json',
                json.dumps(
                    {'guilds': self._guilds, 'channels': self._channels},
                    ensure_ascii=False,
                    indent=2,
                ),
            )
            self._dirty = False
        except Exception as exc:
            log.warning(f'清理频道快照字段失败: {exc}')

    async def _persist_snapshots(self):
        async with self._snapshot_lock:
            if not self._dirty or not self._cfg.get('persist_snapshots', True):
                return
            self._dirty = False
            payload = json.dumps(
                {'guilds': self._guilds, 'channels': self._channels},
                ensure_ascii=False,
                indent=2,
            )
            write = asyncio.create_task(self._ctx.save_data_async('snapshots.json', payload))
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                # 事件超时后，等后台写盘结束再释放锁，避免已删除的快照重新出现。
                await write
                raise
            except Exception as exc:
                self._dirty = True
                log.warning(f'保存频道快照失败: {exc}')

    async def delete_saved_snapshots(self):
        async with self._snapshot_lock:
            if self._cfg.get('snapshots_enabled', True):
                raise ValueError('请先关闭频道快照。')
            try:
                os.remove(self._ctx.get_data_path('snapshots.json'))
            except FileNotFoundError:
                pass

    def _event_names(self, event):
        data = _event_data(event) or {}
        guild = self._guilds.get(_text(event.guild_id)) or {}
        channel = self._channels.get(_text(event.channel_id)) or {}
        guild_name = _text(guild.get('name'))
        channel_name = _text(channel.get('name'))
        if event.event_type in GUILD_UPSERT_EVENTS or event.event_type == GUILD_DELETE:
            guild_name = _text(data.get('name')) or guild_name
        if event.event_type in CHANNEL_UPSERT_EVENTS or event.event_type == CHANNEL_DELETE:
            channel_name = _text(data.get('name')) or channel_name
        return guild_name, channel_name

    def _log_event(self, event):
        app = get_app()
        bot = app.get_bot(event.appid) if app is not None else None
        if bot is None:
            return

        code = event.event_type
        label = _event_label(code)
        guild_name, channel_name = self._event_names(event)
        guild_id = _text(getattr(event, 'guild_id', ''))
        channel_id = _text(getattr(event, 'channel_id', ''))
        username = _text(getattr(event, 'username', ''))
        user_id = _text(getattr(event, 'user_id', ''))
        # 开关打开时优先显示名称（框架里 event.username 通常是「名称(ID)」格式），
        # 关闭时只显示成员 ID；两者都为空时互相回退，避免出现空括号。
        if self._cfg.get('log_show_name', True):
            display_user = username or user_id
        else:
            display_user = user_id or username
        # 频道名称开关：打开时显示频道/子频道名称，关闭时显示 ID。
        if self._cfg.get('log_show_channel_name', True):
            display_group = ' / '.join(part for part in (guild_name or guild_id, channel_name or channel_id) if part)
        else:
            display_group = ' / '.join(part for part in (guild_id, channel_id) if part)
        content = _text(getattr(event, 'content', ''))
        extra = json.dumps(event.raw, ensure_ascii=False)
        entry = {
            'type': label,
            'user_id': display_user,
            'group_id': display_group,
            'extra': extra,
        }
        try:
            bot.log_service.add_sync('lifecycle', entry)
        except Exception:
            pass

        push = getattr(app, '_push_web_log', None)
        if push is None:
            return
        try:
            push(
                'event',
                {
                    'appid': event.appid,
                    'bot_name': bot.name,
                    'event_type': label,
                    'event_code': code,
                    'user_id': display_user,
                    'avatar': event.avatar,
                    'group_id': display_group,
                    'guild_id': guild_id,
                    'channel_id': channel_id,
                    'channel_name': channel_name,
                    'content': content,
                    'raw_message': extra,
                },
            )
        except Exception:
            pass


    async def _dispatch(self, event):
        try:
            app = get_app()
            if app is None:
                return
            plugin_manager = app.plugin_manager
            bot = app.get_bot(event.appid)
            if plugin_manager is None or bot is None:
                return
            await plugin_manager.dispatch(event, bot.sender, explicit_only=True)
        except Exception as exc:
            report_error(
                EXTENSION,
                '频道事件分发',
                exc,
                context={'appid': event.appid, 'event_type': event.event_type},
            )

    def _enhance_message(self, event):
        data = _event_data(event)
        if not isinstance(data, dict):
            return
        mentions = data.get('mentions')
        if not isinstance(mentions, list):
            return
        event.mentions = [item for item in mentions if isinstance(item, dict)]

        bot = get_app().get_bot(event.appid) if get_app() is not None else None
        bot_id = _text(getattr(bot, 'bot_id', ''))
        for mention in event.mentions:
            mention_id = _text(mention.get('id'))
            is_you = mention.get('is_you') is True or bool(bot_id and mention_id == bot_id)
            if is_you:
                event.is_at_self = True
            elif mention.get('scope') == 'all':
                event.is_at_all = True
            elif mention.get('bot') is True:
                event.is_at_other_bot = True
            else:
                event.is_at_other_user = True

        if event.event_type == AT_MESSAGE_CREATE:
            event.is_at_self = True

    def get_config(self, key=None, default=None):
        if key is None:
            return dict(self._cfg)
        return self._cfg.get(key, default)

    def update_settings(self, values):
        """更新并持久化模块配置，返回更新后的配置副本。"""
        if not isinstance(values, dict):
            raise ValueError('配置必须是字典')

        config = dict(self._cfg)
        config.update(values)
        config['channel_commands'] = normalize_command_config(config.get('channel_commands'))
        # 内存里统一用 dict 形式，和 setup() 保持一致
        normalized_owners = normalize_owners(config.get('owner_ids'))
        config['owner_ids'] = normalized_owners

        # 落盘时用便于 YAML 阅读的 list 形式
        save_payload = dict(config)
        save_payload['owner_ids'] = owners_to_config(normalized_owners)
        try:
            self._ctx.save_config(save_payload, comments=_CONFIG_COMMENTS)
        except TypeError:
            # 兼容不支持 comments 参数的框架版本
            self._ctx.save_config(save_payload)

        previously_enabled = self._cfg.get('snapshots_enabled', True)
        self._cfg.clear()
        self._cfg.update(config)
        if previously_enabled != config.get('snapshots_enabled', True):
            if config['snapshots_enabled']:
                self._load_snapshots()
            else:
                self._guilds.clear()
                self._channels.clear()
                self._dirty = False
        return dict(self._cfg)

    # ==================== 插件开发辅助 ====================

    def is_command_owner(self, event, *, global_only=False):
        """在模块绑定的机器人上下文中检查指令发送者，global_only 只认 * 主人组。"""
        appid = self.event_appid(event)
        if not appid or current_appid() != appid:
            return False
        owners = normalize_owners(self.get_config('owner_ids'))
        if global_only:
            owners = {'*': owners.get('*', [])}
        return _is_owner(event, owners)

    @staticmethod
    def scene(event):
        """返回事件场景: channel / group / direct / unknown。"""
        return scene_name(event)

    @staticmethod
    def event_appid(event):
        """返回事件来源机器人 appid。"""
        return _text(getattr(event, 'appid', ''))

    @staticmethod
    def strip_urls(content):
        """移除文本中的链接，供插件在直接调用发送接口前清洗内容。"""
        return strip_urls(content)

    @staticmethod
    def _channel_target(event):
        return (
            getattr(event, 'is_channel', False)
            and bool(getattr(event, 'channel_id', ''))
            and getattr(event, 'event_type', '') in (AT_MESSAGE_CREATE, MESSAGE_CREATE)
        )

    @staticmethod
    def passive_ids(event):
        """返回被动回复所需的消息标识；优先 msg_id，缺失时回退 event_id。"""
        msg_id = _text(getattr(event, 'message_id', '')).strip()
        if msg_id:
            return {'msg_id': msg_id}
        event_id = _text(getattr(event, 'event_id', '')).strip()
        if event_id:
            return {'event_id': event_id}
        return {}

    def reply(self, event, content=None, *, allow_urls=False, **kwargs):
        """统一回复入口，需要 await。

        频道消息走 send_channel_message，并自动附加被动回复标识；群聊与
        好友聊天走框架的 event.reply。默认移除链接，避免平台拒发；确实
        需要保留链接时传 allow_urls=True。
        """
        if not allow_urls:
            content = strip_urls(content)
        if self._channel_target(event):
            if not any(key in kwargs for key in ('msg_id', 'event_id')):
                kwargs.update(self.passive_ids(event))
            return self.api.send_channel_message(event.channel_id, content, appid=self.event_appid(event), **kwargs)
        if getattr(event, 'event_type', '') == DIRECT_MESSAGE_CREATE:
            kwargs.setdefault('msg_type', 0)
        return event.reply(content, **kwargs)

    def send_image(self, event, image, content='', **kwargs):
        """统一发图入口，需要 await。

        image 支持公网 URL、bytes、文件对象或本地路径；频道走频道图片接口，
        并自动附加被动回复标识；群聊与好友聊天走框架的 reply_image。
        """
        if self._channel_target(event):
            if not any(key in kwargs for key in ('msg_id', 'event_id')):
                kwargs.update(self.passive_ids(event))
            return self.api.send_channel_image(event.channel_id, image, content, appid=self.event_appid(event), **kwargs)
        return event.reply_image(image, content=content, **kwargs)

    async def reply_reference(self, event, content):
        if not self._channel_target(event):
            raise ValueError('请在子频道引用目标消息后使用。')
        ref = (_event_data(event) or {}).get('message_reference')
        mid = (ref.get('message_id') if isinstance(ref, dict) else None) or event.message_reference_id
        if not mid:
            raise ValueError('请先引用要回复的消息。')
        return await self.reply(event, content, message_reference={'message_id': mid})

    async def send_guild_icon(self, event):
        icon = self.guild_icon(event)
        if not icon:
            guild = await self.api.fetch_guild(event.guild_id, appid=event.appid)
            icon = guild.get('icon')
        if not isinstance(icon, str) or not icon.startswith(('https://', 'http://')):
            raise ValueError('该频道没有可发送的头像。')
        return await self.send_image(event, icon)

    async def sync_guild(self, guild_id, *, appid=None):
        """拉取频道详情并合并到本地快照"""
        data = await self.api.fetch_guild(guild_id, appid=appid)
        gid = _text(data.get('id') or guild_id)
        if gid and self._cfg.get('snapshots_enabled', True):
            self._guilds.setdefault(gid, {}).update(_guild_entry(data))
            self._dirty = True
            await self._persist_snapshots()
        return dict(data)

    def get_guild(self, guild_id):
        return dict(self._guilds.get(_text(guild_id)) or {})

    def guild_icon(self, event):
        """读取事件所属频道的头像，优先使用本次频道载荷。"""
        if event.event_type in GUILD_UPSERT_EVENTS or event.event_type == GUILD_DELETE:
            data = _event_data(event)
            if data and 'icon' in data:
                icon = data['icon']
                return icon if isinstance(icon, str) else ''
        icon = self._guilds.get(_text(event.guild_id), {}).get('icon')
        return icon if isinstance(icon, str) else ''

    def get_channel(self, channel_id):
        return dict(self._channels.get(_text(channel_id)) or {})

    def list_guilds(self):
        return [dict(item) for item in self._guilds.values()]

    def list_channels(self, guild_id=None):
        if guild_id is None:
            return [dict(item) for item in self._channels.values()]
        target = _text(guild_id)
        return [dict(item) for item in self._channels.values() if _text(item.get('guild_id')) == target]

    def list_guild_snapshots(self):
        """返回带频道 ID 的频道快照列表，供面板与插件直接展示。"""
        result = []
        for guild_id, item in self._guilds.items():
            entry = dict(item)
            entry['guild_id'] = guild_id
            result.append(entry)
        return result

    def list_channel_snapshots(self, guild_id=None):
        """返回带子频道 ID 与类型名称的快照列表。"""
        target = None if guild_id is None else _text(guild_id)
        result = []
        for channel_id, item in self._channels.items():
            if target is not None and _text(item.get('guild_id')) != target:
                continue
            entry = dict(item)
            entry['channel_id'] = channel_id
            entry['type_name'] = _channel_type_name(entry.get('type'))
            result.append(entry)
        return result

    def channel_type_name(self, channel):
        value = channel.get('type') if isinstance(channel, dict) else channel
        return _channel_type_name(value)

    async def probe_guild(self, guild_id, *, appid=None, raw_responses=None):
        """按频道 ID 直接调用接口查询，不读写本地快照。"""
        gid = _text(guild_id).strip()
        if not gid:
            raise ValueError('guild_id 不能为空')

        guild = {}
        channels = []
        errors = []
        guild_ok = False
        channels_ok = False

        try:
            raw = await self.api.fetch_guild(gid, appid=appid)
            if isinstance(raw, dict) and raw:
                guild = raw
                guild_ok = True
                if raw_responses is not None:
                    raw_responses['频道详情'] = raw_response_text(raw) or json.dumps(raw, ensure_ascii=False, indent=2)
        except GuildAccessPaused:
            raise
        except Exception as exc:
            errors.append(f'频道资料：{exc}')

        try:
            raw = await self.api.fetch_guild_channels(gid, appid=appid)
            if isinstance(raw, list):
                channels = [item for item in raw if isinstance(item, dict)]
                channels_ok = True
                if raw_responses is not None:
                    raw_responses['子频道列表'] = raw_response_text(raw) or json.dumps(raw, ensure_ascii=False, indent=2)
        except Exception as exc:
            errors.append(f'子频道列表：{exc}')

        if not guild_ok and not channels_ok:
            raise RuntimeError('；'.join(errors) or f'未找到频道 {gid}')

        name = _text(guild.get('name'))
        text_channels = _text_channels(channels) if channels_ok else []
        return {
            'identifier_type': 'guild',
            'guild': guild,
            'guild_id': gid,
            'guild_name': name,
            'channels': [_channel_summary(item) for item in channels],
            'text_channels': [item.get('id') for item in text_channels],
            'text_channel_count': len(text_channels),
            'channels_loaded': channels_ok,
            'errors': errors,
        }

    async def probe_channel(self, channel_id, *, appid=None, raw_responses=None):
        """按子频道 ID 查询，并回溯到所属频道的资料。"""
        cid = _text(channel_id).strip()
        if not cid:
            raise ValueError('channel_id 不能为空')
        channel = {}
        errors = []
        try:
            raw = await self.api.fetch_channel(cid, appid=appid)
            if isinstance(raw, dict) and raw:
                channel = raw
                if raw_responses is not None:
                    raw_responses['子频道详情'] = raw_response_text(raw) or json.dumps(raw, ensure_ascii=False, indent=2)
        except Exception as exc:
            errors.append(f'子频道资料：{exc}')
        if not channel:
            raise RuntimeError('；'.join(errors) or f'未找到子频道 {cid}')

        gid = _text(channel.get('guild_id'))
        if not gid:
            raise RuntimeError('该子频道缺少 guild_id，无法查询所属频道')

        try:
            result = await self.probe_guild(gid, appid=appid, raw_responses=raw_responses)
        except (RuntimeError, GuildAccessPaused) as exc:
            if raw_responses is None:
                raise
            result = {'guild_id': gid, 'channels_loaded': False, 'errors': [str(exc)]}
        result['identifier_type'] = 'channel'
        result['channel'] = _channel_summary(channel)
        result['channel_id'] = cid
        result['errors'] = errors + result.get('errors', [])
        return result

    async def probe_any(self, identifier, *, appid=None, raw_responses=None):
        """按频道 ID 或子频道 ID 查询，自动识别类型。"""
        text = _text(identifier).strip()
        if not text:
            raise ValueError('频道 ID 不能为空')
        if raw_responses is not None:
            if text in self._guilds:
                return await self.probe_guild(text, appid=appid, raw_responses=raw_responses)
            # 未知编号先查子频道，避免把子频道号记为未授权的频道。
            try:
                return await self.probe_channel(text, appid=appid, raw_responses=raw_responses)
            except RuntimeError as channel_error:
                try:
                    return await self.probe_guild(text, appid=appid, raw_responses=raw_responses)
                except RuntimeError as guild_error:
                    raise RuntimeError(f'子频道查询失败：{channel_error}；频道查询失败：{guild_error}') from None
        try:
            return await self.probe_guild(text, appid=appid, raw_responses=raw_responses)
        except GuildAccessPaused:
            raise
        except Exception as guild_error:
            try:
                return await self.probe_channel(text, appid=appid, raw_responses=raw_responses)
            except GuildAccessPaused:
                raise
            except Exception as channel_error:
                raise RuntimeError(
                    f'频道查询失败：{guild_error}；子频道查询失败：{channel_error}'
                ) from None


async def setup(ctx):
    cfg = ctx.ensure_config(
        {
            'dispatch_to_plugins': True,
            'snapshots_enabled': True,
            'persist_snapshots': True,
            'enhance_channel_mentions': True,
            'default_appid': '',
            'auto_private_intents': True,
            'subscribe_open_forum_events': False,
            'subscribe_audio_live_events': False,
            'log_show_name': True,
            'log_show_channel_name': True,
            'channel_commands': {
                'enabled': True,
                'prefixes': ['/'],
                'at_without_prefix': True,
                'only_channel_handlers': False,
                'denied_reply': '暂无指令权限',
            },
            'owner_ids': [{'appid': '*', 'user_ids': []}],
        },
        comments=_CONFIG_COMMENTS,
    )
    removed = False
    legacy_owners = cfg.pop('channel_owners', None)
    if legacy_owners is not None:
        removed = True
        # 旧配置的频道主人列表迁移为本模块 owner_ids；已有 owner_ids 时以新字段为准。
        if not any(normalize_owners(cfg.get('owner_ids')).values()):
            cfg['owner_ids'] = legacy_owners
    command_cfg = cfg.get('channel_commands')
    if isinstance(command_cfg, dict):
        for key in ('group_at_messages', 'group_messages', 'c2c_messages', 'public_messages'):
            if key in command_cfg:
                command_cfg.pop(key)
                removed = True

    ordered_keys = [key for key in _CONFIG_ORDER if key in cfg]
    ordered_keys += [key for key in cfg if key not in _CONFIG_ORDER]
    reordered = list(cfg) != ordered_keys
    if reordered:
        cfg = {key: cfg[key] for key in ordered_keys}
    if removed or reordered:
        ctx.save_config(cfg, comments=_CONFIG_COMMENTS)
        ctx.log.info('配置文件已按新布局整理: config.yaml')
    cfg['channel_commands'] = normalize_command_config(cfg.get('channel_commands'))
    cfg['owner_ids'] = normalize_owners(cfg.get('owner_ids'))

    from .intents import install as install_private_intents

    try:
        install_params = inspect.signature(install_private_intents).parameters
    except (TypeError, ValueError):
        install_params = {}

    def _load_intent_state():
        raw = ctx.read_data('intents_state.json')
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_intent_state(payload):
        try:
            ctx.save_data('intents_state.json', json.dumps(payload, ensure_ascii=False, indent=2))
        except Exception as exc:
            log.warning(f'保存频道 intent 拒绝记录失败: {exc}')

    install_kwargs = {}
    if 'log' in install_params:
        install_kwargs['log'] = log
    if 'state_loader' in install_params:
        install_kwargs['state_loader'] = _load_intent_state
    if 'state_saver' in install_params:
        install_kwargs['state_saver'] = _save_intent_state

    optional_flags = {
        'audio_live': bool(cfg.get('subscribe_audio_live_events', False)),
        'open_forum': bool(cfg.get('subscribe_open_forum_events', False)),
    }
    for name, enabled in optional_flags.items():
        if name in install_params:
            install_kwargs[name] = enabled
        elif enabled:
            log.warning(f'channel_adapter/intents.py 版本过旧，{name} 开关暂不生效，请同步该文件')

    install_private_intents(bool(cfg.get('auto_private_intents', True)), **install_kwargs)

    adapter = ChannelAdapter(ctx, cfg)

    @ctx.hook('before_event', priority=10)
    async def on_before_event(event):
        return await adapter.handle(event)

    from . import panel as channel_panel

    channel_panel.register(ctx, adapter)

    log.info('频道事件适配已启用')
    return adapter


async def teardown():
    from . import panel as channel_panel

    channel_panel.unregister()
