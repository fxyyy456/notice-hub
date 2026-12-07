# 实施清单

依据：frontend-design.md，用户已确认较完整版本。

1. 后端集中在 Store 新增任务生命周期、原子批量操作、幂等转待办与完整消息搜索分页；HTTP 层只做校验、鉴权、路由。旧库幂等增加 pinned，不改现有消息与任务。
2. 前端拆为 index.html、static/app.css、static/app.js。五个视图共享 API 与状态，列表与月历读同一数据库，界面不依赖第三方包。
3. 对话框保留用户输入；每项写操作检查响应并读回数据。自动刷新跳过编辑与选择期间，使用请求序号拦截过时结果。
4. 显式新增 tests.test_backend 和 tests.test_browser；测试用隔离 SQLite 与本地 HTTP 服务，不连接真实 QQ 或模型。先检查 Python 进程，再使用 scienv 串行执行同一套测试两次。
5. 截图检查桌面与手机，更新 README、设计状态和 wiki 未发布记录。保留现有 data、日志、启动脚本和令牌不动，不自动提交用户未跟踪源码。
