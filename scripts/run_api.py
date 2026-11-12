"""启动 FastAPI 服务（仅监听 127.0.0.1）。

用法：
    python -m scripts.run_api [--port 8000] [--static-dir web/dist] [--data-dir data]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import uvicorn

from quant.api.app import API_HOST, create_app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="quant-ant API（仅本机）")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--static-dir",
        type=Path,
        default=None,
        help="前端构建产物目录（默认 web/dist，存在时启用静态托管）",
    )
    parser.add_argument("--data-dir", type=Path, default=None, help="Parquet 数据目录")
    args = parser.parse_args(argv)

    app = create_app(static_dir=args.static_dir, data_dir=args.data_dir)
    uvicorn.run(app, host=API_HOST, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
