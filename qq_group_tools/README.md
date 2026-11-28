# 审核策略与素材管理模块

通过 `before_event` Hook 接管机器人主人指令，提供入群自动审批策略查询与 Markdown 图片素材管理。策略由模块自身处理；其他插件只能调用素材查询与引用接口。模块在 Web 面板中提供可视化管理页面。

## 启用

1. 在 Web 面板的「模块管理」中启用「审核策略与素材管理」。
2. 把使用者加入 `config/bot.yaml` 中对应机器人的 `owner_ids`。
3. 可选编辑 `modules/qq_group_tools/data/config.yaml` 调整指令前缀和权限提示。

## Web 面板

模块启用后会在 Web 面板的「模块管理」中注册「审核策略与素材管理」页面（路由前缀 `/api/ext/qq-group-tools`），页面包含四个标签：

- 审批策略：选择运行中的 QQ 机器人后创建、编辑、启用/停用、立即执行、删除策略，并维护白名单。
- 图片素材：上传本地图片或图片 URL，查看素材列表，一键复制素材 ID 或引用，并支持删除素材。
- 指令配置：调整指令前缀、是否允许 @机器人或私聊省略前缀，以及非机器人主人的回复文案。
- 指令说明：以表格列出当前所有可用指令及详细说明，包括参数、别名和白名单号码校验规则。

面板只读取模块自己的 `data/config.yaml`，策略与素材操作复用当前机器人的 `MessageSender`。

## 指令

| 指令 | 说明 |
| --- | --- |
| `入群审批策略` | 查询第一页策略，默认 20 条；表格展示并内联查看、修改白名单操作入口 |
| `入群审批策略 50` | 指定单页数量，范围 1 到 50 |
| `入群审批策略 全部` | 遍历分页并汇总全部策略 |
| `白名单 <策略ID> add <QQ号...>` | 向策略批量新增白名单号码，号码需为 5-12 位数字且不以 0 开头（也可点击策略表格操作列的「添加」内联指令） |
| `白名单 <策略ID> del <QQ号...>` | 从策略批量移除白名单号码，移除前检查号码是否已存在于本地白名单记录（也可点击策略表格操作列的「删除」内联指令） |
| `查看白名单号码 <策略ID>` | 读取本地记录并以 Markdown 表格返回该策略的白名单号码 |
| `查看白名单号码` | 读取本地记录并以 Markdown 表格汇总所有策略的白名单号码 |
| `素材列表` | 表格展示缩略图、引用入口、文件名、创建时间、过期时间与操作 |
| `素材列表 <游标>` | 按 `next_cursor` 查询下一页 |
| `素材列表 全部` | 遍历分页并汇总全部素材，表格按消息长度自动截断 |
| `素材引用 <image_id>` | 直接返回素材的可复制引用 |
| `素材上传 <URL 或本地路径>` | 上传图片并返回 `qqbot-media://` 引用 |
| `素材上传` | 附带一张图片发送，直接上传该附件 |
| `素材删除 <image_id>` | 删除素材并释放额度 |

群聊普通消息需要带 `/` 前缀；群聊 @机器人 和私聊可省略前缀。所有指令仅机器人主人可用。

## 插件调用

策略由本模块处理，第三方插件只允许调用素材查询与引用接口。其他插件按官方模块调用示例取得模块实例，再调用素材查询方法。模块未启用或加载失败时 `get()` 返回 `None`，调用方必须自行降级。示例中带 `return_error=True` 的调用返回 `(数据, 错误)`，错误为 `None` 表示成功；未传入时直接返回数据。

模块 key 就是 `modules/` 下的目录名，本模块为 `qq_group_tools`；不要把实例缓存到模块级变量，也不要绕过 `module_manager` 直接导入或实例化模块。策略、配置与上传/删除相关的下划线方法仅供模块指令和 Web 面板内部使用，第三方插件不要调用。

```python
from core.application import get_app

# 模块可能未启用，取不到实例时直接跳过；event 由调用方插件提供
app = get_app()
tools = app.module_manager.get('qq_group_tools') if app else None
if tools is not None:
    # 分页查询素材，返回 (单页数据, 错误)，单页数据含 images 与 next_cursor
    page, error = await tools.get_media_images(event.sender, return_error=True)
    # 全量查询会自动翻页，未传 return_error 时直接返回素材列表
    images = await tools.get_all_media_images(event.sender)

    # 按 image_id 查找单个素材；reference_only=True 时直接返回引用
    image, error = await tools.get_media_image(event.sender, 'image_id', return_error=True)

    # 格式化素材列表，返回可直接交给 event.reply 的多行文本
    lines = tools.format_images(images)
else:
    page = images = image = None  # 模块未启用或加载失败，调用方自行降级
```

### 素材方法示例

以下代码放在插件 `@handler` 处理函数内。`event.sender` 决定使用的机器人，返回的素材引用与当前机器人绑定，换机器人使用时需要重新上传。模拟返回中的 `url` 就是 `qqbot-media://image/v1/...` 引用，省略号表示实际字符串更长；`expires_at` 为 Unix 秒，示例 `1803483246` 对应 `2027-02-24 15:34:06`。

#### 1. get_media_images：分页查询

```python
page, error = await tools.get_media_images(
    event.sender, cursor='', return_error=True,
)
```

模拟返回：

```python
page = {
    'images': [
        {
            'image_id': '102000043_95cbfd3866f02365',
            'file_name': '1000111108.jpg',
            'url': 'qqbot-media://image/v1/oc1u9VxGk8-82cW...',
            'expires_at': 1803483246,
        },
    ],
    'total': 1,
    'next_cursor': '',
}
error = None
```

