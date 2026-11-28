"""审核策略与素材管理模块 Web 面板

使用模块自己的 data/config.yaml 与 MessageSender 接口，注册自定义页面和
/api/ext/qq-group-tools 路由，用于管理入群自动审批策略、Markdown 图片素材
和模块指令配置。页面只依赖本模块，不修改框架代码。
"""

from __future__ import annotations

from functools import wraps

from aiohttp import web

from core.application import get_app
from core.base.config import cfg
from core.base.logger import EXTENSION, get_logger
from core.plugin.web_pages import register_page, register_route, unregister_page, unregister_route

from .main import _error_text

log = get_logger(EXTENSION, '审核策略与素材管理面板')

PAGE_KEY = 'qq-group-tools'
_ROUTE_PREFIX = '/api/ext/qq-group-tools'
_ROUTES = (
    ('GET', f'{_ROUTE_PREFIX}/config'),
    ('POST', f'{_ROUTE_PREFIX}/config'),
    ('GET', f'{_ROUTE_PREFIX}/strategies'),
    ('POST', f'{_ROUTE_PREFIX}/strategies/create'),
    ('POST', f'{_ROUTE_PREFIX}/strategies/update'),
    ('POST', f'{_ROUTE_PREFIX}/strategies/delete'),
    ('POST', f'{_ROUTE_PREFIX}/strategies/execute'),
    ('POST', f'{_ROUTE_PREFIX}/strategies/whitelist'),
    ('GET', f'{_ROUTE_PREFIX}/strategies/whitelist'),
    ('GET', f'{_ROUTE_PREFIX}/images'),
    ('POST', f'{_ROUTE_PREFIX}/images/upload'),
    ('POST', f'{_ROUTE_PREFIX}/images/delete'),
)


class PanelError(Exception):
    """可直接返回给前端的接口错误。"""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _ok(payload=None):
    data = {'ok': True}
    if payload:
        data.update(payload)
    return web.json_response(data)


def _fail(message, status=400):
    return web.json_response({'ok': False, 'error': str(message)}, status=status)


def _wrap(handler):
    @wraps(handler)
    async def wrapper(request):
        try:
            return await handler(request)
        except PanelError as exc:
            return _fail(exc, exc.status)
        except ValueError as exc:
            return _fail(exc, 400)
        except Exception as exc:
            log.exception(f'审核策略与素材管理面板请求失败: {request.method} {request.path}')
            return _fail(f'操作失败：{exc}', 500)

    return wrapper


def _text(value):
    return '' if value is None else str(value).strip()


def _as_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on', 'y')


def _as_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


async def _json_body(request):
    try:
        payload = await request.json()
    except Exception as exc:
        raise PanelError('请求内容必须是 JSON') from exc
    if not isinstance(payload, dict):
        raise PanelError('请求内容必须是对象')
    return payload


def _split_values(value):
    if value is None:
        return []
    if isinstance(value, str):
        value = value.replace('，', ',').replace('\n', ',').split(',')
    if not isinstance(value, (list, tuple, set)):
        raise PanelError('参数必须是列表或逗号分隔的字符串')
    result = []
    for item in value:
        text = _text(item)
        if text and text not in result:
            result.append(text)
    return result


def _is_qq_bot(bot):
    platform = _text(getattr(bot, 'platform', '')).lower()
    return platform not in ('yunhu', '云湖') and not getattr(bot, 'is_yunhu', False)


def _runtime_bots():
    app = get_app()
    registry = getattr(app, 'bot_registry', None) if app is not None else None
    raw = getattr(registry, 'bots', None)
    if isinstance(raw, dict):
        iterable = raw.values()
    elif isinstance(raw, (list, tuple, set)):
        iterable = raw
    else:
        iterable = []
    result = {}
    for bot in iterable:
        if not _is_qq_bot(bot):
            continue
        appid = _text(getattr(bot, 'appid', ''))
        if appid:
            result[appid] = bot
    return result


def _bot_list():
    running = _runtime_bots()
    bots = []
    seen = set()
    for item in cfg.get_bot_configs() or []:
        if not isinstance(item, dict):
            continue
        platform = _text(item.get('platform') or item.get('adapter')).lower()
        if platform in ('yunhu', '云湖') or item.get('is_yunhu'):
            continue
        appid = _text(item.get('appid'))
        if not appid or appid in seen:
            continue
        seen.add(appid)
        bot = running.get(appid)
        bots.append(
            {
                'appid': appid,
                'name': _text(getattr(bot, 'name', '')) or _text(item.get('name')) or appid,
                'enabled': _as_bool(item.get('enabled'), True),
                'running': bot is not None,
                'ready': bot is not None and getattr(bot, 'sender', None) is not None,
            }
        )
    for appid, bot in running.items():
        if appid in seen:
            continue
        bots.append(
            {
                'appid': appid,
                'name': _text(getattr(bot, 'name', '')) or appid,
                'enabled': True,
                'running': True,
                'ready': getattr(bot, 'sender', None) is not None,
            }
        )
    return bots


