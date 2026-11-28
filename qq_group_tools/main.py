"""可选模块: 审核策略与素材管理

通过 before_event Hook 接管机器人主人指令，提供入群自动审批策略查询与
Markdown 图片素材上传、列表、删除。策略由模块自身处理；第三方插件只允许调用
素材查询与引用接口。素材上传复用 MessageSender.upload_media_image()，由框架完成
申请上传、直传和确认三步。入群审批策略接口由模块内部封装，只复用 MessageSender
已有的 HTTP 请求方法，不需要修改核心 sender 或 _http 文件。

启用方式:
1. 在「模块管理」中启用本模块；
2. 在 bot.yaml 中把使用者加入对应机器人的 owner_ids；
3. 可选修改 modules/qq_group_tools/data/config.yaml 调整前缀和权限提示。

模块只在完整匹配自身指令时接管事件，并使用较低的 Hook 优先级；其他模块可
先处理事件。若有已启用插件声明了相同指令正则，本模块会让出该事件。

策略、配置与上传/删除相关的下划线方法仅供模块指令与 Web 面板内部使用，第三方
插件不要调用。其他插件按官方模块调用示例取得模块实例，再调用素材查询方法。模块
未启用或加载失败时 get() 返回 None，调用方必须自行降级:

    from core.application import get_app

    app = get_app()
    tools = app.module_manager.get('qq_group_tools') if app else None
    if tools is not None:
        page, error = await tools.get_media_images(event.sender, return_error=True)
    else:
        page = None  # 模块未启用或加载失败，调用方自行降级

`@handler` 是插件专用注册方式；模块指令入口仍是 `before_event` Hook。
"""

import asyncio
import contextlib
import json
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from core.application import get_app
from core.base.config import cfg as framework_cfg
from core.base.logger import EXTENSION, get_logger, report_error
from core.base.tasks import spawn
from core.message.event import C2C_MESSAGE_CREATE, GROUP_AT_MESSAGE_CREATE, GROUP_MESSAGE_CREATE
from core.plugin._blacklist import get_blacklist_map

__module_meta__ = {
    'name': '审核策略与素材管理',
    'description': '入群自动审批策略管理与 Markdown 图片素材上传、列表、删除',
    'version': '1.0.0',
    'author': '独弈',
    'github': 'https://github.com/linxi-root/elaina-modules',
}

log = get_logger(EXTENSION, '审核策略与素材管理')

_CONFIG_DEFAULTS = {
    '__desc__': '审核策略与素材管理模块配置',
    'prefixes': ['/'],
    'at_without_prefix': True,
    'denied_reply': '仅机器人主人可用',
}
_CONFIG_COMMENTS = {
    'prefixes': '指令前缀列表；群聊普通消息必须带前缀，@机器人 与私聊可按 at_without_prefix 省略',
    'at_without_prefix': '群聊 @机器人 和私聊是否允许省略前缀',
    'denied_reply': '非主人触发指令时的回复；留空则不回复',
}

_MESSAGE_TYPES = frozenset({GROUP_AT_MESSAGE_CREATE, GROUP_MESSAGE_CREATE, C2C_MESSAGE_CREATE})
_NO_PREFIX_TYPES = frozenset({GROUP_AT_MESSAGE_CREATE, C2C_MESSAGE_CREATE})
_MAX_REPLY = 3000
_MAX_PAGES = 20
_MEDIA_CACHE_TTL = 30.0
_MEDIA_CACHE_ERROR_TTL = 2.0
_MEDIA_TABLE_LIMIT = 20
_MEDIA_TABLE_CHARS = 2500
_STRATEGY_TABLE_CHARS = 2500
_CMD_INPUT_MAX = 100
_STRATEGY_ENDPOINT = '/v2/groups/join_approval_strategy'
_UINT64_MAX = (1 << 64) - 1
_IMAGE_TYPES = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.gif': 'image/gif',
    '.webp': 'image/webp',
}
_ALL_WORDS = frozenset({'all', '全部', '全量'})
_WHITELIST_ADD_WORDS = frozenset({'add', '添加', '新增', '增加', '+'})
_WHITELIST_DEL_WORDS = frozenset({'del', 'delete', 'remove', '删除', '移除', '移出', '-'})
_WHITELIST_USAGE = (
    '用法：白名单 <策略ID> <add|del> <QQ号...>\n'
    '例如：白名单 st_d83eca11e9 add 1234567 1234568\n'
    'add/添加 为新增，del/删除 为移除；号码可用空格、逗号或换行分隔。\n'
    '新增号码需为 5-12 位数字且不以 0 开头；移除号码需已存在于本地白名单记录。'
)
_WHITELIST_RECORD_FILE = 'whitelist_records.json'
_QQ_NUMBER_PATTERN = re.compile(r'^[1-9][0-9]{4,11}$')


def _is_qq_number(value):
    return bool(_QQ_NUMBER_PATTERN.match(str(value or '').strip()))


def _split_whitelist_users(values):
    users = []
    for token in values:
        for item in re.split(r'[,，、\s]+', str(token or '')):
            item = item.strip()
            if item and item not in users:
                users.append(item)
    return users


def _load_whitelist_records(ctx):
    if ctx is None:
        return {}
    try:
        raw = ctx.read_data(_WHITELIST_RECORD_FILE)
    except Exception:
        return {}
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    records = data.get('strategies') if isinstance(data, dict) else None
    return records if isinstance(records, dict) else {}


def _save_whitelist_records(ctx, records):
    if ctx is None:
        return
    try:
        ctx.save_data(
            _WHITELIST_RECORD_FILE,
            json.dumps({'strategies': records}, ensure_ascii=False, indent=2),
        )
    except Exception as exc:
        report_error(EXTENSION, '审核策略与素材管理', exc, context={'action': '保存白名单本地记录'})


def _record_users(entry):
    users = entry.get('users') if isinstance(entry, dict) else entry
    if not isinstance(users, (list, tuple)):
        return []
    result = []
    for user in users:
        text = str(user).strip()
        if text and text not in result:
            result.append(text)
    return result


def _arg(match, index, default=''):
    try:
        value = match.group(index)
    except IndexError:
        return default
    return (value or '').strip() or default


def _is_all(value):
    return str(value or '').strip().lower() in _ALL_WORDS


def _as_bool(value, default):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on', 'y')


