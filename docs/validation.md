# noticehub 前端验收记录

验收时间：2026-12-07。本次为本地源码验收，未发版、未提交 Git、未连接真实 QQ 或模型。

## 结果

| 验收组 | 第一轮 | 第二轮 |
| --- | --- | --- |
| 后端存储与 HTTP + Edge 浏览器，25 条 | 通过，退出码 0，13.982 秒 | 通过，退出码 0，13.888 秒 |
| wiki 契约，4 条 | 通过，退出码 0 | 通过，退出码 0 |
| JavaScript 语法检查 | 通过，退出码 0 | 通过，退出码 0 |

其中 14 条后端测试、11 条浏览器测试。每轮均显式指定模块，未使用 discover。两轮串行运行，执行前检查 Python 进程；TEMP/TMP 指向仓库内 `nh-tmp/noticehub`。测试依赖装在 scienv 环境，产品运行未增加第三方依赖。

## 执行命令

从外层仓库根目录运行，解释器为 `D:/software/miniconda3/envs/scienv/python.exe`：

```text
node --check noticehub/static/app.js
D:/software/miniconda3/envs/scienv/python.exe -m unittest noticehub.tests.test_backend noticehub.tests.test_browser -v
D:/software/miniconda3/envs/scienv/python.exe -m unittest tests.test_wiki -v
```

日志位于外层仓库：

- `nh-tmp/noticehub/acceptance-1.log`
- `nh-tmp/noticehub/acceptance-2.log`
- `nh-tmp/noticehub/wiki-1.log`
- `nh-tmp/noticehub/wiki-2.log`

## 已核对行为

- 旧库迁移重复执行仍保留标题、原文、摘要和令牌。
- 同一消息并发转待办只建一次；窗口处理与手动转换不重复覆盖任务。
- 编辑、置顶、完成、恢复、删除和批量操作实际反映到 SQLite；批量中一项不存在时全部不修改。
- 已关联待办的原文禁止删除；全库消息搜索先筛选再分页，不只查最新 200 条。
- 手动转待办后切页、清除筛选并定位到任务；原规则窗口仍能生成任务与摘要。
- 月历不受待办筛选影响；ICS 下载内容、编辑、完成、恢复和删除都基于当前任务。
- 页面刷新不覆盖未保存输入、原文展开或日期选择；旧请求不覆盖新视图。
- 转换失败保留表单和原视图；写入后读取失败不报成功；即使接口返回 200，若真实数据库没有预期变化，也明确报错。
- Cookie/Bearer 鉴权、写操作自定义头、无效 JSON/日期/ID、固定静态资源白名单和 CSP。
- 群消息中的 HTML 与脚本只显示文字，不执行。
- 桌面 1440px 与手机 390px、320px 的五个视图无横向溢出；键盘 Enter、Escape 和对话框行为。

## 截图

以下截图全部使用虚构验收数据，已人工逐张查看：

- [桌面待办](../artifacts/screenshots/desktop-tasks.png)
- [桌面日历](../artifacts/screenshots/desktop-calendar.png)
- [手机待办](../artifacts/screenshots/mobile-tasks.png)
- [手机收件箱](../artifacts/screenshots/mobile-inbox.png)
- [手机日历](../artifacts/screenshots/mobile-calendar.png)

`artifacts/` 已加入忽略列表，截图可通过浏览器验收重新生成。

## 范围边界

没有跑完整版 noticehub 的全量门禁：业务修改仅限独立 `noticehub/`，noticehub 的产品代码未改动，原入口与模块也未引用 noticehub；外层只更新 wiki 文档，已另跑两轮 wiki 契约。本次跑完 noticehub 自身两个验收模块的所有用例，不是抽样检查。

未验证真实 NapCat 登录、真实模型服务、手机日历 App 的订阅刷新和通知行为，也未改动已有数据库、启动脚本、用户令牌或日志。桌面前端需要通过 noticehub HTTP 服务打开，不能直接双击 index.html。