def _bot_sender(appid):
    appid = _text(appid)
    if not appid:
        raise PanelError('缺少机器人 appid')
    app = get_app()
    bot = app.get_bot(appid) if app is not None else None
    if bot is None:
        raise PanelError(f'机器人未运行：{appid}', 409)
    sender = getattr(bot, 'sender', None)
    if sender is None:
        raise PanelError(f'机器人发送器未就绪：{appid}', 409)
    return sender


def _strategy_response(strategies, error=None, next_cursor=''):
    data = {
        'strategies': strategies,
        'next_cursor': next_cursor,
        'count': len(strategies),
    }
    if error:
        data['warning'] = _error_text(error)
    return data


def _image_response(images, error=None, next_cursor=''):
    data = {
        'images': images,
        'next_cursor': next_cursor,
        'count': len(images),
    }
    if error:
        data['warning'] = _error_text(error)
    return data


def register(ctx, module):
    @_wrap
    async def get_config(request):
        return _ok({'config': module._config_snapshot(), 'bots': _bot_list()})

    @_wrap
    async def save_config(request):
        payload = await _json_body(request)
        return _ok({'config': module._update_config(payload), 'bots': _bot_list()})

    @_wrap
    async def get_strategies(request):
        sender = _bot_sender(request.query.get('appid'))
        if _as_bool(request.query.get('all'), False):
            strategies, error = await module._get_all_group_join_approval_strategies(
                sender, return_error=True,
            )
            if error and not strategies:
                raise PanelError(_error_text(error), 502)
            return _ok(_strategy_response(strategies, error))
        cursor = _text(request.query.get('cursor'))
        limit = _as_int(request.query.get('limit'), 20)
        page, error = await module._get_group_join_approval_strategies(
            sender, cursor=cursor, limit=limit, return_error=True,
        )
        if error:
            raise PanelError(_error_text(error), 502)
        return _ok(
            _strategy_response(
                page.get('strategies') or [],
                next_cursor=page.get('next_cursor') or '',
            )
        )

    @_wrap
    async def create_strategy(request):
        payload = await _json_body(request)
        sender = _bot_sender(payload.get('appid'))
        groups = _split_values(payload.get('groups'))
        if not groups:
            raise PanelError('关联群不能为空')
        group_type = _text(payload.get('group_type') or 'id').lower()
        kwargs = {
            'is_enable': 'on' if _as_bool(payload.get('is_enable'), True) else 'off',
            'expire_at': _text(payload.get('expire_at')),
            'remark': _text(payload.get('remark')),
        }
        if group_type in ('openid', 'openids', 'group_openid', 'group_openids'):
            kwargs['group_openids'] = groups
        else:
            kwargs['group_ids'] = groups
        strategy, error = await module._create_group_join_approval_strategy(
            sender, return_error=True, **kwargs,
        )
        if error:
            raise PanelError(_error_text(error), 502)
        return _ok({'strategy': strategy})

    @_wrap
    async def update_strategy(request):
        payload = await _json_body(request)
        sender = _bot_sender(payload.get('appid'))
        strategy_id = _text(payload.get('strategy_id'))
        values = {}
        if 'is_enable' in payload:
            values['is_enable'] = 'on' if _as_bool(payload.get('is_enable'), False) else 'off'
        if 'expire_at' in payload:
            values['expire_at'] = _text(payload.get('expire_at'))
        if 'remark' in payload:
            values['remark'] = _text(payload.get('remark'))
        if 'group_action' in payload:
            action = payload.get('group_action')
            if not isinstance(action, dict):
                raise PanelError('group_action 必须是对象')
            values['group_action'] = action
        if not values:
            raise PanelError('没有可修改的字段')
        data, error = await module._update_group_join_approval_strategy(
            sender, strategy_id, return_error=True, **values,
        )
        if error:
            raise PanelError(_error_text(error), 502)
        return _ok({'strategy': data})

    @_wrap
    async def delete_strategy(request):
        payload = await _json_body(request)
        sender = _bot_sender(payload.get('appid'))
        success, response = await module._delete_group_join_approval_strategy(
            sender, payload.get('strategy_id'),
        )
        if not success:
            raise PanelError(_error_text(response), 502)
        return _ok({'response': response})

    @_wrap
    async def execute_strategy(request):
        payload = await _json_body(request)
        sender = _bot_sender(payload.get('appid'))
        success, response = await module._execute_group_join_approval_strategy(
            sender, payload.get('strategy_id'),
        )
        if not success:
            raise PanelError(_error_text(response), 502)
        return _ok({'response': response})

    @_wrap
    async def update_whitelist(request):
        payload = await _json_body(request)
        sender = _bot_sender(payload.get('appid'))
        users = _split_values(payload.get('whitelist_users'))
        if not users:
            raise PanelError('白名单号码不能为空')
        data, error = await module._update_group_join_approval_strategy_whitelist(
            sender,
            payload.get('strategy_id'),
            payload.get('op'),
            users,
            return_error=True,
        )
        if error:
            raise PanelError(_error_text(error), 502)
        return _ok({'strategy': data})

    @_wrap
    async def _get_whitelist_records(request):
        strategy_id = _text(request.query.get('strategy_id'))
        if not strategy_id:
            raise PanelError('缺少 strategy_id')
        users = module._get_whitelist_records(strategy_id)
        return _ok({'strategy_id': strategy_id, 'users': users, 'count': len(users)})

    @_wrap
    async def get_images(request):
        sender = _bot_sender(request.query.get('appid'))
        if _as_bool(request.query.get('all'), False):
            images, error = await module.get_all_media_images(sender, return_error=True)
            if error and not images:
                raise PanelError(_error_text(error), 502)
            return _ok(_image_response(images, error))
        cursor = _text(request.query.get('cursor'))
        page, error = await module.get_media_images(
            sender, cursor=cursor, return_error=True,
        )
        if error:
            raise PanelError(_error_text(error), 502)
        return _ok(
            _image_response(
                page.get('images') or [],
                next_cursor=page.get('next_cursor') or '',
            )
        )

    @_wrap
    async def upload_image(request):
        content_type = _text(request.content_type).lower()
        if content_type.startswith('multipart/'):
            appid = ''
            source = None
            file_name = ''
            reader = await request.multipart()
            async for part in reader:
                if part.name == 'appid':
                    appid = _text(await part.text())
                elif part.name == 'url':
                    source = _text(await part.text())
                elif part.name == 'file_name':
                    file_name = _text(await part.text())
                elif part.name == 'file':
                    data = await part.read()
                    if data:
                        source = data
                        if part.filename and not file_name:
                            file_name = part.filename
        else:
            payload = await _json_body(request)
            appid = payload.get('appid')
            source = payload.get('url')
            file_name = _text(payload.get('file_name'))
        if not source:
            raise PanelError('缺少图片文件或 URL')
        sender = _bot_sender(appid)
        image, error = await module._upload_media_image(
            sender, source, file_name=file_name or None, return_error=True,
        )
        if error:
            raise PanelError(_error_text(error), 502)
        return _ok({'image': image})

    @_wrap
    async def delete_image(request):
        payload = await _json_body(request)
        sender = _bot_sender(payload.get('appid'))
        success, response = await module._delete_media_image(
            sender, payload.get('image_id'),
        )
        if not success:
            raise PanelError(_error_text(response), 502)
        return _ok({'response': response})

    register_page(
        key=PAGE_KEY,
        label='审核策略与素材管理',
        source='module',
        source_name='qq_group_tools',
        html_file=ctx.get_resource_path('assets/panel.html'),
        icon='people',
    )
    register_route('GET', f'{_ROUTE_PREFIX}/config', get_config)
    register_route('POST', f'{_ROUTE_PREFIX}/config', save_config)
    register_route('GET', f'{_ROUTE_PREFIX}/strategies', get_strategies)
    register_route('POST', f'{_ROUTE_PREFIX}/strategies/create', create_strategy)
    register_route('POST', f'{_ROUTE_PREFIX}/strategies/update', update_strategy)
    register_route('POST', f'{_ROUTE_PREFIX}/strategies/delete', delete_strategy)
    register_route('POST', f'{_ROUTE_PREFIX}/strategies/execute', execute_strategy)
    register_route('POST', f'{_ROUTE_PREFIX}/strategies/whitelist', update_whitelist)
    register_route('GET', f'{_ROUTE_PREFIX}/strategies/whitelist', _get_whitelist_records)
    register_route('GET', f'{_ROUTE_PREFIX}/images', get_images)
    register_route('POST', f'{_ROUTE_PREFIX}/images/upload', upload_image)
    register_route('POST', f'{_ROUTE_PREFIX}/images/delete', delete_image)


def unregister():
    unregister_page(PAGE_KEY)
    for method, path in _ROUTES:
        unregister_route(method, path)