def _normalize_prefixes(value):
    if value is None:
        return ['/']
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple, set)):
        return ['/']
    prefixes = [str(item).strip() for item in value if str(item).strip()]
    return prefixes


def _format_time(value):
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
        try:
            return datetime.fromtimestamp(int(value)).strftime('%Y-%m-%d %H:%M:%S')
        except (OSError, OverflowError, ValueError):
            return str(value)
    text = str(value or '').strip()
    if not text:
        return '未设置'
    try:
        moment = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return text
    return moment.strftime('%Y-%m-%d %H:%M:%S')


def _format_duration(value):
    try:
        total = int(float(value))
    except (TypeError, ValueError):
        return str(value or '未设置')
    if total <= 0:
        return '已过期'
    parts = []
    for size, label in ((86400, '天'), (3600, '小时'), (60, '分钟')):
        if total >= size:
            parts.append(f'{total // size} {label}')
            total %= size
        if len(parts) >= 2:
            break
    return ' '.join(parts) or '不到 1 分钟'


def _error_text(error):
    if isinstance(error, dict):
        message = error.get('message') or error.get('msg') or ''
        code = error.get('code', error.get('err_code', ''))
        if message and code not in ('', None):
            return f'{message} (code={code})'
        if message:
            return str(message)
        return json.dumps(error, ensure_ascii=False, default=str)[:500]
    return str(error)[:500]


def _trim(text, limit=_MAX_REPLY):
    return f'{text[:limit]}\n...（已截断）' if len(text) > limit else text


def _detect_extension(data):
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return '.png'
    if data.startswith(b'\xff\xd8\xff'):
        return '.jpg'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return '.gif'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return '.webp'
    return ''


def _url_file_name(url, data):
    extension = _detect_extension(data)
    path_name = unquote(Path(urlsplit(url).path).name)
    if not path_name:
        return f'image{extension}'
    suffix = Path(path_name).suffix.lower()
    expected = _IMAGE_TYPES.get(extension)
    if not extension or _IMAGE_TYPES.get(suffix) != expected:
        return f'{Path(path_name).stem or "image"}{extension}'
    return path_name


def _strategy_scope(item):
    groups = list(item.get('group_ids') or [])
    openids = list(item.get('group_openids') or [])
    scope = []
    if groups:
        scope.append('群号 ' + '、'.join(str(value) for value in groups))
    if openids:
        scope.append('、'.join(str(value) for value in openids))
    return '；'.join(scope)


def _strategy_lines(strategies, start=1):
    lines = []
    for index, item in enumerate(strategies, start):
        if not isinstance(item, dict):
            lines.append(f'{index}. 无效策略数据')
            continue
        strategy_id = item.get('strategy_id') or '未知策略'
        enabled = '启用' if item.get('is_enable') == 'on' else '关闭'
        try:
            whitelist = int(item.get('whitelist_user_count', 0) or 0)
        except (TypeError, ValueError):
            whitelist = 0
        scope = _strategy_scope(item)
        line = f'{index}. {strategy_id} | {enabled} | 白名单 {whitelist} 个'
        if scope:
            line += ' | ' + scope
        line += f'\n   过期：{_format_time(item.get("expire_at"))}'
        if item.get('remark'):
            line += f' | 备注：{item["remark"]}'
        lines.append(line)
    return lines


def _media_lines(images, start=1):
    lines = []
    for index, item in enumerate(images, start):
        if not isinstance(item, dict):
            lines.append(f'{index}. 无效素材数据')
            continue
        image_id = item.get('image_id') or '未知素材'
        file_name = item.get('file_name') or '未命名'
        url = item.get('url') or ''
        line = f'{index}. {image_id} | {file_name}\n   过期：{_format_time(item.get("expires_at"))}'
        if url:
            line += f'\n   引用：{url}'
        lines.append(line)
    return lines


def _table_cell(value, limit=0):
    text = ' '.join(str(value or '').split()).replace('|', '\\|')
    if limit and len(text) > limit:
        text = text[:limit - 1] + '…'
    return text or '-'


def _cmd_input(text, show=None, reference=False, trailing_space=False):
    text = str(text or '').strip()[:100]
    if not text:
        return ''
    if trailing_space:
        text += ' '
    parts = [f'text="{quote(text, safe="")}"']
    if show is not None:
        show = (str(show).strip() or text)[:100]
        parts.append(f'show="{quote(show, safe="")}"')
    parts.append(f'reference="{"true" if reference else "false"}"')
    return f'<qqbot-cmd-input {" ".join(parts)} />'


def _media_table(images, start=1, row_limit=None, char_limit=None):
    header = '| 序号 | 预览 | 引用 | 文件名 | 创建时间 | 过期 | 操作 |'
    divider = '| --- | --- | --- | --- | --- | --- | --- |'
    used = len(header) + len(divider) + 1
    rows = []
    total = len(images)
    for offset, item in enumerate(images):
        if row_limit is not None and len(rows) >= row_limit:
            break
        index = start + total - 1 - offset
        if isinstance(item, dict):
            image_id = ' '.join(str(item.get('image_id') or '').split())
            file_name = _table_cell(item.get('file_name') or '未命名', 24)
            url = str(item.get('url') or '').strip()
            preview = f'![素材 #80px #80px]({url})' if url else '-'
            id_cell = _cmd_input(f'素材删除 {image_id}', show='删除素材') if image_id else '-'
            if url and len(url) <= _CMD_INPUT_MAX:
                ref_cell = _cmd_input(url, show='复制引用')
            elif image_id:
                ref_cell = _cmd_input(f'素材引用 {image_id}', show='获取引用')
            else:
                ref_cell = '-'
            expires_at = _format_time(item.get('expires_at'))
            created_at = _format_time(item.get('created_at'))
            row = f'| {index} | {preview} | {ref_cell} | {file_name} | {created_at} | {expires_at} | {id_cell} |'
        else:
            row = f'| {index} | - | - | 无效素材数据 | - | - | - |'
        if char_limit is not None and rows and used + len(row) + 1 > char_limit:
            break
        rows.append(row)
        used += len(row) + 1
    if not rows:
        return ''
    table = '\n'.join([header, divider, *rows])
    if total > len(rows):
        table += f'\n仅展示前 {len(rows)} 张，共 {total} 张；可用「素材列表 <游标>」继续翻页。'
    return table


def _media_markdown(images, start=1, row_limit=None, char_limit=None):
    table = _media_table(images, start, row_limit=row_limit, char_limit=char_limit)
    return [table] if table else []


