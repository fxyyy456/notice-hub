# noticehub · 群通知待办工具

把群通知整理成待办，并通过网页和日历查看。支持 QQ OneBot 上报，以及手动配置的微信、钉钉本地库和学习通 Cookie 读取。后端使用 Python 标准库和 SQLite，前端为原生 HTML/CSS/JavaScript，无需 npm 或构建步骤。

## 先体验：不需要 QQ 或模型密钥

安装 **Python 3.10 或以上版本**后，在解压目录运行：

```bash
python demo.py
```

Windows 也可以双击 **`运行演示.cmd`**。演示默认打开 `127.0.0.1:9766`，自动生成 QQ、微信、钉钉和学习通的虚构消息，展示规则处理、收件箱、待办、置顶和月历。这些来源标签不代表已连接真实账号。启动后会打印带临时访问凭据的网址；浏览器没有自动打开时，复制该完整网址。

演示不读取真实群配置或 API Key，不连接 QQ，不调用模型。数据保存在独立临时目录，按 Ctrl+C 正常退出后清除。端口被占用时可用 `python demo.py --port 9767`，也可以用 `--no-open` 只打印网址。

## 接入自己的群

### 1. 配置并启动

Windows：复制 `start-noticehub.cmd.example` 为 **`start-noticehub.cmd`**，填写 `NOTICEHUB_TOKEN`（随机上报令牌）和 `NOTICEHUB_GROUPS`（群白名单），再双击 **`启动服务.cmd`**。

启动器优先使用配置中的 `NOTICEHUB_PYTHON`，其次查找本目录 `.venv`、`py -3` 或 PATH 中的 Python。没有可用解释器时会说明原因，不会报告成功。停止请双击 **`停止服务.cmd`**。静默入口为 `scripts/open-noticehub.vbs` 和 `scripts/stop-noticehub.vbs`。

命令行也可以启动。PowerShell 示例：

```powershell
$env:NOTICEHUB_TOKEN = "替换为自行生成的随机令牌"
$env:NOTICEHUB_GROUPS = "10001"
python main.py run
```

macOS / Linux 示例：

```bash
export NOTICEHUB_TOKEN='替换为自行生成的随机令牌'
export NOTICEHUB_GROUPS='10001'
python3 main.py run
```

日志会打印网页和日历地址。**用带 `?token=` 的完整网页地址首次访问**，服务会换成 HttpOnly Cookie，再从地址栏移除令牌。正常服务默认端口为 **9765**，与演示端口不同。

### 2. 配置 NapCat

本包不包含 NapCat，需自行安装与登录。NapCat 是第三方 QQ 客户端，存在账号风控风险，建议使用测试小号。

在 OneBot 配置中增加 HTTP 客户端，替换 token 为自己的 `NOTICEHUB_TOKEN`：

```json
{"name":"noticehub","enable":true,"url":"http://127.0.0.1:9765/onebot/event","messagePostFormat":"array","reportSelfMessage":false,"token":"替换为自己的上报令牌","debug":false}
```

支持 OneBot 请求体 HMAC-SHA1 签名、Bearer 或 `access_token`。白名单外的群不会入库，群号未配置则拒绝启动，不会降级为接收所有群。

## 微信、钉钉与学习通

三类来源均在「基础设置」手动配置，默认关闭；**空订阅列表不接收任何群／课程**。

- 微信：指定 `db_storage` 目录与 64 位十六进制密钥，测试后读取群列表、选择订阅并启用。
- 钉钉：指定 `dingtalk.db` 路径，提供派生 AES 密钥或 UID 与 salt，再选择订阅群。
- 学习通：导入本人已登录网页的 Cookie，验证后选择课程，同步通知及未提交未过期作业。

不自动取微信密钥、不搜寻钉钉账号、不读取浏览器 Cookie，也不代替网页登录。微信、钉钉的加密库读取以 Windows 为正式支持平台；学习通 Cookie 读取可跨平台。各来源消息进入同一收件箱、待办和日历，来源可筛选。

详见 **[三源配置与风险说明](docs/sources.md)**。只用新来源时可设置 `NOTICEHUB_QQ_ENABLED=0`，不再要求配置 QQ 群号与上报令牌。

## 网页功能

- **待办清单**：今日到期、逾期、未完成数量与今日完成率；按日期分组；搜索、按群和状态筛选；手动新建、编辑、完成、恢复、删除与置顶。
- **批量管理**：按当前筛选选择待办，批量完成、恢复或删除，每次最多 200 件。修改筛选会清空选择，删除前确认数量。任一记录不存在时整批不修改。
- **通知收件箱**：待处理、已判为待办、已过滤消息统一查看。全库搜索后分页，每页 20 条；可展开原文与判定依据，一键转成待办并定位。同一消息重复转换返回原任务，不覆盖已有修改。
- **日历日程**：切换月份、返回今天、点日期看事项，数据不受待办页筛选影响。支持下载 `.ics` 和复制私密订阅地址。
- **处理摘要**：回看最近 200 个窗口的消息数、待办数、判定方式和正文，不是已推送记录。
- **基础设置**：查看订阅群与窗口信息，按需配置模型、测试连接、保存或清除配置。刷新不会覆盖正在编辑的内容。

今日完成率只统计今天到期事项，本周小结只统计本周到期事项，不含无截止时间的任务。完成会取消置顶，恢复后不自动重新置顶。

