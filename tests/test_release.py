"""更名、离线演示与源码交付的失败路径验收，不读取真实配置。"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import secrets
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
from config import ConfigError, from_env, require_run
from demo import seed_demo
from ics import render
from store import Store
from scripts.build_package import ROOT_FILES, SUPPORT_FILES, build
from scripts.verify_package import verify


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='noticehub-release-')
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)

    def test_new_environment_namespace_and_default_paths(self):
        cfg = from_env({'NOTICEHUB_TOKEN': 'local-test-ingest', 'NOTICEHUB_GROUPS': '10001,10002',
                        'NOTICEHUB_PORT': '9876', 'NOTICEHUB_WINDOW_MINUTES': '3'})
        require_run(cfg)
        self.assertEqual(cfg.token, 'local-test-ingest')
        self.assertEqual(cfg.groups, frozenset({'10001', '10002'}))
        self.assertEqual((cfg.port, cfg.window_minutes, cfg.db), (9876, 3, 'data/noticehub.sqlite3'))
        with self.assertRaisesRegex(ConfigError, 'NOTICEHUB_TOKEN'):
            require_run(from_env({}))
        with self.assertRaisesRegex(ConfigError, 'NOTICEHUB_GROUPS'):
            require_run(from_env({'NOTICEHUB_TOKEN': 'local-test'}))
        with self.assertRaisesRegex(ConfigError, 'NOTICEHUB_WEB_TOKEN'):
            require_run(from_env({'NOTICEHUB_TOKEN': 'same', 'NOTICEHUB_WEB_TOKEN': 'same', 'NOTICEHUB_GROUPS': '10001'}))

    def test_renamed_page_header_cookie_download_and_stable_calendar_uid(self):
        import server
        page = (PROJECT_ROOT / 'index.html').read_text(encoding='utf-8')
        self.assertIn('<strong>noticehub</strong>', page)
        self.assertIn('noticehub · 群消息待办', page)
        self.assertNotIn('qctd', page.lower())
        self.assertEqual(server.COOKIE, 'noticehub_token')
        self.assertEqual(server._Handler.server_version, 'noticehub/1.0')
        js = (PROJECT_ROOT / 'static/app.js').read_text(encoding='utf-8')
        self.assertIn("link.download = 'noticehub.ics'", js)
        self.assertIn('X-NOTICEHUB', js)
        event = render([{'id': 5, 'status': 'open', 'summary': '提交回执', 'deadline': '2026-12-09T18:00:00'}])
        self.assertIn('X-WR-CALNAME:noticehub 待办', event)
        self.assertIn('UID:task-5@qctd', event)

    def test_demo_seed_is_repeatable_and_uses_rules_without_network(self):
        store = Store(self.directory / 'demo.sqlite3')
        self.addCleanup(store.close)
        moment = dt.datetime(2026, 12, 7, 10)
        with mock.patch('urllib.request.urlopen', side_effect=AssertionError('演示种入不允许外部请求')):
            seed_demo(store, moment)
            first = store.tasks('all')
            seed_demo(store, moment)
        self.assertEqual(store.message_page('all')['total'], 5)
        self.assertEqual(len(first), 2)
        self.assertEqual(len(store.tasks('all')), 2)
        self.assertEqual(len(store.digests()), 1)
        self.assertTrue(all(task['method'] == 'rules' for task in first))
        report = next(task for task in first if task['msg_id'] == 'demo:report')
        self.assertEqual(report['deadline'], '2026-12-07T20:00:00')
        self.assertEqual(report['pinned'], 1)
        self.assertEqual(store.message_page('silent')['total'], 3)

    def test_multisource_demo_labels_do_not_enable_real_readers(self):
        from demo import seed_multisource_demo
        from sources.manager import SourceManager
        store = Store(self.directory / 'multi-demo.sqlite3')
        self.addCleanup(store.close)
        moment = dt.datetime(2026, 12, 7, 10)
        seed_demo(store, moment)
        seed_multisource_demo(store, moment)
        tasks = store.tasks('all')
        self.assertEqual(len(tasks), 5)
        self.assertEqual({task['source'] for task in tasks}, {'qq', 'wechat', 'dingtalk', 'chaoxing'})
        manager = SourceManager(store, demo_mode=True)
        self.assertFalse(manager.views()['local'])
        manager.start()
        self.assertEqual(manager._threads, [])
        self.assertTrue(all(not source['enabled'] for source in manager.views()['sources']))

    def make_source(self):
        root = self.directory / 'source'
        for relative in (*ROOT_FILES, *SUPPORT_FILES):
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(PROJECT_ROOT / relative, target)
        return root

    def test_package_excludes_private_data_and_roundtrip_hashes_every_file(self):
        root = self.make_source()
        private_marker = secrets.token_urlsafe(48)
        # 即使项目中真的存在敏感文件，白名单也不会收入包内。
        for name in ('start-noticehub.cmd', '.env', 'data/private.sqlite3', 'logs/service.log',
                     '.git/config', 'artifacts/screenshot.png', '.demo/session/demo.sqlite3', '__pycache__/x.pyc'):
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(private_marker, encoding='utf-8')
        package = self.directory / 'teacher.zip'
        manifest = build(root, package)
        self.assertEqual(verify(root), len(ROOT_FILES) + len(SUPPORT_FILES))
        with zipfile.ZipFile(package) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(len(archive.namelist()), len(manifest['files']) + 1)
            for name in archive.namelist():
                self.assertTrue(name.startswith('noticehub/'))
                self.assertNotIn(private_marker.encode('utf-8'), archive.read(name))
            extracted = self.directory / 'extracted'
            archive.extractall(extracted)
        self.assertEqual(verify(extracted / 'noticehub'), len(manifest['files']))
        changed = extracted / 'noticehub/static/app.js'
        changed.write_bytes(changed.read_bytes() + b'\n// changed\n')
        with self.assertRaisesRegex(ValueError, 'static/app.js'):
            verify(extracted / 'noticehub')
        previous_hash = hashlib.sha256(package.read_bytes()).hexdigest()
        with self.assertRaises(FileExistsError):
            build(root, package)
        self.assertEqual(hashlib.sha256(package.read_bytes()).hexdigest(), previous_hash)

    def test_package_missing_source_fails_without_leaving_a_zip(self):
        root = self.make_source()
        (root / 'store.py').unlink()
        package = self.directory / 'broken.zip'
        with self.assertRaisesRegex(ValueError, 'store.py'):
            build(root, package)
        self.assertFalse(package.exists())
        manifest = {'project': 'noticehub', 'files': {'../outside': {'bytes': 0, 'sha256': ''}}}
        (root / 'MANIFEST.sha256.json').write_text(json.dumps(manifest), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '路径无效'):
            verify(root)

    def test_windows_launcher_syntax_portability_and_process_identity(self):
        scripts = PROJECT_ROOT / 'scripts'
        for name in ('common.ps1', 'start.ps1', 'stop.ps1', 'demo.ps1'):
            text = (scripts / name).read_text(encoding='utf-8-sig')
            self.assertNotIn('scienv', text)
            self.assertNotIn('miniconda', text)
        self.assertIn('NOTICEHUB_PYTHON', (scripts / 'common.ps1').read_text(encoding='utf-8-sig'))
        self.assertIn('Test-ProjectProcess', (scripts / 'stop.ps1').read_text(encoding='utf-8-sig'))
        if os.name != 'nt':
            # 非 Windows 仍锁住脚本文本契约；语法解析仅 Windows 有系统解释器。
            return
        source = str(scripts).replace("'", "''")
        command = f"""
