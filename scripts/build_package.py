"""通过固定白名单生成教师源码包，不读取真实配置、数据库或日志。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import zipfile
from pathlib import Path

ROOT_FILES = (
    '.gitignore', 'README.md', '交付说明.md', 'LICENSE', 'NOTICE.md', 'requirements-dev.txt',
    'classify.py', 'config.py', 'demo.py', 'demo_send.py', 'ics.py', 'llm.py', 'main.py',
    'pipeline.py', 'receiver.py', 'server.py', 'store.py', 'index.html',
    'start-noticehub.cmd.example', '启动服务.cmd', '停止服务.cmd', '运行演示.cmd',
)
SUPPORT_FILES = (
    'static/app.css', 'static/app.js', 'static/sources.js',
    'sources/__init__.py', 'sources/base.py', 'sources/manager.py', 'sources/local.py', 'sources/crypto.py', 'sources/chaoxing.py',
    'scripts/common.ps1', 'scripts/start.ps1', 'scripts/stop.ps1', 'scripts/demo.ps1',
    'scripts/open-noticehub.vbs', 'scripts/stop-noticehub.vbs',
    'scripts/build_package.py', 'scripts/verify_package.py',
    'tests/__init__.py', 'tests/test_backend.py', 'tests/test_browser.py', 'tests/test_release.py',
    'tests/test_sources.py', 'tests/test_local_sources.py', 'tests/test_chaoxing.py', 'tests/test_sources_browser.py',
    'docs/api.md', 'docs/architecture.md', 'docs/testing.md', 'docs/changelog.md', 'docs/sources.md',
)


def collect(root: Path) -> dict[str, bytes]:
    result = {}
    for relative in (*ROOT_FILES, *SUPPORT_FILES):
        path = root / relative
        if path.is_symlink() or not path.is_file():
            raise ValueError(f'交付文件缺失或为符号链接：{relative}')
        result[relative] = path.read_bytes()
    return result


def build(root: Path, destination: Path) -> dict:
    root, destination = root.resolve(), destination.resolve()
    if destination.exists():
        raise FileExistsError('目标包已存在，请换一个文件名，避免覆盖已有交付。')
    files = collect(root)
    manifest = {'project': 'noticehub', 'files': {
        name: {'bytes': len(content), 'sha256': hashlib.sha256(content).hexdigest()}
        for name, content in sorted(files.items())
    }}
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    destination.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary_name = tempfile.mkstemp(prefix='.noticehub-package-', suffix='.zip', dir=destination.parent)
    os.close(handle)
    temporary = Path(temporary_name)
    try:
        with zipfile.ZipFile(temporary, 'w', zipfile.ZIP_DEFLATED) as archive:
            for name, content in files.items():
                archive.writestr('noticehub/' + name, content)
            archive.writestr('noticehub/MANIFEST.sha256.json', manifest_bytes)
        with zipfile.ZipFile(temporary) as archive:
            if archive.testzip() is not None:
                raise ValueError('压缩包 CRC 检查失败。')
            for name, expected in manifest['files'].items():
                actual = archive.read('noticehub/' + name)
                if len(actual) != expected['bytes'] or hashlib.sha256(actual).hexdigest() != expected['sha256']:
                    raise ValueError(f'压缩包文件核对失败：{name}')
        temporary.rename(destination)
        # 本机源码目录也保留同一份清单，之后可独立校验，不包含运行数据。
        (root / 'MANIFEST.sha256.json').write_bytes(manifest_bytes)
        return manifest
    finally:
        temporary.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description='生成不含私人数据的 noticehub 源码包')
    parser.add_argument('--output', type=Path, default=Path(__file__).resolve().parents[2] / 'noticehub-教师代码包.zip')
    args = parser.parse_args()
    try:
        manifest = build(Path(__file__).resolve().parents[1], args.output)
    except (OSError, ValueError) as error:
        print(f'代码包生成失败：{error}')
        return 1
    digest = hashlib.sha256(args.output.read_bytes()).hexdigest()
    print(f'代码包已校验：{args.output.resolve()}')
    print(f'源码文件：{len(manifest["files"])}；压缩包字节：{args.output.stat().st_size}')
    print(f'SHA-256：{digest}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