def _strategy_table(strategies, start=1, row_limit=None, char_limit=None):
    header = '| 序号 | 备注 | 策略 ID | 状态 | 白名单 | 关联群(群 OpenID或群号) | 过期时间 | 操作 |'
    divider = '| --- | --- | --- | --- | --- | --- | --- | --- |'
    used = len(header) + len(divider) + 1
    rows = []
    total = len(strategies)
    for offset, item in enumerate(strategies):
        if row_limit is not None and len(rows) >= row_limit:
            break
        index = start + offset
        if isinstance(item, dict):
            strategy_id = ' '.join(str(item.get('strategy_id') or '').split())
            enabled = '启用' if item.get('is_enable') == 'on' else '关闭'
            try:
                whitelist = str(int(item.get('whitelist_user_count', 0) or 0))
            except (TypeError, ValueError):
                whitelist = '0'
            scope = _table_cell(_strategy_scope(item))
            remark = _table_cell(item.get('remark') or '-', 20)
            expires_at = _format_time(item.get('expire_at'))
            if strategy_id:
                id_cell = _table_cell(strategy_id)
                view_cell = _cmd_input(f'查看白名单号码 {strategy_id}', show='查看')
                add_cell = _cmd_input(
                    f'白名单 {strategy_id} add', show='添加', trailing_space=True,
                )
                del_cell = _cmd_input(
                    f'白名单 {strategy_id} del', show='删除', trailing_space=True,
                )
                action_cell = f'{view_cell} {add_cell} {del_cell}'
            else:
                id_cell = '-'
                action_cell = '-'
            row = (
                f'| {index} | {remark} | {id_cell} | {enabled} | {whitelist} | {scope} '
                f'| {expires_at} | {action_cell} |'
            )
        else:
            row = f'| {index} | - | - | - | - | - | 无效策略数据 | - |'
        if char_limit is not None and rows and used + len(row) + 1 > char_limit:
            break
        rows.append(row)
        used += len(row) + 1
    if not rows:
        return ''
    table = '\n'.join([header, divider, *rows])
    if total > len(rows):
        table += f'\n仅展示前 {len(rows)} 条，共 {total} 条。'
    return table


def _strategy_markdown(strategies, start=1, row_limit=None, char_limit=None):
    table = _strategy_table(strategies, start, row_limit=row_limit, char_limit=char_limit)
    return [table] if table else []


def _whitelist_table(records, start=1, char_limit=_STRATEGY_TABLE_CHARS):
    header = '| 序号 | 策略 ID | 号码数量 | 白名单号码 |'
    divider = '| --- | --- | --- | --- |'
    used = len(header) + len(divider) + 1
    rows = []
    total = len(records)
    for offset, (strategy_id, users) in enumerate(records):
        index = start + offset
        sid_cell = _table_cell(strategy_id)
        numbers = '、'.join(str(user) for user in users) or '-'
        row = f'| {index} | {sid_cell} | {len(users)} | {numbers} |'
        if rows and used + len(row) + 1 > char_limit:
            break
        rows.append(row)
        used += len(row) + 1
    if not rows:
        return ''
    table = '\n'.join([header, divider, *rows])
    if total > len(rows):
        table += f'\n仅展示前 {len(rows)} 条，共 {total} 条。'
    return table


def _api_error(message):
    return {'message': message, 'code': -1}


def _strategy_error(error, return_error):
    return (None, error) if return_error else None


def _normalize_strategy_str_list(value, name, *, max_items=None):
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        return None, _api_error(f'{name} 必须为列表')
    if not value:
        return None, _api_error(f'{name} 不能为空')
    if max_items is not None and len(value) > max_items:
        return None, _api_error(f'{name} 最多 {max_items} 个')
    result = []
    for item in value:
        if item is None:
            return None, _api_error(f'{name} 不能包含空值')
        text = str(item).strip()
        if not text:
            return None, _api_error(f'{name} 不能包含空值')
        result.append(text)
    return result, None


def _normalize_strategy_group_ids(value):
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        return None, _api_error('group_ids 必须为列表')
    if not value:
        return None, _api_error('group_ids 不能为空')
    if len(value) > 100:
        return None, _api_error('group_ids 最多 100 个')
    result = []
    for item in value:
        if isinstance(item, bool):
            return None, _api_error('group_ids 必须为 QQ 群号')
        if isinstance(item, int):
            number = item
        else:
            text = str(item).strip()
            if not text or not text.isdigit():
                return None, _api_error('group_ids 必须为 QQ 群号')
            number = int(text)
        if number <= 0:
            return None, _api_error('group_ids 必须为正整数')
        if number > _UINT64_MAX:
            return None, _api_error('group_ids 超出 uint64 范围')
        result.append(number)
    return result, None


def _normalize_strategy_group_action(group_action):
    if not isinstance(group_action, dict):
        return None, _api_error('group_action 必须为字典')
    op = str(group_action.get('op') or '').strip().lower()
    if op not in ('add', 'del'):
        return None, _api_error('group_action.op 只能为 add 或 del')
    group_openids = group_action.get('group_openids')
    group_ids = group_action.get('group_ids')
    if (group_openids is None) == (group_ids is None):
        return None, _api_error('group_action 的 group_openids 与 group_ids 必须二选一')
    payload = {'op': op}
    if group_openids is not None:
        values, error = _normalize_strategy_str_list(group_openids, 'group_openids', max_items=100)
        if error:
            return None, error
        payload['group_openids'] = values
    else:
        values, error = _normalize_strategy_group_ids(group_ids)
        if error:
            return None, error
        payload['group_ids'] = values
    return payload, None


async def _get_strategy_page(sender, *, cursor='', limit=20, return_error=False):
    try:
        limit = max(1, min(int(limit), 50))
    except (TypeError, ValueError):
        limit = 20
    params = {'limit': limit}
    if cursor:
        params['cursor'] = str(cursor)
    success, data = await sender.get_json(_STRATEGY_ENDPOINT, params=params)
    if not success:
        return _strategy_error(data, return_error)
    if (not isinstance(data, dict) or not isinstance(data.get('strategies', []), list)
            or not isinstance(data.get('next_cursor', ''), str)):
        return _strategy_error(_api_error('入群自动审批策略响应格式无效'), return_error)
    data.setdefault('strategies', [])
    data.setdefault('next_cursor', '')
    return (data, None) if return_error else data