$ErrorActionPreference='Stop'
foreach ($file in Get-ChildItem -LiteralPath '{source}' -Filter '*.ps1') {{
  $tokens=$null; $errors=$null
  [System.Management.Automation.Language.Parser]::ParseFile($file.FullName,[ref]$tokens,[ref]$errors) | Out-Null
  if ($errors) {{ throw ($errors | Out-String) }}
}}
. '{source}/common.ps1'
$main=(Join-Path $root 'main.py').Replace('\\','/')
$valid=[pscustomobject]@{{ProcessId=4242;CommandLine=('python -X utf8 "'+$main+'" run')}}
$other=[pscustomobject]@{{CommandLine=('python -X utf8 "'+$main.Replace('/main.py','-other/main.py')+'" run')}}
$notRun=[pscustomobject]@{{CommandLine=('python "'+$main+'" tasks')}}
if (!(Test-ProjectProcess $valid)) {{ throw 'Own process not recognized' }}
if (Test-ProjectProcess $other) {{ throw 'Other directory process incorrectly recognized' }}
if (Test-ProjectProcess $notRun) {{ throw 'Non-server command incorrectly recognized' }}
$script:stopCalls=0; $script:waitCalls=0; $script:processExited=$true
$script:fakeProcess=[pscustomobject]@{{Id=4242}}
$script:fakeProcess | Add-Member ScriptMethod WaitForExit {{param($timeout); if($timeout -ne 5000){{throw 'Missing bounded wait'}}; $script:waitCalls++; return $script:processExited}}
function Get-Process {{ [CmdletBinding()]param($Id); return $script:fakeProcess }}
function Stop-Process {{ [CmdletBinding()]param($InputObject,[switch]$Force); $script:stopCalls++ }}
Stop-VerifiedProcess $valid
if ($script:stopCalls -ne 1 -or $script:waitCalls -ne 1) {{ throw 'Stop must observe process exit once' }}
$script:processExited=$false; $refused=$false
try {{ Stop-VerifiedProcess $valid }} catch {{ $refused=$true }}
if (!$refused -or $script:waitCalls -ne 2) {{ throw 'Unfinished process must not be reported stopped' }}
$before=$script:stopCalls; $refused=$false
try {{ Stop-VerifiedProcess $other }} catch {{ $refused=$true }}
if (!$refused -or $script:stopCalls -ne $before) {{ throw 'Other installation must not be stopped' }}
"""
        encoded = base64.b64encode(command.encode('utf-16-le')).decode('ascii')
        result = subprocess.run(['powershell.exe', '-NoProfile', '-EncodedCommand', encoded],
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout.decode(errors='replace') + result.stderr.decode(errors='replace'))


if __name__ == '__main__':
    unittest.main()
