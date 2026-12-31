# QQ 频道适配模块

在模块管理中启用「频道事件适配」，然后打开「频道适配」页面，选择要操作的 QQ 机器人。管理员可以在这里查频道、子频道和成员，查看 QQ 授予机器人的接口权限。插件可以通过 `channel_adapter` 订阅频道事件、回复消息和调用频道 API。

## 在面板里查询

| 你手上的信息 | 使用入口 | 操作 |
| --- | --- | --- |
| 频道名称，或想浏览机器人加入的频道 | 频道目录 | 选择机器人，按名称搜索或按子频道类型、数据来源筛选。展开频道可查看子频道并复制 ID。 |
| 频道 ID（`guild_id`） | 按 ID 查询 | 填写频道 ID，点击「查询资料」。面板先确认该频道在所选机器人的频道列表中。 |
| 频道 ID 和成员 ID | 按 ID 查询 | 同时填写两个 ID，只查这名成员。身份组名称取自该频道的身份组列表。 |
| 子频道 ID（`channel_id`） | 子频道查询 | 先点「获取全部子频道列表」。目录完整加载后，输入子频道 ID 并查询。换机器人后使用新机器人的目录。 |
| 要调整指令、主人、事件日志或快照 | 模块配置 | 修改相应设置。快照开关对所有机器人生效。 |

**频道目录。** 勾选「同时查询接口」会把 QQ 返回的数据与本地快照合并。关闭后只浏览快照。「仅本地快照」表示本次接口结果中没有该条目，单凭这一项无法判断机器人是否已退出。目录按频道分页，可选每页 10、20、50 或 100 个频道。

**查询结果。** 展开某组数据可以查看字段。成员列表每页取 10 人，第一次翻到下一页时用上一页末位成员的 ID 继续查询；返回已读页时复用页面数据。子频道查询还会按类型读取精华消息、语音子频道在线人数或论坛帖子。每组结果都可以查看和复制原始 JSON。

**导航位置。** 页面可用宽度大于 900 CSS 像素时，导航在左侧竖排；宽度小于或等于 900 时，导航在顶部横排。嵌入管理面板时，以嵌入页面的宽度为准。

## 怎样判断接口有无授权

在查询结果中展开「接口权限」。未授权项排在列表最前面，有浅红底和「未授权」字样；授权项使用默认样式。排序在分页前完成，复制原始 JSON 时保留 QQ 返回的顺序。

调用 `/guilds/{guild_id}/…` 或 `/channels/{channel_id}/…` 下的受控接口时，模块先取当前机器人在所属频道的权限清单。权限项的 HTTP 方法和路径模板都匹配，并且 `auth_status` 为 `1`，才会发出目标请求。清单缺项、权限未开通或无法确定子频道归属时，该项会跳过。同一查询中可读取的数据仍可单独查看。

| 情况 | 模块行为 |
| --- | --- |
| 首次读取 | 调用 `GET /guilds/{guild_id}/api_permission`。同一机器人、同一频道的并发读取共用一次请求。 |
| 读取成功 | 清单在内存中缓存 60 秒。期间的成员分页、身份组等请求各自检查同一份清单。到期后由下一次请求刷新。 |
| 清单请求返回平台错误、超时或格式异常 | 跳过目标请求，暂存失败结果 5 秒。下次重试时重新取清单。 |
| 机器人重新加入频道 | 使用新的加入状态，重新读取权限。 |
| 清单允许，实际调用仍被 QQ 拒绝 | 本次调用返回平台错误。单个接口的拒绝不会被写成永久标记。频道详情命中既有的整频道暂停条件时，等待机器人重新加入后恢复。 |

管理员刚在 QQ 调整授权时，面板可能仍显示缓存期内的结果。机器人主人决定谁能执行插件指令；QQ 接口授权决定机器人能否在目标频道完成操作。主人调用接口也要经过这两层检查。

## 分清频道、子频道和群的 ID

| 标识 | 从哪里取 | 用在哪里 |
| --- | --- | --- |
| `guild_id` | 频道事件或频道列表 | 频道资料、成员、身份组、接口权限 |
| `channel_id` | 子频道事件或子频道列表 | 向子频道发送消息、读取精华或帖子 |
| `group_openid` | QQ 群消息或群交互事件 | 群消息和 `/v2/groups/{group_openid}/…` 下的群媒体上传 |
| 私信会话 `guild_id` | `create_dm` 的返回值 | `/dms/{guild_id}/messages` 下的频道私信 |

遇到 `POST /v2/groups/…/upload_prepare` 返回 `11255 / 40011028`，先核对路径中的目标是否来自当前机器人的群 OpenID，再对照同一时间的事件类型和发送日志。这个路径表明实际调用了群上传接口，仅凭错误码无法确定发起插件或认定群已注销。子频道发图走 `POST /channels/{channel_id}/messages`，图片 URL 使用 `image`，本地文件或字节使用 `file_image`。

## 配置指令与事件

模块设置保存在 `data/config.yaml`。常用的指令和主人设置可在「模块配置」里维护。

