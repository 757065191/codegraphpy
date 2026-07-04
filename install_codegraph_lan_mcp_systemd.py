#!/usr/bin/env python3
"""
交互式安装 CodeGraph 局域网 MCP 的 systemd 服务。

运行方式：
  sudo python3 ops/install_codegraph_lan_mcp_systemd.py

这个安装脚本会引导你输入：
  - systemd 服务名
  - 要发布的 Git 仓库目录
  - 可选的 Git 仓库地址、分支
  - 监听地址、端口、自动拉取间隔
  - Git 用户名/邮箱
  - 是否自动安装依赖、是否自动更新 codegraph/mcp-proxy

安装完成后会生成：
  /etc/systemd/system/<服务名>.service
"""

from __future__ import annotations

import getpass
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path


def log(message: str) -> None:
    print(message, flush=True)


def ask_text(prompt: str, default: str = "", required: bool = False) -> str:
    """读取一行文本；有默认值时直接回车使用默认值。"""
    while True:
        suffix = f" [{default}]" if default else ""
        value = input(f"{prompt}{suffix}: ").strip()
        if not value:
            value = default
        if value or not required:
            return value
        log("这个值不能为空，请重新输入。")


def ask_yes_no(prompt: str, default: bool = True) -> bool:
    """读取是/否选项。"""
    suffix = "Y/n" if default else "y/N"
    while True:
        value = input(f"{prompt} [{suffix}]: ").strip().lower()
        if not value:
            return default
        if value in {"y", "yes", "是", "好", "1", "true"}:
            return True
        if value in {"n", "no", "否", "不", "0", "false"}:
            return False
        log("请输入 y 或 n。")


def ask_int(prompt: str, default: int, min_value: int = 1, max_value: int = 65535) -> int:
    """读取整数。"""
    while True:
        raw = ask_text(prompt, str(default), required=True)
        try:
            value = int(raw)
        except ValueError:
            log("请输入数字。")
            continue
        if min_value <= value <= max_value:
            return value
        log(f"请输入 {min_value} 到 {max_value} 之间的数字。")


def require_root() -> None:
    if not hasattr(os, "geteuid") or os.geteuid() == 0:
        return
    raise SystemExit("安装 systemd 服务需要 root 权限。请使用：sudo python3 ops/install_codegraph_lan_mcp_systemd.py")


def systemctl(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    cmd = ["systemctl", *args]
    log("$ " + " ".join(shlex.quote(part) for part in cmd))
    return subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=check)


def validate_service_name(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.@-]+", name):
        raise SystemExit("服务名只能包含字母、数字、下划线、点、@ 和短横线。")
    return name[:-8] if name.endswith(".service") else name


def shell_command(parts: list[str]) -> str:
    return " ".join(shlex.quote(part) for part in parts)


def build_exec_start(
    python_bin: str,
    server_script: Path,
    repo_dir: str,
    repo_url: str,
    branch: str,
    host: str,
    port: int,
    pull_interval: int,
    allow_origin: str,
    git_user_name: str,
    git_user_email: str,
    auto_install: bool,
    auto_upgrade_codegraph: bool,
    auto_upgrade_mcp_proxy: bool,
    skip_git_remote_check: bool,
) -> str:
    """把用户输入转换成服务启动命令。"""
    cmd = [
        python_bin,
        str(server_script),
        "--repo-dir",
        repo_dir,
        "--host",
        host,
        "--port",
        str(port),
        "--pull-interval",
        str(pull_interval),
    ]
    if repo_url:
        cmd.extend(["--repo-url", repo_url])
    if branch:
        cmd.extend(["--branch", branch])
    if allow_origin:
        cmd.extend(["--allow-origin", allow_origin])
    if git_user_name:
        cmd.extend(["--git-user-name", git_user_name])
    if git_user_email:
        cmd.extend(["--git-user-email", git_user_email])
    if not auto_install:
        cmd.append("--no-auto-install")
    if not auto_upgrade_codegraph:
        cmd.append("--no-auto-upgrade-codegraph")
    if not auto_upgrade_mcp_proxy:
        cmd.append("--no-auto-upgrade-mcp-proxy")
    if skip_git_remote_check:
        cmd.append("--skip-git-remote-check")
    return shell_command(cmd)


