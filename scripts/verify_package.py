"""核对源码包清单；不读取、不收集运行数据。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path


def verify(root: Path) -> int:
    root = root.resolve()
    manifest = json.loads((root / 'MANIFEST.sha256.json').read_text(encoding='utf-8'))
    if manifest.get('project') != 'noticehub' or not isinstance(manifest.get('files'), dict):
        raise ValueError('清单格式不正确。')
    for name, expected in manifest['files'].items():
        path = (root / name).resolve()
        if not path.is_relative_to(root) or path.is_symlink() or not path.is_file():
            raise ValueError(f'文件缺失或路径无效：{name}')
        content = path.read_bytes()
        if len(content) != expected['bytes'] or hashlib.sha256(content).hexdigest() != expected['sha256']:
            raise ValueError(f'文件内容与交付清单不一致：{name}')
    return len(manifest['files'])


def main() -> int:
    try:
        count = verify(Path(__file__).resolve().parents[1])
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f'文件校验失败：{error}')
        return 1
    print(f'校验通过：{count} 个源码文件的大小和 SHA-256 均与清单一致。')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