async def _create_strategy(
    sender, *, group_openids=None, group_ids=None,
    is_enable='on', expire_at='', remark='', return_error=False,
):
    if (group_openids is None) == (group_ids is None):
        return _strategy_error(_api_error('group_openids 与 group_ids 必须二选一'), return_error)
    payload = {}
    if group_openids is not None:
        values, error = _normalize_strategy_str_list(group_openids, 'group_openids', max_items=100)
        if error:
            return _strategy_error(error, return_error)
        payload['group_openids'] = values
    else:
        values, error = _normalize_strategy_group_ids(group_ids)
        if error:
            return _strategy_error(error, return_error)
        payload['group_ids'] = values
    if is_enable is None:
        is_enable = 'on'
    elif isinstance(is_enable, bool):
        is_enable = 'on' if is_enable else 'off'
    else:
        is_enable = str(is_enable).strip().lower()
    if is_enable not in ('on', 'off'):
        return _strategy_error(_api_error('is_enable 只能为 on 或 off'), return_error)
    payload['is_enable'] = is_enable
    expire_at = str(expire_at or '').strip()
    if expire_at:
        payload['expire_at'] = expire_at
    remark = str(remark or '').strip()
    if len(remark) > 255:
        return _strategy_error(_api_error('remark 最多 255 个字符'), return_error)
    if remark:
        payload['remark'] = remark
    success, data = await sender.post_json(_STRATEGY_ENDPOINT, payload)
    if not success:
        return _strategy_error(data, return_error)
    if not isinstance(data, dict) or not str(data.get('strategy_id') or '').strip():
        return _strategy_error(_api_error('创建入群自动审批策略响应缺少 strategy_id'), return_error)
    return (data, None) if return_error else data


async def _update_strategy(
    sender, strategy_id, *, is_enable=None, expire_at=None,
    group_action=None, remark=None, return_error=False,
):
    strategy_id = str(strategy_id or '').strip()
    if not strategy_id:
        return _strategy_error(_api_error('缺少 strategy_id'), return_error)
    payload = {}
    if is_enable is not None:
        value = ('on' if is_enable else 'off') if isinstance(is_enable, bool) else str(is_enable).strip().lower()
        if value not in ('on', 'off'):
            return _strategy_error(_api_error('is_enable 只能为 on 或 off'), return_error)
        payload['is_enable'] = value
    if expire_at is not None:
        payload['expire_at'] = str(expire_at).strip()
    if remark is not None:
        value = str(remark).strip()
        if len(value) > 255:
            return _strategy_error(_api_error('remark 最多 255 个字符'), return_error)
        payload['remark'] = value
    if group_action is not None:
        action, error = _normalize_strategy_group_action(group_action)
        if error:
            return _strategy_error(error, return_error)
        payload['group_action'] = action
    if not payload:
        return _strategy_error(
            _api_error('至少提供 is_enable、expire_at、group_action 或 remark 中的一项'),
            return_error,
        )
    success, data = await sender._request(
        'PATCH',
        f'{_STRATEGY_ENDPOINT}/{quote(strategy_id, safe="")}',
        json=payload,
    )
    if not success:
        return _strategy_error(data, return_error)
    if not isinstance(data, dict):
        return _strategy_error(_api_error('修改入群自动审批策略响应格式无效'), return_error)
    return (data, None) if return_error else data


async def _delete_strategy(sender, strategy_id):
    strategy_id = str(strategy_id or '').strip()
    if not strategy_id:
        return False, _api_error('缺少 strategy_id')
    return await sender.delete(f'{_STRATEGY_ENDPOINT}/{quote(strategy_id, safe="")}')


async def _execute_strategy(sender, strategy_id):
    strategy_id = str(strategy_id or '').strip()
    if not strategy_id:
        return False, _api_error('缺少 strategy_id')
    return await sender.post_json(
        f'{_STRATEGY_ENDPOINT}/{quote(strategy_id, safe="")}/execute',
        {},
    )


async def _update_strategy_whitelist(sender, strategy_id, op, whitelist_users, *, return_error=False):
    strategy_id = str(strategy_id or '').strip()
    if not strategy_id:
        return _strategy_error(_api_error('缺少 strategy_id'), return_error)
    op = str(op or '').strip().lower()
    if op not in ('add', 'del'):
        return _strategy_error(_api_error('op 只能为 add 或 del'), return_error)
    users, error = _normalize_strategy_str_list(whitelist_users, 'whitelist_users', max_items=10000)
    if error:
        return _strategy_error(error, return_error)
    if op == 'add':
        invalid = [user for user in users if not _is_qq_number(user)]
        if invalid:
            shown = '、'.join(invalid[:5])
            if len(invalid) > 5:
                shown += f' 等 {len(invalid)} 个'
            return _strategy_error(
                _api_error(f'QQ 号码无效：{shown}；需为 5-12 位数字且不以 0 开头'),
                return_error,
            )
    success, data = await sender.post_json(
        f'{_STRATEGY_ENDPOINT}/{quote(strategy_id, safe="")}/whitelist_users',
        {'op': op, 'whitelist_users': users},
    )
    if not success:
        return _strategy_error(data, return_error)
    if not isinstance(data, dict) or not str(data.get('strategy_id') or '').strip():
        return _strategy_error(_api_error('修改白名单响应缺少 strategy_id'), return_error)
    return (data, None) if return_error else data


async def _all_strategies(sender):
    strategies = []
    cursor = ''
    seen = set()
    for _ in range(_MAX_PAGES):
        page, error = await _get_strategy_page(sender, cursor=cursor, limit=50, return_error=True)
        if error:
            return strategies, error
        strategies.extend(page.get('strategies') or [])
        next_cursor = page.get('next_cursor') or ''
        if not next_cursor:
            return strategies, None
        if next_cursor in seen:
            return strategies, {'message': '策略分页游标未推进', 'code': -1}
        seen.add(next_cursor)
        cursor = next_cursor
    return strategies, {'message': f'策略分页超过 {_MAX_PAGES} 页，已停止', 'code': -1}


