#!/usr/bin/env python3
"""构建并签名插件源索引（阶段 D，供 GitHub Actions 调用）。

用法（CI）：
    uv run python scripts/build_plugin_registry.py \
        --plugins-dir plugins \
        --output-dir dist \
        --base-url https://tgmon-plugins.tiarea.cn \
        --key-id tgmon-2026-12 \
        --signing-key-file "$RUNNER_TEMP/signing.pem" \
        --index-name "tgmonitor 官方插件源" \
        --publisher tgmonitor

私钥来源优先级：`--signing-key-file` > 环境变量 `PLUGIN_SIGNING_KEY`
（后者是 PEM 全文，方便直接绑定 GitHub Secret，避免落盘）。私钥只在进程内存里，
本脚本不打印、不写日志、不写进产物。验签用的公钥编译在宿主的 trust.py 里。

失败一律非零退出且不产出半成品——`build_registry()` 内部已用宿主解析器自验。
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

# 允许脚本从仓库根直接运行：`PYTHONPATH` 未设置时把 src/ 加进搜索路径。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from tgmonitor.plugins.publish import (
    INDEX_FILENAME,
    PublishConfig,
    PublishError,
    build_registry,
    write_artifacts,
)
from tgmonitor.plugins.registry import RegistryValidationError

log = logging.getLogger("build_plugin_registry")


def _load_private_key(args: argparse.Namespace) -> Ed25519PrivateKey:
    """从文件或环境变量加载 Ed25519 私钥；任何失败都中止发布。"""
    if args.signing_key_file:
        try:
            pem = Path(args.signing_key_file).read_bytes()
        except OSError as exc:
            raise PublishError(f"读取签名私钥失败: {exc}") from exc
    else:
        pem = os.environ.get("PLUGIN_SIGNING_KEY", "").encode("utf-8")
    if not pem.strip():
        raise PublishError("缺少签名私钥：传 --signing-key-file 或设 PLUGIN_SIGNING_KEY")
    try:
        key = load_pem_private_key(pem, password=None)
    except (TypeError, ValueError) as exc:
        raise PublishError(f"签名私钥不是合法的无密码 PEM: {exc}") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise PublishError("签名私钥必须是 Ed25519（收到其它算法）")
    return key


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="构建并签名 tgmonitor 插件源索引")
    p.add_argument(
        "--plugins-dir",
        type=Path,
        default=Path("plugins"),
        help="插件目录，含 <id>/plugin.py + plugin.toml",
    )
    p.add_argument("--output-dir", type=Path, default=Path("dist"), help="产物目录")
    p.add_argument("--base-url", required=True, help="站点根 HTTPS URL（artifact URL 前缀）")
    p.add_argument("--key-id", required=True, help="签名 key_id（须与宿主 trust.py 白名单一致）")
    p.add_argument(
        "--signing-key-file",
        type=Path,
        help="私钥 PEM 文件路径；省略则读 PLUGIN_SIGNING_KEY 环境变量",
    )
    p.add_argument("--index-name", default="tgmonitor 官方插件源", help="索引显示名")
    p.add_argument(
        "--publisher", default="tgmonitor", help="发布者声明值（仅展示，可信身份看签名）"
    )
    p.add_argument("--clean", action="store_true", help="写产物前清空 output-dir（CI 默认传）")
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = _parser().parse_args(argv)
    try:
        config = PublishConfig(
            name=args.index_name,
            publisher=args.publisher,
            base_url=args.base_url,
            key_id=args.key_id,
        )
        private_key = _load_private_key(args)
        index_bytes, artifacts = build_registry(args.plugins_dir, config, private_key)
        if args.clean and args.output_dir.exists():
            for stale in args.output_dir.iterdir():
                if stale.is_file():
                    stale.unlink()
        write_artifacts(args.output_dir, artifacts)
    except (PublishError, RegistryValidationError) as exc:
        log.error("插件源构建失败: %s", exc)
        return 2
    log.info(
        "已生成 %d 个产物（%s + %d 个 zip），索引 %d 字节",
        len(artifacts),
        INDEX_FILENAME,
        len(artifacts) - 1,
        len(index_bytes),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
