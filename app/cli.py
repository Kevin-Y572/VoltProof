"""voltproof 命令行入口（pip 安装后的 console script）与便携启动共用。

启动本地服务：自动挑空闲端口（优先 8000）、服务就绪后开浏览器。
按 Ctrl+C 停止；产物与会话保存在当前包/仓库的 out/ 下。
"""

from __future__ import annotations

import argparse
import os
import socket
import threading
import time
import webbrowser
from pathlib import Path


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def free_port(preferred: int = 8000) -> int:
    """优先用惯用端口；被占用（比如已开着一个 VoltProof）就顺延。"""
    if _port_free(preferred):
        return preferred
    for p in range(preferred + 1, preferred + 50):
        if _port_free(p):
            return p
    raise SystemExit(f"{preferred}-{preferred + 49} 端口都被占用，请释放后重试")


def _check_workspace() -> None:
    """缺目录时先失败，避免先打印「已启动」再退出。"""
    raw = os.environ.get("VOLTPROOF_WORKSPACE", "").strip()
    if not raw:
        return
    root = Path(raw)
    if not root.is_dir():
        raise SystemExit(f"VOLTPROOF_WORKSPACE 目录不存在：{root}")


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="voltproof", add_help=True)
    parser.add_argument("--port", type=int, default=None,
                        help="固定监听端口。省略时从 8000 起找空闲端口。")
    parser.add_argument("--no-browser", action="store_true",
                        help="启动后不自动打开浏览器。")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    args = _parse(argv)
    _check_workspace()
    if args.port is not None:
        if args.port <= 0 or args.port > 65535:
            raise SystemExit(f"端口无效：{args.port}")
        if not _port_free(args.port):
            raise SystemExit(f"端口 {args.port} 已被占用，请换一个 --port 或释放后重试")
        port = args.port
    else:
        port = free_port()
    url = f"http://127.0.0.1:{port}"
    server = uvicorn.Server(uvicorn.Config(
        "app.main:app", host="127.0.0.1", port=port, log_level="warning"))

    def _open_browser() -> None:
        for _ in range(60):  # 最多等 15s 服务就绪再开页，避免白页
            if server.started:
                break
            time.sleep(0.25)
        webbrowser.open(url)

    if not args.no_browser:
        threading.Thread(target=_open_browser, daemon=True).start()
    print(f"VoltProof 已启动：{url}")
    print(f"  工作台     {url}")
    print(f"  独立画板   {url}/draw.html")
    print(f"  同题对照   {url}/compare.html")
    data_dir = os.environ.get("VOLTPROOF_WORKSPACE") or "包目录 out"
    print(f"关闭本窗口或按 Ctrl+C 停止服务。产物与会话保存在 {data_dir} 下。")
    try:
        server.run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
