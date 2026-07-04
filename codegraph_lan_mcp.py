#!/usr/bin/env python3
"""
把一个 Git 仓库发布成局域网里的 CodeGraph MCP 服务。

这个脚本不会修改 CodeGraph 项目源码。它负责：
  1. 克隆或更新目标 Git 仓库；
  2. 初始化或同步该仓库的 CodeGraph 索引；
  3. 启动 mcp-proxy，把 `codegraph serve --mcp --path <仓库目录>` 暴露为 HTTP/SSE 服务；
  4. 按固定间隔拉取 Git 更新，并刷新索引。
  5. 启动前检查 git、Git 身份、Git 远程访问权限、codegraph、uv/mcp-proxy；
  6. 默认自动安装缺失依赖，并默认自动更新 codegraph 和 mcp-proxy。

说明：
  - 私有仓库的 Git 账号、SSH key、访问令牌无法由脚本凭空生成；脚本会提前检测并给出中文错误。
  - 如果不希望脚本自动安装或更新，可以使用 --no-auto-install、--no-auto-upgrade-codegraph、
    --no-auto-upgrade-mcp-proxy 关闭。

使用示例：
  python3 codegraph_lan_mcp.py \
    --repo-url git@github.com:your-org/your-repo.git \
    --repo-dir /srv/codegraph-repos/your-repo \
    --branch main \
    --host 0.0.0.0 \
    --port 8080
"""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Iterable


stop_event = threading.Event()
sync_lock = threading.Lock()