#### 2. get_all_media_images：全量查询

```python
images, error = await tools.get_all_media_images(event.sender, return_error=True)
```

模拟返回：

```python
images = [
    {
        'image_id': '102000043_95cbfd3866f02365',
        'file_name': '1000111108.jpg',
        'url': 'qqbot-media://image/v1/oc1u9VxGk8-82cW...',
        'expires_at': 1803483246,
    },
]
error = None
```

未传 `return_error` 时直接返回列表。发送其中一张：

```python
if images and images[0].get('url'):
    await event.reply(f'![素材 #320px #320px]({images[0]["url"]})', msg_type=2)
```

生成带缩略图、可复制 ID 和引用入口的表格（超出长度自动截断）：

```python
blocks = tools.format_images(images, markdown=True)
await event.reply(f'**本页 {len(images)} 张素材**\n\n' + '\n\n'.join(blocks), msg_type=2)
```

表格的「操作」列将 `<qqbot-cmd-input>` 内联，`text` 为 URL 编码后的 `素材删除 <image_id>`，`show` 为「删除素材」；点击后把删除指令插入输入框。引用列在引用不超过 100 字符时插入完整引用；引用较长时插入 `素材引用 <image_id>` 指令，发送后返回可复制的引用。

```html
<qqbot-cmd-input text="%E7%B4%A0%E6%9D%90%E5%88%A0%E9%99%A4%20102000043_95cbfd3866f02365" show="%E5%88%A0%E9%99%A4%E7%B4%A0%E6%9D%90" reference="false" />
<qqbot-cmd-input text="qqbot-media://image/v1/demo" show="%E5%A4%8D%E5%88%B6%E5%BC%95%E7%94%A8" reference="false" />
```

#### 3. get_media_image：按 image_id 查找

```python
image, error = await tools.get_media_image(
    event.sender, '102000043_95cbfd3866f02365', return_error=True,
)
```

模拟返回：

```python
image = {
    'image_id': '102000043_95cbfd3866f02365',
    'file_name': '1000111108.jpg',
    'url': 'qqbot-media://image/v1/oc1u9VxGk8-82cW...',
    'expires_at': 1803483246,
}
error = None
```

只需要引用时传 `reference_only=True`，直接拿到 `qqbot-media://` 字符串：

```python
reference, error = await tools.get_media_image(
    event.sender, '102000043_95cbfd3866f02365',
    reference_only=True, return_error=True,
)
```

模拟返回：

```python
reference = 'qqbot-media://image/v1/oc1u9VxGk8-82cW...'
error = None
```

找不到时：

```python
reference = None
error = {'message': '未找到素材：102000043_xxx', 'code': -1}
```

官方接口不提供按 ID 查询素材，`get_media_image` 会遍历素材分页并匹配 `image_id`；已知引用时直接使用 `url` 能省去遍历请求。

按 `next_cursor` 翻页时，把上一页返回的 `next_cursor` 传给 `cursor`，为空表示没有下一页。

### 并发与缓存

素材按机器人缓存 `image_id -> 素材` 快照，命中时是字典查找，适合每秒上百次的读取。单个机器人最多 100 张素材，快照内存很小。

- 快照有效期按 Unix 秒记录，默认 30 秒；每次成功命中都会把有效期顺延 30 秒（滑动过期），持续有访问时不会触发刷新。
- 快照过期后由第一个未命中请求触发刷新，其他并发请求等待同一结果，不会重复拉取。
- 上游列表失败时快照只保留 2 秒，并且不随访问顺延，故障恢复后能立即重新拉取。
- 上传成功后清空该机器人快照，删除成功后移除对应条目。
- 缓存按机器人 appid 区分，不同机器人各自维护自己的快照。

需要绕过缓存读取最新数据时，调用 `get_media_images` 直接分页拉取。


## 与其他模块和插件共存

- Hook 优先级为 1000，其他模块优先处理事件。
- 只在指令完整匹配时接管事件，未匹配的消息原样放行。
- 已启用插件声明了相同指令正则时，本模块自动让出该事件。
- 不修改全局配置、其他模块配置或插件状态。

## 配置

```yaml
# 审核策略与素材管理模块配置
prefixes:  # 指令前缀列表
  - /
at_without_prefix: true  # 群聊 @机器人 和私聊是否允许省略前缀
denied_reply: 仅机器人主人可用  # 非主人触发指令时的回复；留空则不回复
```

## 说明

- 新增白名单号码需为 5-12 位数字且不以 0 开头，不符合格式的号码会在调用接口前被拒绝。
- 移除白名单号码时先检查本地白名单记录：号码不在记录中会提示「白名单中不存在」，已存在的号码（包括历史遗留的非标准号码）可以直接移除。
- 官方接口只返回 `whitelist_user_count`，不返回具体号码；模块会把经过本模块增删的白名单号码记录到 `data/whitelist_records.json`，策略删除时同步移除对应记录；`查看白名单号码` 指令只读取这份本地记录。
- 素材有效期由服务端维护：`expires_at` 是 Unix 秒，引用被使用后服务端会自动顺延；模块只读取并展示该值，素材缓存自身的滑动过期与它相互独立。
- 图片限制为 1 字节至 10 MB，支持 PNG、JPEG、GIF 和 WebP。
- 每个机器人最多保存 100 张有效素材，满额时上传会自动清理最早上传的一张。
- 本地路径以框架工作目录为基准；相对路径请确认指向可读取的图片文件。