async def _all_images(sender):
    images = []
    cursor = ''
    seen = set()
    for _ in range(_MAX_PAGES):
        page, error = await sender.get_media_images(cursor=cursor, return_error=True)
        if error:
            return images, error
        images.extend(page.get('images') or [])
        next_cursor = page.get('next_cursor') or ''
        if not next_cursor:
            return images, None
        if next_cursor in seen:
            return images, {'message': '素材分页游标未推进', 'code': -1}
        seen.add(next_cursor)
        cursor = next_cursor
    return images, {'message': f'素材分页超过 {_MAX_PAGES} 页，已停止', 'code': -1}


def _media_item_map(images):
    items = {}
    for item in images or []:
        if not isinstance(item, dict):
            continue
        image_id = str(item.get('image_id') or '').strip()
        if image_id:
            items[image_id] = item
    return items


async def _prepare_upload_source(sender, source, file_name=None):
    """把 URL、本地路径或图片 bytes 统一成 upload_media_image 可接收的输入。"""
    if isinstance(source, (bytes, bytearray, memoryview)):
        return bytes(source), file_name, None
    text = str(source or '').strip()
    if not text:
        return None, file_name, {'message': '缺少图片 URL、本地路径或图片数据', 'code': -1}
    if text.startswith(('http://', 'https://')):
        image = await sender.download_media(text)
        if image is None:
            return None, file_name, {'message': '下载图片失败，请检查地址或图片大小', 'code': -1}
        return image, file_name or _url_file_name(text, image), None
    return str(Path(text).expanduser()), file_name, None


_COMMANDS = (
    (re.compile(r'^入群审批策略(?:\s+(全部|全量|all|\d{1,2}))?$'), '_command_join_approval_strategies', '入群审批策略'),
    (re.compile(r'^白名单\s+(\S+)\s+(\S+)(?:\s+([\s\S]+))?$'), '_command_whitelist', '白名单'),
    (re.compile(r'^查看白名单号码(?:\s+(\S+))?$'), '_command_view_whitelist_numbers', '查看白名单号码'),
    (re.compile(r'^素材列表(?:\s+(\S+))?$'), '_command_list_media_images', '素材列表'),
    (re.compile(r'^素材引用\s+(\S+)$'), '_command_reference_media_image', '素材引用'),
    (re.compile(r'^素材上传(?:\s+([^\s<]+))?(?:<[^>]+>)?$'), '_command_upload_media_image', '素材上传'),
    (re.compile(r'^素材删除\s+(\S+)$'), '_command_delete_media_image', '素材删除'),
)


def _match_command(content):
    for pattern, name, label in _COMMANDS:
        match = pattern.match(content)
        if match:
            return name, match, label
    return None


def _strip_command(event, prefixes, allow_no_prefix):
    text = str(getattr(event, 'content', '') or '').strip()
    if not text:
        return ''
    for prefix in prefixes:
        if text.startswith(prefix):
            return text[len(prefix):].strip()
    if allow_no_prefix and getattr(event, 'event_type', '') in _NO_PREFIX_TYPES:
        return text
    return ''


def _is_owner(bot, event):
    user_id = str(getattr(event, 'user_id', '') or '')
    return bool(user_id) and user_id in {
        str(item) for item in (getattr(bot, 'owner_ids', None) or []) if str(item)
    }


def _is_blacklisted(appid, event):
    for kind, value in (('user', getattr(event, 'user_id', '')), ('group', getattr(event, 'group_id', ''))):
        if value and str(value) in get_blacklist_map(appid, kind):
            return True
    return False


def _plugin_claims_command(app, event):
    """有插件声明了匹配指令时让出事件，避免抢走其他插件的指令。

    只检查适用于当前事件类型的 handler；否则像 ``r'.*'`` 这类仅服务于
    生命周期事件的匹配式会把普通指令全部认领。
    """
    manager = getattr(app, 'plugin_manager', None)
    if manager is None:
        return False
    event_type = str(getattr(event, 'event_type', '') or '')
    commands = None
    handlers_for = getattr(manager, '_handlers_for', None)
    if callable(handlers_for) and event_type:
        try:
            commands = handlers_for(event_type)
        except Exception:
            commands = None
    fallback = commands is None
    if fallback:
        try:
            commands = manager.get_command_list() or ()
        except Exception:
            return False
    content = str(getattr(event, 'content', '') or '')
    variants = [content]
    alternative = content[1:] if content[:1] == '/' else f'/{content}'
    if alternative and alternative != content:
        variants.append(alternative)
    for handler in commands:
        pattern = handler.get('pattern')
        if not pattern:
            continue
        event_types = handler.get('event_types')
        if event_types and event_type and event_type not in event_types:
            continue
        compiled = handler.get('compiled')
        if compiled is None:
            try:
                compiled = re.compile(pattern, re.DOTALL)
            except re.error:
                continue
        if fallback and compiled.search(''):
            # 无法按事件类型区分时忽略通配式，避免生命周期 handler 认领所有指令
            continue
        if any(compiled.search(text) for text in variants):
            return True
    return False


def _record_message(app, bot, event):
    appid = str(getattr(event, 'appid', '') or '')
    for name, args in (
        ('_record_message_event', (bot, event, appid)),
        ('_enqueue_track', (bot, event, appid)),
    ):
        func = getattr(app, name, None)
        if not callable(func):
            continue
        try:
            func(*args)
        except Exception as exc:
            report_error(EXTENSION, '审核策略与素材管理', exc, context={
                'appid': appid,
                'command': '消息记录',
            })