def write_service_file(
    service_name: str,
    service_user: str,
    working_dir: Path,
    exec_start: str,
) -> Path:
    home_dir = Path.home()
    if service_user != "root":
        try:
            home_dir = Path(f"~{service_user}").expanduser()
        except RuntimeError:
            home_dir = Path.home()

    path_env = ":".join([
        str(home_dir / ".local" / "bin"),
        str(home_dir / ".cargo" / "bin"),
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ])

    unit = f"""[Unit]
Description=CodeGraph LAN MCP Service
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={service_user}
WorkingDirectory={working_dir}
Environment=PATH={path_env}
ExecStart={exec_start}
Restart=always
RestartSec=10
KillSignal=SIGTERM
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
"""

    service_path = Path("/etc/systemd/system") / f"{service_name}.service"
    service_path.write_text(unit, encoding="utf-8")
    return service_path


def main() -> int:
    require_root()

    script_dir = Path(__file__).resolve().parent
    project_dir = script_dir.parent
    server_script = script_dir / "codegraph_lan_mcp.py"
    python_bin = shutil.which("python3") or sys.executable
    default_user = os.environ.get("SUDO_USER") or getpass.getuser()
    if default_user == "root":
        default_user = ask_text("服务要用哪个 Linux 用户运行", required=True)

    log("开始配置 CodeGraph 局域网 MCP systemd 服务。")
    log("直接回车会使用方括号里的默认值。")
    log("")

    service_name = validate_service_name(ask_text("systemd 服务名", "codegraph-lan-mcp", required=True))
    service_user = ask_text("服务运行用户", default_user, required=True)
    repo_dir = ask_text("要发布的 Git 项目目录", required=True)
    repo_url = ask_text("Git 仓库地址，已克隆项目可留空")
    branch = ask_text("Git 分支，留空表示使用当前分支")
    host = ask_text("监听地址", "0.0.0.0", required=True)
    port = ask_int("监听端口", 8080)
    pull_interval = ask_int("自动 git pull 间隔秒数", 300, min_value=10, max_value=86400)
    allow_origin = ask_text("CORS 允许来源，浏览器访问常用 *，不需要可留空", "*")
    git_user_name = ask_text("Git 用户名，已配置可留空")
    git_user_email = ask_text("Git 邮箱，已配置可留空")
    auto_install = ask_yes_no("缺少 git/codegraph/mcp-proxy 时自动安装", True)
    auto_upgrade_codegraph = ask_yes_no("服务启动前自动更新 codegraph", True)
    auto_upgrade_mcp_proxy = ask_yes_no("服务启动前自动更新 mcp-proxy", True)
    skip_git_remote_check = ask_yes_no("跳过 Git 远程账号/权限检查", False)

    exec_start = build_exec_start(
        python_bin=python_bin,
        server_script=server_script,
        repo_dir=str(Path(repo_dir).expanduser()),
        repo_url=repo_url,
        branch=branch,
        host=host,
        port=port,
        pull_interval=pull_interval,
        allow_origin=allow_origin,
        git_user_name=git_user_name,
        git_user_email=git_user_email,
        auto_install=auto_install,
        auto_upgrade_codegraph=auto_upgrade_codegraph,
        auto_upgrade_mcp_proxy=auto_upgrade_mcp_proxy,
        skip_git_remote_check=skip_git_remote_check,
    )

    service_path = write_service_file(
        service_name=service_name,
        service_user=service_user,
        working_dir=project_dir,
        exec_start=exec_start,
    )

    log("")
    log(f"已写入服务文件：{service_path}")
    log("服务启动命令：")
    log(exec_start)
    log("")

    systemctl(["daemon-reload"])
    systemctl(["enable", f"{service_name}.service"])

    if ask_yes_no("现在启动服务", True):
        systemctl(["restart", f"{service_name}.service"])
        systemctl(["status", f"{service_name}.service", "--no-pager"], check=False)

    log("")
    log("常用命令：")
    log(f"  查看状态：sudo systemctl status {service_name} --no-pager")
    log(f"  查看日志：sudo journalctl -u {service_name} -f")
    log(f"  重启服务：sudo systemctl restart {service_name}")
    log(f"  停止服务：sudo systemctl stop {service_name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