| 设置 | 用途 |
| --- | --- |
| `channel_commands.enabled`、`prefixes` | 启用频道指令并设置前缀。默认前缀为 `/`。普通子频道消息可直接匹配指令。 |
| `channel_commands.at_without_prefix`、`only_channel_handlers` | 控制 @ 机器人等场景能否省略前缀，以及是否只匹配声明 `channel_only=True` 的处理器。 |
| `channel_commands.denied_reply` | 主人指令被拒绝时的提示。留空可静默处理。 |
| `owner_ids` | 以机器人 appid 分组维护主人。`*` 组对所有机器人生效。频道主、管理员身份不会自动获得机器人主人权限。 |
| `dispatch_to_plugins`、`enhance_channel_mentions` | 控制频道事件分发和频道消息的 @ 信息补全。 |
| `snapshots_enabled`、`persist_snapshots` | 控制频道快照采集和磁盘保存。快照可用于显示频道名称和头像。 |
| `log_show_name`、`log_show_channel_name` | 选择事件日志中是否显示成员名和频道名。 |
| `default_appid` | 为没有显式指定机器人、也没有事件上下文的调用设置默认机器人。 |

需要接收频道成员变更或表态事件时，在目标机器人的 `websocket` 配置中开启 `subscribe_channel_events`。私域事件按 `auto_private_intents` 尝试订阅；开放论坛和音视频成员进出分别由 `subscribe_open_forum_events`、`subscribe_audio_live_events` 控制。网关事件订阅和 HTTP 接口授权分别生效。

## 插件接入

下面的指令在收到子频道消息时查询当前频道名称，并回复到触发消息的子频道。传入 `event.appid` 可以明确使用哪台机器人。

```python
from core.application import get_app
from core.plugin.decorators import handler
from modules.channel_adapter.events import SUBCHANNEL_MESSAGE_EVENTS


@handler(r'^频道名称$', channel_only=True, event_types=SUBCHANNEL_MESSAGE_EVENTS)
async def channel_name(event, match):
    adapter = get_app().module_manager.get('channel_adapter')
    guild = await adapter.api.fetch_guild(event.guild_id, appid=event.appid)
    await adapter.reply(event, guild.get('name') or event.guild_id)
```

- **事件订阅**。`SUBCHANNEL_MESSAGE_EVENTS` 包含子频道消息，`CHANNEL_MESSAGE_EVENTS` 还包含频道私信。生命周期处理器应通过 `event_types` 显式订阅所需事件，如 `GUILD_CREATE`、`CHANNEL_UPDATE`、`GUILD_MEMBER_REMOVE`。归一化字段可从 `event.guild_id`、`event.channel_id`、`event.user_id` 等属性读取，原始载荷在 `event.raw`。完整事件集合见 [events.py](events.py)。
- **消息回复**。子频道消息使用 `await adapter.reply(event, text)` 或 `await adapter.send_image(event, image)`，模块会附加被动回复标识。直接使用 `api.send_channel_message` 时，可以通过 `adapter.passive_ids(event)` 获取标识。
- **资料来源**。`get_guild`、`get_channel` 和 `list_channel_snapshots` 读取本地快照。`probe_guild`、`probe_channel` 查询平台资料。直接查询子频道前，可先用 `fetch_guild_channels` 读取所属频道的子频道列表，让模块确定归属。
- **错误处理**。`ChannelPermissionUnavailable` 表示预检跳过，`GuildAccessPaused` 表示该机器人在此频道已暂停获取数据。`ChannelAPIError` 带有平台返回的 `code`、`data` 以及本次请求的方法和路径。

### 常用 API 入口

下列异步方法均从 `adapter.api` 调用。完整参数和返回处理见 [api.py](api.py)。

| 操作 | 常用方法 |
| --- | --- |
| 机器人与频道目录 | `fetch_bot_profile`、`fetch_all_bot_guilds`、`fetch_guild`、`fetch_guild_channels` |
| 子频道管理 | `fetch_channel`、`create_guild_channel`、`update_channel`、`delete_channel` |
| 消息、图片与私信 | `fetch_channel_message`、`send_channel_image`、`recall_channel_message`、`create_dm`、`send_dm` |
| 成员与身份组 | `fetch_guild_members`、`fetch_guild_member`、`fetch_guild_roles`、`fetch_role_members`、`add_guild_member_role` |
| 权限与发言 | `fetch_bot_api_permissions`、`create_api_permission_demand`、`fetch_channel_member_permissions`、`fetch_message_setting`、`mute_guild_member` |
| 子频道内容与交互 | `fetch_pinned_messages`、`fetch_threads`、`fetch_online_nums`、`add_reaction`、`acknowledge_interaction` |
| 指令面板 | `fetch_command_panels`、`create_command_panel`、`update_command_panel`、`delete_command_panel` |

## Web 路由

以下为本机管理面板路由，共用前缀 `/api/ext/channel-adapter`。读取目录和资料时传入所选机器人的 `appid`。

| 请求 | 用途 |
| --- | --- |
| `GET /channels?appid=…&live=1` | 获取目录。`live=0` 时只取本地快照。 |
| `GET /guild?appid=…&guild_id=…` | 按频道 ID 获取资料。附加 `member_id` 查单个成员，附加 `after` 读取成员下一页。 |
| `GET /subchannel?appid=…&load=1` | 获取该机器人全部子频道，建立查询目录。 |
| `GET /subchannel?appid=…&channel_id=…` | 从已加载目录确认子频道归属，再查询资料。 |
| `GET /config`、`POST /config` | 读取或保存模块配置。 |
