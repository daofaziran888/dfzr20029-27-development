#!/usr/bin/env python3
"""研判台发布契约的制品构建与同步脚本。

- 根目录 frontend/public/desk 是开发态权威树（Vite public 直接 served）；
- 同一份入口 main.js（entry 2.0.0）复用到 v2.0.0 与 v2.1.0 发布；
- v2.1.0 仅替换客户端依赖 client.js（2.1.0），v2.0.0 保留 client 2.0.0；
- 生成各版本化 index.html（直接加载同目录 ./main.js 的 matched 集合）；
- 把整棵树镜像同步到 backend/app/desk_assets，供后端独立运行 / Docker 镜像使用。

用法：python3 scripts/build_desk_assets.py [--check]
"""
from __future__ import annotations

import filecmp
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DESK = ROOT / "frontend" / "public" / "desk"
PKG_ASSETS = ROOT / "backend" / "app" / "desk_assets"

BOOT_BLOCK = re.compile(r'<script type="module">\s*/\* 契约引导.*?</script>', re.S)


def read(rel: str) -> str:
    return (DESK / rel).read_text(encoding="utf-8")


def write(rel: str, content: str) -> None:
    path = DESK / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def build_version_pages() -> None:
    shell = read("index.html")
    for version, title in (
        ("v2.0.0", "独立研判台 v2.0.0（契约新版）· 网络舆情智能预警平台"),
        ("v2.1.0", "独立研判台 v2.1.0（客户端依赖补丁）· 网络舆情智能预警平台"),
    ):
        page = BOOT_BLOCK.sub('<script type="module" src="./main.js"></script>', shell)
        page = page.replace(
            "<title>独立研判台 · 可验证版本发布契约 · 网络舆情智能预警平台</title>",
            f"<title>{title}</title>",
        )
        # 版本化页面里把引导文案里的稳定入口语义换成同目录 matched 集合
        page = page.replace(
            "正在核对发布契约并加载匹配的入口脚本与客户端依赖…",
            f"v{version} 版本化 matched 集合：入口与客户端来自同一发布目录…",
        )
        write(f"releases/{version}/index.html", page)


def build_snapshots() -> None:
    main_src = read("main.js")
    css_src = read("desk.css")
    client_210 = read("client.js")
    client_200 = client_210.replace(
        'export const DESK_CLIENT_VERSION = "2.1.0";',
        'export const DESK_CLIENT_VERSION = "2.0.0";',
    ).replace(
        " * 2.1.0 = 在 2.0.0 基础上仅升级客户端依赖：增加中断重试的幂等键透传与资源摘要核对。",
        " * 2.0.0 = 首个契约客户端：会话头、幂等键、超时、下载上报与摘要核对。",
    )
    write("releases/v2.0.0/main.js", main_src)
    write("releases/v2.0.0/client.js", client_200)
    write("releases/v2.0.0/desk.css", css_src)
    write("releases/v2.1.0/main.js", main_src)
    write("releases/v2.1.0/client.js", client_210)
    write("releases/v2.1.0/desk.css", css_src)


def sync_to_backend() -> list[str]:
    if PKG_ASSETS.exists():
        shutil.rmtree(PKG_ASSETS)
    shutil.copytree(DESK, PKG_ASSETS)
    files = sorted(p.relative_to(PKG_ASSETS).as_posix()
                  for p in PKG_ASSETS.rglob("*") if p.is_file())
    return files


def check_sync() -> list[str]:
    drift = []
    for src in DESK.rglob("*"):
        if not src.is_file():
            continue
        rel = src.relative_to(DESK)
        dst = PKG_ASSETS / rel
        if not dst.exists() or not filecmp.cmp(src, dst, shallow=False):
            drift.append(rel.as_posix())
    return drift


def main() -> int:
    check = "--check" in sys.argv
    if check:
        drift = check_sync()
        if drift:
            print("SYNC DRIFT:\n" + "\n".join(drift))
            return 1
        print("desk assets in sync with backend/app/desk_assets")
        return 0
    build_snapshots()
    build_version_pages()
    files = sync_to_backend()
    print(f"built release snapshots and synced {len(files)} files to {PKG_ASSETS}")
    for f in files:
        print("  ", f)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
