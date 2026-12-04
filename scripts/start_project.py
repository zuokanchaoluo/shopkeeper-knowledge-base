"""启动掌柜智库的 Docker 依赖、导入服务和问答服务。"""

import argparse
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import ProxyHandler, build_opener


ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"
LOG_DIR = ROOT / "logs" / "startup"
SERVICES = (
    ("导入服务", "import", "app.import_process.api.file_import_service:app", 8000, "/import.html"),
    ("问答服务", "query", "app.query_process.api.query_service:app", 8001, "/chat.html"),
)


def start_databases() -> None:
    engine = subprocess.run(
        ["docker", "version", "--format", "{{.Server.Version}}"], cwd=ROOT,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )
    if engine.returncode:
        print("正在启动 Docker Desktop……", flush=True)
        subprocess.run(["docker", "desktop", "start", "--timeout", "150"], cwd=ROOT, check=True)
    print("正在启动并检查数据库容器……", flush=True)
    subprocess.run(
        ["docker", "compose", "up", "-d", "--wait", "--wait-timeout", "180"],
        cwd=ROOT, check=True,
    )


def wait_until_ready(process: subprocess.Popen, url: str, log: Path, deadline: float) -> None:
    opener = build_opener(ProxyHandler({}))
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Web 服务提前退出。日志位于 {log}")
        try:
            with opener.open(url, timeout=1) as response:
                if response.status == 200:
                    return
        except OSError:
            time.sleep(0.3)
    raise RuntimeError(f"{url} 启动超时。日志位于 {log}")


def stop_processes(processes: list[subprocess.Popen]) -> None:
    active = [process for process in processes if process.poll() is None]
    for process in active:
        try:
            if sys.platform == "win32":
                process.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                process.terminate()
        except OSError:
            pass
    for process in active:
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            if sys.platform == "win32":
                subprocess.run(
                    ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                )
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="检查两个页面可访问后停止 Web 服务")
    args = parser.parse_args()
    processes = []
    checks = []
    try:
        if not (ROOT / ".env").is_file():
            raise RuntimeError("请先根据 .env.example 创建 .env 并填写本机配置。")
        for _, _, _, port, _ in SERVICES:
            with socket.socket() as probe:
                probe.settimeout(0.5)
                if probe.connect_ex((HOST, port)) == 0:
                    raise RuntimeError(f"本机端口 {port} 已有服务在监听。")

        start_databases()
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
        print("正在启动文档导入和问答服务……", flush=True)
        for name, log_name, app, port, page in SERVICES:
            log = LOG_DIR / f"{log_name}.log"
            with log.open("ab") as output:
                process = subprocess.Popen(
                    [sys.executable, "-X", "utf8", "-u", "-m", "uvicorn", app,
                     "--host", HOST, "--port", str(port)],
                    cwd=ROOT, stdin=subprocess.DEVNULL, stdout=output,
                    stderr=subprocess.STDOUT, creationflags=flags,
                )
            processes.append(process)
            checks.append((name, process, f"http://{HOST}:{port}{page}", log))

        deadline = time.monotonic() + 120
        for name, process, url, log in checks:
            wait_until_ready(process, url, log, deadline)
            print(f"{name}已就绪 {url}", flush=True)

        if args.check:
            return 0
        print(f"按 Ctrl+C 停止两个 Web 服务。日志目录 {LOG_DIR}", flush=True)
        while all(process.poll() is None for process in processes):
            time.sleep(0.5)
        failed = ", ".join(str(log) for _, process, _, log in checks if process.poll() is not None)
        raise RuntimeError(f"Web 服务已退出。日志位于 {failed}")
    except KeyboardInterrupt:
        return 0
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"启动失败。{error}", file=sys.stderr, flush=True)
        return 1
    finally:
        stop_processes(processes)


if __name__ == "__main__":
    raise SystemExit(main())
