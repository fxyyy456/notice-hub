# noticehub 网页接口

所有 `/api/*` 接口要求网页 Cookie 或 `Authorization: Bearer <网页令牌>`。POST 另要求 `X-NOTICEHUB: 1`，请求体为 JSON 对象。不是 NapCat 的上报令牌。

失败返回 `{ "ok": false, "error": "发生的问题及下一步操作" }`，输入错误为 400，记录不存在为 404，删除关联原文等业务冲突为 409。所有 ID 校验均在服务端执行。

## 待办

| 方法 | 地址 | 请求 | 结果 |
| --- | --- | --- | --- |
| GET | `/api/tasks?status=open` | status 可为 open / done / all | `{tasks:[...]}` |
| POST | `/api/tasks` | summary、deadline、category | `{ok:true,task}` |
| POST | `/api/tasks/<id>/update` | summary、deadline、category | `{ok:true,task}` |
| POST | `/api/tasks/<id>/pin` | pinned，严格布尔值 | `{ok:true,task}` |
| POST | `/api/tasks/<id>/done` | 空对象 | `{ok:true,task}` |
| POST | `/api/tasks/<id>/reopen` | 空对象 | `{ok:true,task}` |
| POST | `/api/tasks/<id>/delete` | 空对象 | `{ok:true}` |
| POST | `/api/tasks/bulk` | ids，1–200 个正整数；action 为 done / reopen / delete | `{ok:true,count}` |

summary 去两端空白后须为 1–200 字。deadline 可为空，或不含时区的本地日期时间，例如 `2026-12-08T18:00`；保存后统一含秒。category 为 action / urgent / info。编辑接口提交完整表单，不是局部 PATCH。

任务包含原有字段及 `source_text`、`pinned`（0 / 1）。手工新建的 method 为 manual，group_id 为 manual。完成自动取消置顶，恢复不重新置顶。批量操作先检查所有 ID，再在同一事务内修改；任何一条不存在则全部不修改。重复 ID 只计一次，已处于目标状态的任务仍视为已核对。

## 收件箱

`GET /api/messages?verdict=all&q=关键词&group=群号&limit=20&offset=0`

- verdict 为 all / pending / task / silent，省略时仍默认 silent。
- q 在正文和发送者中做字面子串搜索，`%`、`_` 没有通配符含义，区分英文字母大小写。
- group 为精确群号；limit 为 1–200，offset 为非负整数。
- 返回 `{messages,total,groups}`。groups 为全库来源群号，messages 按时间倒序和 msg_id 稳定排序，每条带 `task_id`（没有关联时为 null）。

`POST /api/messages/promote`：提交 `{msg_id,summary,deadline,category}`，返回 `{ok:true,task,created}`。同消息已有任务时返回原任务，created=false，不覆盖编辑、不恢复已完成任务。不存在消息返回 404。

`POST /api/messages/delete`：提交 `{ids:[消息ID,...]}`，1–200 条。在同一事务检查存在性和任务关联；任意一条有关联任务则返回 409，全部不删除。成功返回 `{ok:true,count}`。

## 消息来源

`GET /api/sources` 返回 `{sources:[...],local:boolean}`。来源 ID 为 wechat / dingtalk / chaoxing，安全视图含 enabled、groups、interval、has_key、has_salt、has_cookie、state、last_error、last_sync、last_count、message；path 与 uid 仅本机返回。密钥、salt 与 Cookie 永不回显。

以下 POST 仅本机已鉴权请求可用，另需 `{confirm:true}` 表示只读取本人账号／指定本机数据：

| 地址后缀（前缀 `/api/sources/<id>/`） | 输入 | 返回 |
| --- | --- | --- |
| `test` | 表单配置 | `{ok:true,message}`，实际读库或校验登录后返回 |
| `groups` | 表单配置 | `{ok:true,groups:[{id,name}]}` |
| `settings` | 表单配置 | `{ok:true,source:安全视图}`，仅表示保存 |
| `sync` | confirm | `{ok:true,count}`，实际成功入库的新消息数量 |
| `clear` | confirm | `{ok:true,source:安全视图}`，关闭来源、删除凭据和断点，保留消息任务 |

配置字段：enabled 布尔，groups 原始群／课程 ID 字符串数组（最多 200 项），interval 整数秒，path、key、uid、salt、cookie 字符串。空凭据保留已保存值，彻底清除需单独接口。微信／钉钉间隔至少 30 秒，学习通至少 1800 秒。启用要求完整凭据且至少一项订阅。测试和读取列表不要求先启用。同步中返回 409；同来源手动同步至少间隔 10 秒。

消息与任务增加 `source`、`group_name`。QQ 旧消息保持原 ID；其他平台的群 ID 如 `wechat:原群ID`，消息 ID 同样按平台隔离。手动表单与群列表使用的是不带平台前缀的原始 ID。

消息列表支持 `source=qq|wechat|dingtalk|chaoxing|manual`，省略表示所有来源；额外返回 `scopes:[{id:实际group_id,source,name}]` 供界面显示。原 groups 列表仍保留。

远程来源操作、演示模式真实读取返回 403；缺确认／配置不合法或读取失败为 400。库格式、坏密钥、网络、登录和课程权限等错误提供不同提示，不包含凭据或个人路径。

## 其他

- `GET /api/status`：原计数、窗口、模型状态，加只读 `groups` 白名单；不含令牌。
- `POST /api/tick`：原窗口处理，不等同于单消息手动转换。
- `GET /api/digests?limit=30`：原摘要记录，最多 200 条。
- `GET /api/llm-settings`、`POST /api/llm-settings`、`POST /api/llm-test`、`POST /api/llm-clear`：沿用模型配置接口，API Key 不回显。
- `GET /api/calendar-url`：返回私密订阅 path；不要记录到日志或公开截图。
- `GET /calendar.ics`：支持 Cookie、Bearer 或日历专用查询 token；读取当前未完成任务。
- `GET /static/app.css`、`/static/app.js` 与 `/static/sources.js`：只提供固定白名单资源，同样要求网页鉴权，不支持任意路径文件访问。