删除待办保留收件箱原文；已有待办关联的原文禁止直接删除，先删待办后才可删除原文或再次转换。删除仅影响本机记录，不修改 QQ 群消息。

### 日历说明

导出与订阅只包含**未完成且有截止时间**的任务，每条为 30 分钟事件，提前 1 小时提醒。编辑、完成、恢复和删除反映到下一次获取的日历内容。

下载是一次性快照，后续修改不会改动已下载文件。订阅刷新频率、旧事件移除和通知权限由日历 App 决定，noticehub 本身没有推送通道。订阅需要电脑服务运行，手机也要能访问该地址；默认 `127.0.0.1` 只供本机使用。

订阅地址含访问凭据，请勿公开。项目更名保留历史事件 UID 的命名空间，避免原有订阅重复导入；它不是页面名称。

## 配置项

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| `NOTICEHUB_QQ_ENABLED` | `1` | QQ 接入开关；设为 0 可只使用其他来源 |
| `NOTICEHUB_TOKEN` | QQ 开启时必填 | NapCat 上报令牌 |
| `NOTICEHUB_GROUPS` | QQ 开启时必填 | 群号白名单，逗号分隔 |
| `NOTICEHUB_HOST` | `127.0.0.1` | 监听地址；非本机只建议可信内网 |
| `NOTICEHUB_PORT` | `9765` | 正常服务端口 |
| `NOTICEHUB_DB` | `data/noticehub.sqlite3` | 本地数据库路径 |
| `NOTICEHUB_WEB_TOKEN` | 自动生成并入库 | 网页与日历凭据，不能与上报令牌相同 |
| `NOTICEHUB_WINDOW_MINUTES` | `10` | 最早一条消息等待的摘要窗口 |
| `NOTICEHUB_POLL_SECONDS` | `20` | 后台检查间隔 |
| `NOTICEHUB_LLM_BASE_URL` | 空 | OpenAI 兼容接口地址 |
| `NOTICEHUB_LLM_API_KEY` | 空 | 模型接口密钥 |
| `NOTICEHUB_LLM_MODEL` | 空 | 模型名称 |
| `NOTICEHUB_LLM_TIMEOUT` | `30` | 模型请求超时秒数 |
| `NOTICEHUB_PYTHON` | 自动查找 | 仅 Windows 启动脚本使用的解释器路径 |

模型地址、密钥和名称需一起配置，不配置则使用本地规则。也可以在网页中保存，优先级为：网页配置 > 环境变量 > 规则。网页明确关闭模型时，即使存在环境变量也会停用。保存后下一轮生效，不需重启。

API Key 明文保存在本机数据库，不会回显；输入留空沿用已有密钥。启用模型后，部分待判定消息的正文、发送者与时间会发往配置的服务，群号不发。只用规则时无需模型联网。

## 处理流程与命令

```text
NapCat 上报 → 鉴权与白名单 → SQLite 待处理消息
          → 合并窗口 → 规则预筛 → 可选模型 → 同一事务写摘要和待办
          → 网页查询 / 原文回溯 / 日历导出
```

规则先打分，明显闲聊不发给模型；其余每批最多 30 条。模型失败或单条输出不合法时回退规则，网页展示原因。每轮最多处理 200 条待处理消息，其余留待下一轮。

```bash
python main.py run
python main.py tick
python main.py tasks --all
python main.py done 1
python main.py silent
python main.py export-ics noticehub.ics
```

`demo_send.py` 用于向已经启动的测试服务模拟 OneBot 请求，需设置同一上报令牌，测试群默认 `10001`（可用 `DEMO_GROUP` 更改）。它不是离线演示入口；重复消息 ID 不会重复入库。

## 代码与测试

代码导航与讲解见 **[交付说明.md](交付说明.md)**、[架构说明](docs/architecture.md)、[接口说明](docs/api.md)。

运行仅使用标准库。后端验收无需额外安装；浏览器验收需要 Microsoft Edge 和开发依赖：

```bash
python -m unittest tests.test_backend tests.test_release tests.test_sources tests.test_local_sources tests.test_chaoxing -v
python -m pip install -r requirements-dev.txt
python -m unittest tests.test_backend tests.test_browser tests.test_release tests.test_sources tests.test_local_sources tests.test_chaoxing tests.test_sources_browser -v
```

不使用 `discover`。测试全部使用临时数据库、虚构消息和随机本地端口，不连接真实 QQ 或模型。Windows 执行前将 `TEMP`、`TMP` 指到本机可写目录，完整验收按同一组串行运行两遍。截图可在 `artifacts/screenshots/` 重新生成，验收结果见 [docs/testing.md](docs/testing.md)。

## 已知边界

没有自动凭据提取、推送、公网穿透、自更新、桌面悬浮球或课表功能；普通消息最多等待一个窗口。没有跨消息语义合并，同一事项被重新转述可能生成多条待办。规则时间识别范围有限，需要时可手动修正。

本教学版本的网页已做桌面和小屏验收；Windows 静默启动脚本只支持 Windows，其他系统请用命令行。不要将仅本地验收等同于真实 QQ 或手机日历兼容性保证。

许可与来源见 [NOTICE.md](NOTICE.md) 和 [LICENSE](LICENSE)。