def log(message: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {message}", flush=True)


def merged_path_env() -> dict[str, str]:
    """补齐常见用户级安装目录，避免 curl/uv 安装后当前进程找不到新命令。"""
    env = os.environ.copy()
    extra_paths = [
        str(Path.home() / ".local" / "bin"),
        str(Path.home() / ".cargo" / "bin"),
        "/usr/local/bin",
    ]
    current = env.get("PATH", "")
    env["PATH"] = os.pathsep.join([*extra_paths, current])
    return env


def refresh_process_path() -> None:
    os.environ.update(merged_path_env())


def require_command(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise SystemExit(f"缺少命令：{name}")
    return path


def run(
    cmd: Iterable[str],
    cwd: Path | None = None,
    check: bool = True,
    env: dict[str, str] | None = None,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    """运行外部命令，并把命令输出收集回来；失败时由 subprocess 抛出异常。"""
    cmd_list = [str(part) for part in cmd]
    log("$ " + " ".join(cmd_list))
    return subprocess.run(
        cmd_list,
        cwd=str(cwd) if cwd else None,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=check,
        env=env,
        timeout=timeout,
    )


def run_shell(command: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """运行需要管道的安装命令，例如 curl | sh。"""
    log("$ " + command)
    return subprocess.run(
        command,
        shell=True,
        executable="/bin/bash",
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=check,
        env=merged_path_env(),
    )


def sudo_prefix() -> list[str]:
    """非 root 用户安装系统包时自动加 sudo。"""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return []
    sudo = shutil.which("sudo")
    if sudo:
        return [sudo]
    raise SystemExit("需要安装系统包，但当前不是 root 用户，并且找不到 sudo。请先安装依赖或用 root 运行。")


def install_system_package(package_names: list[str]) -> None:
    """用当前系统可用的包管理器安装系统依赖。"""
    packages = [pkg for pkg in package_names if pkg]
    if not packages:
        return

    if shutil.which("apt-get"):
        run([*sudo_prefix(), "apt-get", "update"])
        run([*sudo_prefix(), "apt-get", "install", "-y", *packages])
        return
    if shutil.which("dnf"):
        run([*sudo_prefix(), "dnf", "install", "-y", *packages])
        return
    if shutil.which("yum"):
        run([*sudo_prefix(), "yum", "install", "-y", *packages])
        return
    if shutil.which("pacman"):
        run([*sudo_prefix(), "pacman", "-Sy", "--noconfirm", *packages])
        return
    if shutil.which("apk"):
        run([*sudo_prefix(), "apk", "add", *packages])
        return
    if shutil.which("brew"):
        run(["brew", "install", *packages])
        return

    raise SystemExit(
        "找不到支持的包管理器，无法自动安装系统依赖。"
        f"请手动安装：{' '.join(packages)}"
    )


def ensure_system_command(name: str, package_name: str, auto_install: bool) -> str:
    """检查系统命令；缺失时按配置自动安装。"""
    path = shutil.which(name)
    if path:
        return path
    if not auto_install:
        raise SystemExit(f"缺少命令：{name}。可以加 --auto-install 自动安装，或手动安装 {package_name}。")

    log(f"缺少 {name}，准备自动安装系统包 {package_name}")
    install_system_package([package_name])
    refresh_process_path()
    return require_command(name)


def ensure_downloader(auto_install: bool) -> str:
    """确保系统有 curl 或 wget，用于安装 codegraph/uv。"""
    curl = shutil.which("curl")
    if curl:
        return "curl"
    wget = shutil.which("wget")
    if wget:
        return "wget"
    if not auto_install:
        raise SystemExit("缺少 curl 或 wget。请手动安装，或启用 --auto-install。")

    log("缺少 curl/wget，准备自动安装 curl")
    install_system_package(["curl"])
    refresh_process_path()
    if shutil.which("curl"):
        return "curl"
    if shutil.which("wget"):
        return "wget"
    raise SystemExit("自动安装后仍找不到 curl/wget。")


def install_codegraph(auto_install: bool) -> str:
    """安装 CodeGraph CLI。"""
    if not auto_install:
        raise SystemExit("缺少 codegraph。请先安装，或启用 --auto-install。")

    downloader = ensure_downloader(auto_install)
    log("缺少 codegraph，准备自动安装 CodeGraph CLI")
    if downloader == "curl":
        run_shell("curl -fsSL https://raw.githubusercontent.com/colbymchenry/codegraph/main/install.sh | sh")
    else:
        run_shell("wget -qO- https://raw.githubusercontent.com/colbymchenry/codegraph/main/install.sh | sh")
    refresh_process_path()
    return require_command("codegraph")


def ensure_codegraph(explicit: str | None, auto_install: bool, auto_upgrade: bool) -> str:
    """确保 codegraph 可用，并按配置自动升级。"""
    codegraph_bin = explicit or shutil.which("codegraph")
    if not codegraph_bin:
        codegraph_bin = install_codegraph(auto_install)

    if auto_upgrade:
        log("检查并自动更新 CodeGraph")
        result = run([codegraph_bin, "upgrade"], check=False)
        if result.stdout.strip():
            log(result.stdout.strip())
    return codegraph_bin


def ensure_uv(auto_install: bool) -> str:
    """确保 uv 可用；mcp-proxy 推荐通过 uv tool 安装。"""
    uv = shutil.which("uv")
    if uv:
        return uv
    uvx = shutil.which("uvx")
    if uvx:
        return uvx
    if not auto_install:
        raise SystemExit("缺少 uv/uvx，无法自动运行或安装 mcp-proxy。请安装 uv，或传入 --mcp-proxy-bin。")

    downloader = ensure_downloader(auto_install)
    log("缺少 uv/uvx，准备自动安装 uv")
    if downloader == "curl":
        run_shell("curl -LsSf https://astral.sh/uv/install.sh | sh")
    else:
        run_shell("wget -qO- https://astral.sh/uv/install.sh | sh")
    refresh_process_path()
    return require_command("uv")


def install_or_update_mcp_proxy(auto_install: bool, auto_upgrade: bool) -> list[str]:
    """确保 mcp-proxy 可用；优先安装成独立工具，失败时退回 uvx 临时运行。"""
    proxy = shutil.which("mcp-proxy")
    uv = shutil.which("uv")

    if proxy:
        if auto_upgrade and uv:
            log("检查并自动更新 mcp-proxy")
            result = run([uv, "tool", "upgrade", "mcp-proxy"], check=False)
            if result.stdout.strip():
                log(result.stdout.strip())
        return [proxy]

    uv = ensure_uv(auto_install)
    if Path(uv).name == "uvx":
        return [uv, "mcp-proxy"]

    if auto_install:
        log("缺少 mcp-proxy，准备通过 uv tool install mcp-proxy 自动安装")
        result = run([uv, "tool", "install", "mcp-proxy"], check=False, env=merged_path_env())
        if result.returncode != 0 and "already installed" not in result.stdout.lower():
            raise SystemExit(f"mcp-proxy 自动安装失败：\n{result.stdout}")
        refresh_process_path()
        proxy = shutil.which("mcp-proxy")
        if proxy:
            return [proxy]

    uvx = shutil.which("uvx")
    if uvx:
        return [uvx, "mcp-proxy"]
    return [uv, "tool", "run", "mcp-proxy"]


def resolve_proxy_command(explicit: str | None, auto_install: bool, auto_upgrade: bool) -> list[str]:
    """确定 mcp-proxy 的启动命令。优先使用用户传入的路径，其次自动安装或使用 uvx。"""
    if explicit:
        return [explicit]
    return install_or_update_mcp_proxy(auto_install, auto_upgrade)


def configure_git_identity(name: str | None, email: str | None) -> None:
    """按传入参数配置全局 Git 用户名和邮箱。"""
    if name:
        run(["git", "config", "--global", "user.name", name])
    if email:
        run(["git", "config", "--global", "user.email", email])


def read_git_config(key: str) -> str:
    result = run(["git", "config", "--global", "--get", key], check=False)
    return result.stdout.strip()


def check_git_identity(strict: bool) -> None:
    """检查 Git 用户名/邮箱。拉代码不一定需要，但服务器长期运行时最好配置清楚。"""
    name = read_git_config("user.name")
    email = read_git_config("user.email")
    if name and email:
        log(f"Git 身份：{name} <{email}>")
        return

    message = (
        "Git 全局用户名或邮箱未配置。可以用参数自动配置："
        " --git-user-name '你的名字' --git-user-email 'you@example.com'"
    )
    if strict:
        raise SystemExit(message)
    log("提醒：" + message)


def repo_remote_url(repo_dir: Path, fallback: str | None) -> str | None:
    if repo_dir.exists() and (repo_dir / ".git").exists():
        result = run(["git", "remote", "get-url", "origin"], cwd=repo_dir, check=False)
        url = result.stdout.strip()
        if result.returncode == 0 and url:
            return url
    return fallback


def looks_like_ssh_url(url: str) -> bool:
    return url.startswith("git@") or url.startswith("ssh://")


def check_ssh_ready(strict: bool) -> None:
    """检查 SSH 私钥是否存在；私有 Git 仓库通常需要它。"""
    ssh = shutil.which("ssh")
    ssh_dir = Path.home() / ".ssh"
    key_files = []
    if ssh_dir.exists():
        key_files = [
            p for p in ssh_dir.iterdir()
            if p.is_file()
            and not p.name.endswith(".pub")
            and (p.name.startswith("id_") or p.name in {"github", "gitlab", "gitee"})
        ]

    if ssh and key_files:
        log("检测到 SSH 和本地私钥，可用于访问 SSH Git 仓库")
        return

    message = (
        "当前 Git 远程地址使用 SSH，但没有检测到 ssh 命令或 ~/.ssh 下的私钥。"
        "请先在服务器配置 Git 账号 SSH key，例如 `ssh-keygen -t ed25519 -C you@example.com`，"
        "再把公钥添加到 Git 平台账号。"
    )
    if strict:
        raise SystemExit(message)
    log("提醒：" + message)


def check_git_remote_access(repo_url: str | None, repo_dir: Path, branch: str | None, strict: bool) -> None:
    """用 git ls-remote 做一次非交互式认证检查，提前发现账号/权限问题。"""
    url = repo_remote_url(repo_dir, repo_url)
    if not url:
        return
    if looks_like_ssh_url(url):
        check_ssh_ready(strict)

    env = merged_path_env()
    env["GIT_TERMINAL_PROMPT"] = "0"
    cmd = ["git", "ls-remote", "--heads", url]
    if branch:
        cmd.append(branch)
    try:
        result = run(cmd, check=False, env=env, timeout=30)
    except subprocess.TimeoutExpired:
        message = f"Git 远程仓库访问检查超时：{url}"
        if strict:
            raise SystemExit(message)
        log("提醒：" + message)
        return
    if result.returncode == 0:
        log("Git 远程仓库访问检查通过")
        return

    message = (
        "无法访问 Git 远程仓库，通常是 Git 账号、SSH key、访问令牌或仓库权限问题。\n"
        f"远程地址：{url}\n"
        f"输出：\n{result.stdout}"
    )
    if strict:
        raise SystemExit(message)
    log("提醒：" + message)


def clone_or_update_repo(repo_url: str | None, repo_dir: Path, branch: str | None) -> bool:
    """
    克隆或更新目标仓库。

    返回 True 表示工作区可能发生变化，需要刷新 CodeGraph 索引。
    """
    if repo_dir.exists() and (repo_dir / ".git").exists():
        before = run(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
        pull_cmd = ["git", "pull", "--ff-only"]
        if branch:
            pull_cmd.extend(["origin", branch])
        out = run(pull_cmd, cwd=repo_dir).stdout.strip()
        after = run(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
        if out:
            log(out)
        return before != after

    if repo_dir.exists() and any(repo_dir.iterdir()):
        raise SystemExit(f"{repo_dir} 已存在，但它不是一个空目录，也不是 Git 仓库")
    if not repo_url:
        raise SystemExit("当 --repo-dir 还不是 Git 仓库时，必须提供 --repo-url")

    repo_dir.parent.mkdir(parents=True, exist_ok=True)
    clone_cmd = ["git", "clone"]
    if branch:
        clone_cmd.extend(["--branch", branch])
    clone_cmd.extend([repo_url, str(repo_dir)])
    run(clone_cmd)
    return True


def codegraph_index_exists(repo_dir: Path) -> bool:
    """判断目标仓库是否已经存在 CodeGraph 索引数据库。"""
    return (repo_dir / ".codegraph" / "codegraph.db").exists()


def sync_codegraph(codegraph_bin: str, repo_dir: Path, initial: bool = False) -> None:
    """初始化或增量同步 CodeGraph 索引；加锁避免定时任务和首次同步并发执行。"""
    with sync_lock:
        if initial or not codegraph_index_exists(repo_dir):
            run([codegraph_bin, "init", str(repo_dir), "--index"])
        else:
            run([codegraph_bin, "sync", str(repo_dir), "--quiet"])


def pull_loop(args: argparse.Namespace, codegraph_bin: str) -> None:
    """后台循环：定时 git pull，并在代码变化后刷新 CodeGraph 索引。"""
    while not stop_event.wait(args.pull_interval):
        try:
            changed = clone_or_update_repo(args.repo_url, args.repo_dir, args.branch)
            if changed or args.sync_even_without_changes:
                sync_codegraph(codegraph_bin, args.repo_dir)
            else:
                log("Git 没有变化，跳过索引同步")
        except subprocess.CalledProcessError as exc:
            log(f"命令执行失败，退出码 {exc.returncode}：\n{exc.stdout}")
        except Exception as exc:
            log(f"定时拉取/同步循环出错：{exc}")


def start_proxy(args: argparse.Namespace, proxy_cmd: list[str], codegraph_bin: str) -> subprocess.Popen[str]:
    """启动 mcp-proxy，把本地 stdio MCP 服务转换成局域网可访问的 HTTP/SSE 服务。"""
    env = os.environ.copy()
    env.setdefault("CODEGRAPH_MCP_DEBUG", "0")

    cmd = [
        *proxy_cmd,
        "--host",
        args.host,
        "--port",
        str(args.port),
        "--cwd",
        str(args.repo_dir),
        "--pass-environment",
    ]
    if args.allow_origin:
        cmd.extend(["--allow-origin", args.allow_origin])
    cmd.extend([
        "--",
        codegraph_bin,
        "serve",
        "--mcp",
        "--path",
        str(args.repo_dir),
        "--no-watch",
    ])

    log("正在启动局域网 MCP 服务")
    log("$ " + " ".join(cmd))
    return subprocess.Popen(cmd, env=env, text=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="把一个 Git 仓库发布成局域网里的 CodeGraph MCP 服务")
    parser.add_argument("--repo-url", help="Git 仓库地址。如果 --repo-dir 还没有克隆仓库，则必须提供。")
    parser.add_argument("--repo-dir", required=True, type=Path, help="目标仓库在服务器上的本地目录。")
    parser.add_argument("--branch", help="要克隆或拉取的分支，例如 main。")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址。局域网访问通常用 0.0.0.0。")
    parser.add_argument("--port", type=int, default=8080, help="监听端口。")
    parser.add_argument("--pull-interval", type=int, default=300, help="两次 git pull 之间的间隔秒数。")
    parser.add_argument("--sync-even-without-changes", action="store_true", help="即使 Git HEAD 没变化，也强制执行 codegraph sync。")
    parser.add_argument("--codegraph-bin", help="codegraph 可执行文件路径。默认从 PATH 查找。")
    parser.add_argument("--mcp-proxy-bin", help="mcp-proxy 可执行文件路径。默认从 PATH 查找，找不到再尝试 uvx。")
    parser.add_argument("--allow-origin", default="", help="浏览器客户端的 CORS 来源，例如 '*'。留空表示不启用 CORS。")
    parser.add_argument("--auto-install", action=argparse.BooleanOptionalAction, default=True, help="缺少 git/curl/codegraph/uv/mcp-proxy 时自动安装。默认开启。")
    parser.add_argument("--auto-upgrade-codegraph", action=argparse.BooleanOptionalAction, default=True, help="启动前自动执行 codegraph upgrade。默认开启。")
    parser.add_argument("--auto-upgrade-mcp-proxy", action=argparse.BooleanOptionalAction, default=True, help="启动前自动更新 mcp-proxy。默认开启。")
    parser.add_argument("--git-user-name", help="自动写入 `git config --global user.name` 的用户名。")
    parser.add_argument("--git-user-email", help="自动写入 `git config --global user.email` 的邮箱。")
    parser.add_argument("--strict-git-identity-check", action="store_true", help="Git 用户名或邮箱未配置时直接退出。默认只提醒。")
    parser.add_argument("--skip-git-remote-check", action="store_true", help="跳过 Git 远程仓库账号/权限检查。")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    args.repo_dir = args.repo_dir.expanduser().resolve()

    refresh_process_path()
    ensure_system_command("git", "git", args.auto_install)
    configure_git_identity(args.git_user_name, args.git_user_email)
    check_git_identity(args.strict_git_identity_check)
    if not args.skip_git_remote_check:
        check_git_remote_access(args.repo_url, args.repo_dir, args.branch, strict=True)

    codegraph_bin = ensure_codegraph(
        args.codegraph_bin,
        auto_install=args.auto_install,
        auto_upgrade=args.auto_upgrade_codegraph,
    )
    proxy_cmd = resolve_proxy_command(
        args.mcp_proxy_bin,
        auto_install=args.auto_install,
        auto_upgrade=args.auto_upgrade_mcp_proxy,
    )

    def handle_signal(signum: int, _frame: object) -> None:
        log(f"收到信号 {signum}，准备停止服务")
        stop_event.set()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    changed = clone_or_update_repo(args.repo_url, args.repo_dir, args.branch)
    sync_codegraph(codegraph_bin, args.repo_dir, initial=changed or not codegraph_index_exists(args.repo_dir))

    worker = threading.Thread(target=pull_loop, args=(args, codegraph_bin), daemon=True)
    worker.start()

    proxy = start_proxy(args, proxy_cmd, codegraph_bin)
    log(f"MCP SSE 地址：http://{args.host}:{args.port}/sse")
    log(f"MCP Streamable HTTP 地址（取决于客户端和 mcp-proxy 版本是否支持）：http://{args.host}:{args.port}/mcp")

    while not stop_event.is_set():
        rc = proxy.poll()
        if rc is not None:
            log(f"mcp-proxy 已退出，退出码 {rc}")
            stop_event.set()
            return rc
        time.sleep(1)

    proxy.terminate()
    try:
        proxy.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proxy.kill()
        proxy.wait(timeout=5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
