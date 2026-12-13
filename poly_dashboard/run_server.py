"""Smart local launcher for PolyHub dashboard.

Binds to 127.0.0.1:8080 by default; if port 8080 is already occupied by another
local service, automatically selects the next available port (8081-8099).
"""

from __future__ import annotations

import argparse
import os
import socket
import threading
import time
import webbrowser

import uvicorn


def is_port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
            return True
        except OSError:
            return False


def pick_port(host: str, preferred: int = 8080) -> int:
    if is_port_free(host, preferred):
        return preferred
    for candidate in range(preferred + 1, preferred + 20):
        if is_port_free(host, candidate):
            return candidate
    raise RuntimeError(f"No free TCP ports available in range {preferred}-{preferred + 19}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Launch PolyHub local dashboard")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("POLYHUB_PORT", "8080")))
    parser.add_argument("--open-browser", action="store_true", help="Open dashboard URL in default browser")
    args = parser.parse_args()

    chosen_port = pick_port(args.host, args.port)
    url = f"http://{args.host}:{chosen_port}"
    if chosen_port != args.port:
        print(f"[PolyHub] Порт {args.port} занят другим процессом -> используем {url}", flush=True)
    else:
        print(f"[PolyHub] Запуск дашборда на {url}", flush=True)

    if args.open_browser:
        def _open() -> None:
            time.sleep(1.5)
            webbrowser.open(url)
        threading.Thread(target=_open, daemon=True).start()

    uvicorn.run("backend.app:app", host=args.host, port=chosen_port, log_level="info")


if __name__ == "__main__":
    main()