class QQGroupTools:
    """审核策略与素材管理模块实例。"""

    __slots__ = ('_ctx', '_config', '_media_cache', '_media_locks')

    def __init__(self, ctx, config):
        self._ctx = ctx
        self._config = config
        self._media_cache = {}
        self._media_locks = {}

    # ==================== 模块配置 ====================

    def _config_snapshot(self):
        config = self._config if isinstance(self._config, dict) else {}
        return {
            'prefixes': _normalize_prefixes(config.get('prefixes')),
            'at_without_prefix': _as_bool(config.get('at_without_prefix'), True),
            'denied_reply': str(config.get('denied_reply') or '').strip(),
        }

    def _update_config(self, values):
        if not isinstance(values, dict):
            raise ValueError('配置必须是对象')
        config = dict(self._config) if isinstance(self._config, dict) else {}
        if 'prefixes' in values:
            raw = values.get('prefixes')
            if isinstance(raw, str):
                raw = raw.replace('，', ',').split(',')
            if not isinstance(raw, (list, tuple, set)):
                raise ValueError('prefixes 必须是列表')
            prefixes = []
            for item in raw:
                text = str(item or '').strip()
                if not text:
                    continue
                if len(text) > 32:
                    raise ValueError('单个指令前缀不能超过 32 个字符')
                if text not in prefixes:
                    prefixes.append(text)
            if len(prefixes) > 20:
                raise ValueError('指令前缀最多 20 个')
            config['prefixes'] = prefixes
        if 'at_without_prefix' in values:
            config['at_without_prefix'] = _as_bool(values.get('at_without_prefix'), True)
        if 'denied_reply' in values:
            denied_reply = str(values.get('denied_reply') or '').strip()
            if len(denied_reply) > 500:
                raise ValueError('无权限回复不能超过 500 个字符')
            config['denied_reply'] = denied_reply
        if self._ctx is not None:
            self._ctx.save_config(config, comments=_CONFIG_COMMENTS)
        self._config = config
        return self._config_snapshot()

    # ==================== 白名单本地记录 ====================

    def _get_whitelist_records(self, strategy_id):
        """返回本地记录的该策略白名单号码列表。"""
        strategy_id = str(strategy_id or '').strip()
        if not strategy_id:
            return []
        records = _load_whitelist_records(getattr(self, '_ctx', None))
        return _record_users(records.get(strategy_id))

    def _record_whitelist_change(self, strategy_id, op, users):
        strategy_id = str(strategy_id or '').strip()
        if not strategy_id:
            return
        changed = _record_users({'users': list(users or [])})
        if not changed:
            return
        ctx = getattr(self, '_ctx', None)
        records = _load_whitelist_records(ctx)
        current = _record_users(records.get(strategy_id))
        if op == 'del':
            current = [user for user in current if user not in changed]
        else:
            for user in changed:
                if user not in current:
                    current.append(user)
        records[strategy_id] = {
            'users': current,
            'updated_at': datetime.now().isoformat(timespec='seconds'),
        }
        _save_whitelist_records(ctx, records)

    def _forget_whitelist_record(self, strategy_id):
        strategy_id = str(strategy_id or '').strip()
        if not strategy_id:
            return
        ctx = getattr(self, '_ctx', None)
        records = _load_whitelist_records(ctx)
        if records.pop(strategy_id, None) is not None:
            _save_whitelist_records(ctx, records)

    # ==================== 插件调用入口 ====================

    async def _get_group_join_approval_strategies(self, sender, *, cursor='', limit=20, return_error=False):
        """分页查询入群自动审批策略。"""
        return await _get_strategy_page(sender, cursor=cursor, limit=limit, return_error=return_error)

    async def _get_all_group_join_approval_strategies(self, sender, *, return_error=False):
        """遍历全部入群自动审批策略，返回 (策略列表, 错误)。"""
        strategies, error = await _all_strategies(sender)
        return (strategies, error) if return_error else strategies

    async def _create_group_join_approval_strategy(
        self, sender, *, group_openids=None, group_ids=None,
        is_enable='on', expire_at='', remark='', return_error=False,
    ):
        """创建入群自动审批策略；group_openids 与 group_ids 二选一。"""
        return await _create_strategy(
            sender,
            group_openids=group_openids,
            group_ids=group_ids,
            is_enable=is_enable,
            expire_at=expire_at,
            remark=remark,
            return_error=return_error,
        )

    async def _update_group_join_approval_strategy(
        self, sender, strategy_id, *, is_enable=None, expire_at=None,
        group_action=None, remark=None, return_error=False,
    ):
        """修改入群自动审批策略的启用状态、过期时间、关联群或备注。"""
        return await _update_strategy(
            sender,
            strategy_id,
            is_enable=is_enable,
            expire_at=expire_at,
            group_action=group_action,
            remark=remark,
            return_error=return_error,
        )

    async def _delete_group_join_approval_strategy(self, sender, strategy_id):
        """删除入群自动审批策略，返回 (是否成功, 响应 JSON)。"""
        success, response = await _delete_strategy(sender, strategy_id)
        if success:
            self._forget_whitelist_record(strategy_id)
        return success, response

    async def _execute_group_join_approval_strategy(self, sender, strategy_id):
        """对策略关联的全部群发起全量扫描，返回 (是否成功, 响应 JSON)。"""
        return await _execute_strategy(sender, strategy_id)

    async def _update_group_join_approval_strategy_whitelist(
        self, sender, strategy_id, op, whitelist_users, *, return_error=False,
    ):
        """批量新增或删除策略白名单 QQ 号码，成功后同步本地记录。"""
        strategy_id = str(strategy_id or '').strip()
        op = str(op or '').strip().lower()
        if not strategy_id:
            return _strategy_error(_api_error('缺少 strategy_id'), return_error)
        if op == 'del':
            normalized, error = _normalize_strategy_str_list(
                whitelist_users, 'whitelist_users', max_items=10000,
            )
            if error:
                return _strategy_error(error, return_error)
            recorded = set(self._get_whitelist_records(strategy_id))
            missing = [user for user in normalized if user not in recorded]
            if missing:
                invalid = [user for user in missing if not _is_qq_number(user)]
                if invalid:
                    shown = '、'.join(invalid[:5])
                    if len(invalid) > 5:
                        shown += f' 等 {len(invalid)} 个'
                    return _strategy_error(
                        _api_error(f'QQ 号码无效：{shown}；需为 5-12 位数字且不以 0 开头'),
                        return_error,
                    )
                shown = '、'.join(missing[:5])
                if len(missing) > 5:
                    shown += f' 等 {len(missing)} 个'
                return _strategy_error(
                    _api_error(f'白名单中不存在：{shown}'),
                    return_error,
                )
        outcome = await _update_strategy_whitelist(
            sender,
            strategy_id,
            op,
            whitelist_users,
            return_error=return_error,
        )
        data, error = outcome if return_error else (outcome, None)
        if error is None and data is not None:
            users = whitelist_users if isinstance(whitelist_users, (list, tuple)) else []
            self._record_whitelist_change(
                strategy_id,
                op,
                [str(user).strip() for user in users],
            )
        return outcome

    # ==================== 素材缓存 ====================

    @staticmethod
    def _media_cache_key(sender):
        appid = str(getattr(sender, '_appid', '') or '').strip()
        return appid or f'id:{id(sender)}'

    def _media_cache_entry(self, sender):
        key = self._media_cache_key(sender)
        entry = self._media_cache.get(key)
        if entry is None:
            return key, None
        now = time.time()
        if entry['expires_at'] <= now:
            self._media_cache.pop(key, None)
            return key, None
        if entry['error'] is None:
            # 成功快照滑动过期：每次被引用都把 Unix 秒有效期顺延。
            entry['expires_at'] = now + _MEDIA_CACHE_TTL
        return key, entry

    def _media_cache_remove(self, sender, image_id):
        image_id = str(image_id or '').strip()
        entry = self._media_cache.get(self._media_cache_key(sender))
        if entry is None:
            return
        entry['items'].pop(image_id, None)
        entry['images'] = [
            item for item in entry['images']
            if not (isinstance(item, dict) and str(item.get('image_id') or '').strip() == image_id)
        ]

    async def _media_snapshot(self, sender):
        """返回 (image_id -> 素材, 素材列表, 错误)；并发未命中合并成一次全量拉取。"""
        key, entry = self._media_cache_entry(sender)
        if entry is not None:
            return entry['items'], entry['images'], entry['error']

        lock = self._media_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._media_locks[key] = lock
        async with lock:
            _, entry = self._media_cache_entry(sender)
            if entry is not None:
                return entry['items'], entry['images'], entry['error']
            images, error = await _all_images(sender)
            ttl = _MEDIA_CACHE_TTL if error is None else _MEDIA_CACHE_ERROR_TTL
            entry = {
                'items': _media_item_map(images),
                'images': list(images or []),
                'error': error,
                'expires_at': time.time() + ttl,
            }
            self._media_cache[key] = entry
            return entry['items'], entry['images'], error

    async def get_media_images(self, sender, *, cursor='', return_error=False):
        """分页查询 Markdown 图片素材。"""
        return await sender.get_media_images(cursor=cursor, return_error=return_error)

    async def get_media_image(self, sender, image_id, *, reference_only=False, return_error=False):
        """按 image_id 查找素材；reference_only=True 时直接返回 qqbot-media:// 引用。"""
        image_id = str(image_id or '').strip()
        if not image_id:
            error = _api_error('image_id 不能为空')
            return (None, error) if return_error else None
        items, _, error = await self._media_snapshot(sender)
        image = items.get(image_id)
        if image is not None:
            error = None
            if reference_only:
                reference = str(image.get('url') or '').strip()
                if reference:
                    image = reference
                else:
                    image, error = None, _api_error(f'素材缺少引用：{image_id}')
        elif error is None:
            error = _api_error(f'未找到素材：{image_id}')
        return (image, error) if return_error else image

    async def get_all_media_images(self, sender, *, return_error=False):
        """遍历全部 Markdown 图片素材，返回 (素材列表, 错误)。"""
        _, images, error = await self._media_snapshot(sender)
        result = list(images)
        return (result, error) if return_error else result

    async def _upload_media_image(self, sender, source, *, file_name=None, return_error=False):
        """上传图片素材；source 支持 URL、本地路径或 bytes。"""
        image, file_name, error = await _prepare_upload_source(sender, source, file_name)
        data = None
        if error is None:
            data, error = await sender.upload_media_image(image, file_name=file_name, return_error=True)
            if error is None:
                self._media_cache.pop(self._media_cache_key(sender), None)
        return (data, error) if return_error else data

    async def _delete_media_image(self, sender, image_id):
        """删除图片素材，返回 (是否成功, 响应 JSON)。"""
        success, response = await sender.delete_media_image(image_id)
        if success:
            self._media_cache_remove(sender, image_id)
        return success, response

    @staticmethod
    def _format_strategies(strategies, start=1, *, markdown=False,
                          row_limit=None, char_limit=_STRATEGY_TABLE_CHARS):
        """把策略列表格式化为指令回复用的多行文本；markdown=True 时输出带内联操作入口的表格。"""
        if not markdown:
            return _strategy_lines(strategies, start)
        return _strategy_markdown(strategies, start, row_limit=row_limit, char_limit=char_limit)

    @staticmethod
    def format_images(images, start=1, *, markdown=False,
                      row_limit=_MEDIA_TABLE_LIMIT, char_limit=_MEDIA_TABLE_CHARS):
        """把素材列表格式化为多行文本；markdown=True 时输出带缩略图、可复制 ID 和引用入口的表格。"""
        if not markdown:
            return _media_lines(images, start)
        return _media_markdown(images, start, row_limit=row_limit, char_limit=char_limit)

    # ==================== 指令处理 ====================

    async def _command_join_approval_strategies(self, event, match):
        raw = _arg(match, 1)
        if _is_all(raw):
            strategies, error = await self._get_all_group_join_approval_strategies(event.sender, return_error=True)
            if error and not strategies:
                return await event.reply(f'查询失败：{_error_text(error)}')
            summary = f'共 {len(strategies)} 条策略'
            if error:
                summary += f'（{_error_text(error)}）'
        else:
            limit = int(raw) if raw else 20
            page, error = await self._get_group_join_approval_strategies(event.sender, limit=limit, return_error=True)
            if error:
                return await event.reply(f'查询失败：{_error_text(error)}')
            strategies = page.get('strategies') or []
            summary = f'本页 {len(strategies)} 条策略'
            if page.get('next_cursor'):
                summary += f'，下一页游标：{page["next_cursor"]}'
        body = '\n\n'.join(self._format_strategies(strategies, markdown=True))
        header = f'**{summary}**'
        text = f'{header}\n\n{body}' if body else f'{header}\n\n暂无策略'
        await event.reply(_trim(text), msg_type=2)

    async def _command_whitelist(self, event, match):
        strategy_id = _arg(match, 1)
        op = _arg(match, 2).lower()
        users = _split_whitelist_users([_arg(match, 3)])
        if not strategy_id or not users:
            return await event.reply(_WHITELIST_USAGE)
        if op in _WHITELIST_ADD_WORDS:
            op, action = 'add', '添加'
        elif op in _WHITELIST_DEL_WORDS:
            op, action = 'del', '移除'
        else:
            return await event.reply(_WHITELIST_USAGE)
        data, error = await self._update_group_join_approval_strategy_whitelist(
            event.sender, strategy_id, op, users, return_error=True,
        )
        if error:
            return await event.reply(f'白名单{action}失败：{_error_text(error)}')
        lines = [
            f'白名单已{action} {len(users)} 个号码',
            f'策略：{data.get("strategy_id") or strategy_id}',
            f'当前白名单：{data.get("whitelist_user_count", "-")} 个',
        ]
        await event.reply(_trim('\n'.join(lines)))

    def _all_whitelist_records(self):
        records = _load_whitelist_records(getattr(self, '_ctx', None))
        result = []
        for strategy_id, entry in records.items():
            users = _record_users(entry)
            if users:
                result.append((str(strategy_id), users))
        return result

    async def _command_view_whitelist_numbers(self, event, match):
        strategy_id = _arg(match, 1)
        if strategy_id:
            users = self._get_whitelist_records(strategy_id)
            if not users:
                return await event.reply(f'策略 {strategy_id} 本地暂无白名单号码记录')
            table = _whitelist_table([(strategy_id, users)])
            text = f'**策略 {strategy_id} 本地白名单号码（{len(users)} 个）**\n\n{table}'
            return await event.reply(_trim(text), msg_type=2)
        records = self._all_whitelist_records()
        if not records:
            return await event.reply('本地暂无白名单号码记录')
        table = _whitelist_table(records)
        text = f'**本地共记录 {len(records)} 条策略的白名单号码**\n\n{table}'
        await event.reply(_trim(text), msg_type=2)

    async def _command_list_media_images(self, event, match):
        raw = _arg(match, 1)
        if _is_all(raw):
            images, error = await self.get_all_media_images(event.sender, return_error=True)
            if error and not images:
                return await event.reply(f'查询失败：{_error_text(error)}')
            summary = f'共 {len(images)} 张素材'
            if error:
                summary += f'（{_error_text(error)}）'
        else:
            page, error = await self.get_media_images(event.sender, cursor=raw, return_error=True)
            if error:
                return await event.reply(f'查询失败：{_error_text(error)}')
            images = page.get('images') or []
            summary = f'本页 {len(images)} 张素材，平台总数 {page.get("total", len(images))}'
            if page.get('next_cursor'):
                summary += f'，下一页游标：{page["next_cursor"]}'
        blocks = self.format_images(images, markdown=True)
        body = '\n\n'.join(blocks)
        header = f'**{summary}**'
        text = f'{header}\n\n{body}' if body else f'{header}\n\n暂无素材'
        await event.reply(_trim(text), msg_type=2)

    async def _command_reference_media_image(self, event, match):
        image_id = _arg(match, 1)
        if not image_id:
            return await event.reply('用法：素材引用 <image_id>')
        reference, error = await self.get_media_image(
            event.sender, image_id, reference_only=True, return_error=True,
        )
        if error:
            return await event.reply(f'获取引用失败：{_error_text(error)}')
        await event.reply(f'**{image_id}**\n```\n{reference}\n```', msg_type=2)

    async def _command_upload_media_image(self, event, match):
        source = _arg(match, 1)
        if not source and getattr(event, 'image_url', None):
            source = event.image_url
        if not source:
            return await event.reply(
                '用法：素材上传 <图片 URL 或本地路径>\n'
                '也可以发送“素材上传”并附带一张图片。'
            )
        data, error = await self._upload_media_image(event.sender, source, return_error=True)
        if error:
            return await event.reply(f'素材上传失败：{_error_text(error)}')
        url = data.get('url', '')
        await event.reply(
            f'**素材上传成功**\n\n'
            f'image_id：{data.get("image_id", "")}\n'
            f'有效期：{_format_duration(data.get("ttl"))}\n'
            f'引用：\n```\n{url}\n```\n\n'
            f'![素材 #320px #320px]({url})',
            msg_type=2,
        )

    async def _command_delete_media_image(self, event, match):
        image_id = _arg(match, 1)
        success, response = await self._delete_media_image(event.sender, image_id)
        if success:
            await event.reply(f'素材已删除：{image_id}')
        else:
            await event.reply(f'删除失败：{_error_text(response)}')

    # ==================== 事件接管 ====================

    async def handle(self, event):
        if getattr(event, 'event_type', '') not in _MESSAGE_TYPES:
            return event
        if getattr(event, 'is_bot', False):
            return event

        prefixes = _normalize_prefixes(self._config.get('prefixes'))
        allow_no_prefix = _as_bool(self._config.get('at_without_prefix'), True)
        content = _strip_command(event, prefixes, allow_no_prefix)
        if not content:
            return event
        matched = _match_command(content)
        if matched is None:
            return event

        appid = str(getattr(event, 'appid', '') or '')
        app = get_app()
        bot = app.get_bot(appid) if app is not None else None
        if bot is None or _is_blacklisted(appid, event):
            return event
        if _plugin_claims_command(app, event):
            return event

        owner = _is_owner(bot, event)
        if framework_cfg.get_bot_setting(appid, 'maintenance.enabled', False) and not owner:
            return event

        event._sender = getattr(bot, 'sender', None)
        if not owner:
            denied_reply = str(self._config.get('denied_reply') or '').strip()
            try:
                if denied_reply:
                    await event.reply(denied_reply)
            except Exception as exc:
                report_error(EXTENSION, '审核策略与素材管理', exc, context={
                    'appid': appid,
                    'command': '权限提示',
                })
            finally:
                event.finish_dispatch()
            return None

        name, match, label = matched
        func = getattr(self, name)
        _record_message(app, bot, event)
        spawn(self._run(event, func, match, label))
        return None

    @staticmethod
    async def _run(event, func, match, label):
        try:
            await func(event, match)
        except Exception as exc:
            report_error(EXTENSION, '审核策略与素材管理', exc, context={
                'appid': getattr(event, 'appid', ''),
                'command': label,
            })
            with contextlib.suppress(Exception):
                await event.reply(f'{label}失败：{exc}')
        finally:
            event._reply_plugin_name = ''
            event.raw = None
            event.finish_dispatch()


async def setup(ctx):
    config = ctx.ensure_config(dict(_CONFIG_DEFAULTS), comments=_CONFIG_COMMENTS)
    module = QQGroupTools(ctx, config)

    @ctx.hook('before_event', priority=1000)
    async def on_before_event(event):
        return await module.handle(event)

    try:
        from . import panel

        panel.register(ctx, module)
    except Exception as exc:
        report_error(EXTENSION, '审核策略与素材管理', exc, context={'action': 'register_panel'})

    log.info('审核策略与素材管理已启用')
    return module


async def teardown():
    with contextlib.suppress(Exception):
        from . import panel

        panel.unregister()
    log.info('审核策略与素材管理已停用')
