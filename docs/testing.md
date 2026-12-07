# 专项验收

## 执行方式

在项目根目录显式指定模块，不使用 discover：

```bash
python -m unittest tests.test_backend tests.test_release tests.test_sources tests.test_local_sources tests.test_chaoxing -v
```

浏览器验收还需要 Microsoft Edge 和开发依赖：

```bash
python -m pip install -r requirements-dev.txt
python -m unittest tests.test_backend tests.test_browser tests.test_release tests.test_sources tests.test_local_sources tests.test_chaoxing tests.test_sources_browser -v
```

普通运行不需要安装 Playwright。测试前停止本项目的正常服务和演示，确认没有其他 Python 验收任务。Windows 将 TEMP/TMP 指向本机可写临时目录；同一组用例串行运行两次，各自退出码均为 0 才算通过。

## 覆盖范围

- 存储与 HTTP：旧库迁移保留数据，转换幂等与并发，任务编辑、完成、恢复、置顶与删除，批量原子性，搜索分页，关联原文保护，鉴权、非法输入、静态白名单和 ICS 结果。
- 浏览器：转待办后定位、编辑、置顶、完成恢复、批量管理、消息分页、规则窗口生成摘要、月历与导出、设置保存、失败不报成功、输入保留、过时响应隔离、HTML 文本安全和键盘操作。
- 更名与交付：新配置前缀、页面与下载名、日历 UID 稳定、演示数据隔离、启动脚本语法与进程归属、代码包白名单、哈希校验和篡改检测。

浏览器验证桌面 1440px、小屏 390px 与 320px 的五个视图，不允许横向溢出。截图输出到 `artifacts/screenshots/`，全部为虚构消息。

## 本次交付状态

2026-12-07，多来源版本的七个显式模块共 **119 条用例**连续两轮全部通过，退出码均为 0，耗时分别为 28.355 秒、28.583 秒。JavaScript 两个脚本语法检查通过。

测试使用 Python 3.12 与系统 Microsoft Edge，临时目录指向可写项目目录。每次运行前检查无其他 Python 验收批次，未使用 discover，未删断言或跳过失败用例。外层 wiki 契约 4 条用例另行串行两轮通过；完整版产品代码没有改动，未跑其业务全量门禁。

新增来源用例覆盖：库基线与增量、200 条分页不丢消息、WAL 提交边界、一致快照、明文临时副本清理、坏钥不回退、Windows CNG AES128/AES256 标准向量、学习通 Cookie 与重定向保护、断点原子性与来源隔离、关闭／配置变更、三张设置卡及真实本地 HTTP 联动。

源码包构建会逐文件检查大小、SHA-256 和 ZIP CRC；交付清单可用 `python scripts/verify_package.py` 独立核对。真实客户端库、NapCat 登录、外部模型、真实学习通账号与手机日历 App 的刷新行为不在离线验收范围内。
