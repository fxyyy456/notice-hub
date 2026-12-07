"""三类手动凭据来源的配置、独立轮询与原子断点提交。"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import threading
import time
from typing import Any

from sources.base import SourceError

NAMES = {'wechat': '微信', 'dingtalk': '钉钉', 'chaoxing': '学习通'}
SECRETS = ('key', 'salt', 'cookie')
DEFAULT = {'enabled': False, 'groups': [], 'interval': 60, 'path': '', 'key': '', 'uid': '', 'salt': '', 'cookie': ''}
LOG = logging.getLogger('noticehub.sources')


class SourceBusy(SourceError):
    """同一来源已有同步正在运行，或手动同步过于频繁。"""


class SourceManager:
    def __init__(self, store, *, drivers=None, clock=time.monotonic, demo_mode=False):
        self.store, self.clock, self.demo_mode = store, clock, demo_mode
        self._drivers = drivers or {}
        self._config_lock = threading.RLock()
        self._locks = {source: threading.Lock() for source in NAMES}
        self._revision = dict.fromkeys(NAMES, 0)
        self._next_due = dict.fromkeys(NAMES, 0.0)
        self._last_attempt = dict.fromkeys(NAMES, float('-inf'))
        self._status = {source: {'state': 'idle', 'last_error': '', 'last_sync': '', 'last_count': 0, 'message': ''} for source in NAMES}
        self._stop = threading.Event()
        self._threads = []

    def _check_source(self, source):
        if source not in NAMES:
            raise SourceError('来源不存在，请刷新设置页面。')

    def config(self, source):
        self._check_source(source)
        value = json.loads(self.store.meta_get('source_settings:' + source, '{}'))
        return {**DEFAULT, 'interval': 1800 if source == 'chaoxing' else 60, **value}

    def _driver(self, source):
        if self.demo_mode:
            raise SourceError('演示模式不读取真实客户端或账号，请在正常服务中配置来源。')
        if source not in self._drivers:
            if source == 'chaoxing':
                from sources.chaoxing import ChaoxingSource
                self._drivers[source] = ChaoxingSource()
            else:
                from sources.local import WeChatSource, DingTalkSource
                self._drivers[source] = (WeChatSource if source == 'wechat' else DingTalkSource)()
        return self._drivers[source]

    def _merge(self, source, form, *, require_credentials=False):
        self._check_source(source)
        old = self.config(source)
        result = dict(old)
        allowed = set(DEFAULT) | {'confirm'}
        if set(form) - allowed:
            raise SourceError('包含不支持的配置项，请刷新页面后重新填写。')
        for key, value in form.items():
            if key == 'confirm':
                continue
            if key == 'enabled':
                if type(value) is not bool:
                    raise SourceError('启用开关必须为布尔值，请重新选择。')
            elif key == 'groups':
                if not isinstance(value, list) or len(value) > 200 or any(not isinstance(group, str) or not group.strip() or len(group) > 200 for group in value):
                    raise SourceError('订阅列表须包含有效群或课程 ID，最多 200 项。')
                value = list(dict.fromkeys(group.strip() for group in value))
            elif key == 'interval':
                minimum = 1800 if source == 'chaoxing' else 30
                if type(value) is not int or not minimum <= value <= 86400:
                    raise SourceError(f'同步间隔应在 {minimum} 至 86400 秒之间。')
            else:
                if not isinstance(value, str) or len(value) > (16384 if key == 'cookie' else 2048):
                    raise SourceError('配置内容格式或长度不正确，请检查输入。')
                value = value.strip()
                if any(char in value for char in ('\r', '\n', '\x00')):
                    raise SourceError('配置不能包含换行或空字符，请只粘贴对应的值。')
                if key in SECRETS and not value:
                    continue  # 留空保留；清除走单独确认接口。
            result[key] = value
        if source == 'wechat' and result['key'] and not re.fullmatch(r'[0-9a-fA-F]{64}', result['key']):
            raise SourceError('微信密钥须为 64 位十六进制，请核对后重试。')
        if source == 'dingtalk':
            if result['key'] and not re.fullmatch(r'[0-9a-fA-F]{32}', result['key']):
                raise SourceError('钉钉派生密钥须为 32 位十六进制（16 字节）。')
            if result['salt'] and (len(result['salt']) != 32 or not result['salt'].isascii()):
                raise SourceError('钉钉 salt 须为 32 个 ASCII 字符，不是十六进制解码后的内容。')
            if result['uid'] and not re.fullmatch(r'[0-9]{1,32}', result['uid']):
                raise SourceError('钉钉 UID 应为数字，请核对账号对应的值。')
        if require_credentials or result['enabled']:
            if source == 'wechat' and not (result['path'] and result['key']):
                raise SourceError('请填写微信数据库目录和解密密钥。')
            if source == 'dingtalk' and not (result['path'] and (result['key'] or (result['uid'] and result['salt']))):
                raise SourceError('请填写钉钉数据库路径，以及派生密钥或 UID 与 salt。')
            if source == 'chaoxing' and not result['cookie']:
                raise SourceError('请导入本人已登录学习通网页的 Cookie。')
        return result

    @staticmethod
    def _safe_error(error, config):
        text = str(error) if isinstance(error, SourceError) else '来源读取失败，请核对客户端版本与配置后重试。'
        for key in (*SECRETS, 'path'):
            value = config.get(key, '')
            if value:
                text = text.replace(value, '（已隐藏）')
        return text[:600]

    def view(self, source, *, local=True):
        with self._config_lock:
            config = self.config(source)
            status = dict(self._status[source])
            if not config['enabled']:
                status['state'] = 'disabled'
            return {'id': source, 'name': NAMES[source],
                    'enabled': config['enabled'], 'groups': config['groups'], 'interval': config['interval'],
                    'path': config['path'] if local else '', 'uid': config['uid'] if local else '',
                    **{'has_' + key: bool(config[key]) for key in SECRETS}, **status}

    def views(self, *, local=True):
        return {'sources': [self.view(source, local=local) for source in NAMES], 'local': local and not self.demo_mode}

    def save(self, source, form):
        with self._config_lock:
            config = self._merge(source, form)
            if config['enabled'] and not config['groups']:
                raise SourceError('请先选择至少一个群或课程；空订阅列表不会收取任何消息。')
            previous = self.config(source)
            self.store.meta_set('source_settings:' + source, json.dumps(config, ensure_ascii=False))
            self._revision[source] += 1
            # 改数据位置或订阅范围时重新建基线；开关、间隔和凭据更新不丢原断点。
            if any(config[key] != previous[key] for key in ('path', 'uid', 'groups')):
                self.store.meta_set('source_cursor:' + source, '{}')
            self._status[source] = {'state': 'idle', 'last_error': '', 'last_sync': '', 'last_count': 0, 'message': '配置已保存，等待真实同步结果。'}
            self._next_due[source] = 0
            return self.view(source)

    def clear(self, source):
        with self._config_lock:
            self._check_source(source)
            self.store.meta_set('source_settings:' + source, '{}')
            self.store.meta_set('source_cursor:' + source, '{}')
            self._revision[source] += 1
            self._status[source] = {'state': 'disabled', 'last_error': '', 'last_sync': '', 'last_count': 0, 'message': '配置与凭据已清除。'}
            return self.view(source)

    def probe(self, source, form, *, groups=False):
        self._check_source(source)
        if not self._locks[source].acquire(blocking=False):
            raise SourceBusy('该来源正在读取，请等本轮结束后再试。')
        config = {}
        try:
            with self._config_lock:
                config = self._merge(source, form, require_credentials=True)
            driver = self._driver(source)
            # 选择器要求明确区分网络、登录和库格式错误；不缓存探测结果。
            result = {'groups': driver.groups(config)} if groups else driver.test(config)
            return result
        except Exception as error:
            raise SourceError(self._safe_error(error, config)) from None
        finally:
            self._locks[source].release()

    def sync(self, source, *, manual=True):
        self._check_source(source)
        if not self._locks[source].acquire(blocking=False):
            raise SourceBusy('该来源正在同步，请等本轮结束后再试。')
        config = {}
        revision = None
        try:
            with self._config_lock:
                config = self.config(source)
                if not config['enabled'] or not config['groups']:
                    raise SourceError('请先保存并启用该来源，至少选择一个群或课程。')
                now = self.clock()
                if manual and now - self._last_attempt[source] < 10:
                    raise SourceBusy('刚刚已请求同步，请至少间隔 10 秒再试。')
                self._last_attempt[source] = now
                self._next_due[source] = now + config['interval']
                revision = self._revision[source]
                self._status[source].update(state='syncing', last_error='', message='正在读取，请稍候。')
                cursor = json.loads(self.store.meta_get('source_cursor:' + source, '{}'))
            batch = self._driver(source).read(config, cursor)
            records = self._normalize(source, config, batch.records)
            moment = dt.datetime.now().isoformat(timespec='seconds')
            with self._config_lock:
                if revision != self._revision[source]:
                    raise SourceError('配置已变更，本轮旧配置结果未入库，请按新配置重新同步。')
                count = self.store.commit_source_batch(source, records, batch.cursor)
                self._status[source].update(state='ok', last_error='', last_sync=moment, last_count=count,
                                            message=f'同步完成，本轮新增 {count} 条消息。')
                return count
        except SourceBusy:
            raise
        except Exception as error:
            message = self._safe_error(error, config)
            with self._config_lock:
                if revision is not None and revision == self._revision[source]:
                    self._status[source].update(state='error', last_error=message, message=message)
            LOG.warning('%s 同步失败；详细处理提示见本机设置。', NAMES[source])
            raise SourceError(message) from None
        finally:
            self._locks[source].release()

    def _normalize(self, source, config, records):
        if not isinstance(records, list) or len(records) > 200:
            raise SourceError('来源返回的消息批次无效，本轮未推进断点，请重试。')
        result = []
        for item in records:
            group = str(item.get('group_id') or '')
            if group not in config['groups']:
                continue  # 入库前再次校验白名单，读取器错误也不能把其他群写进来。
            mid, text = str(item.get('msg_id') or ''), str(item.get('text') or '').strip()
            if not mid or not text:
                raise SourceError('来源消息缺少编号或正文，本轮未推进断点。')
            try:
                moment = dt.datetime.fromisoformat(item['ts'])
                if moment.tzinfo:
                    moment = moment.astimezone().replace(tzinfo=None)
                deadline = item.get('deadline', '') or ''
                if deadline:
                    deadline_time = dt.datetime.fromisoformat(deadline)
                    if deadline_time.tzinfo:
                        deadline_time = deadline_time.astimezone().replace(tzinfo=None)
                    deadline = deadline_time.isoformat(timespec='seconds')
            except (ValueError, KeyError, TypeError):
                raise SourceError('来源消息时间格式不正确，本轮未推进断点。') from None
            result.append({'msg_id': mid if mid.startswith(source + ':') else source + ':' + mid,
                           'group_id': source + ':' + group, 'group_name': str(item.get('group_name') or group)[:200],
                           'sender': str(item.get('sender') or '')[:100], 'text': text[:4000],
                           'ts': moment.isoformat(timespec='seconds'), 'deadline_hint': deadline, 'source': source})
        return result

    def start(self):
        if self.demo_mode or self._threads:
            return
        self._stop.clear()
        for source in NAMES:
            thread = threading.Thread(target=self._worker, args=(source,), name='source-' + source, daemon=True)
            thread.start()
            self._threads.append(thread)

    def _worker(self, source):
        while not self._stop.wait(1):
            with self._config_lock:
                config = self.config(source)
                due = config['enabled'] and config['groups'] and self.clock() >= self._next_due[source]
            if due:
                try:
                    self.sync(source, manual=False)
                except SourceError:
                    pass  # sync 已记录明确状态；下一轮按该来源间隔重试。

    def stop(self, timeout=20):
        self._stop.set()
        deadline = time.monotonic() + timeout
        for thread in self._threads:
            thread.join(timeout=max(0, deadline - time.monotonic()))
        return all(not thread.is_alive() for thread in self._threads)
