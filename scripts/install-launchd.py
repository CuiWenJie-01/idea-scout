"""Install the four local services into the current macOS login session."""

import argparse
import os
import plistlib
import shutil
import subprocess
import sys
from datetime import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from ideascout.config import PROJECT_ROOT, Settings

LAUNCHCTL = "/bin/launchctl"
LOGS = PROJECT_ROOT / "logs"


def agent(name: str, command: list[str], directory: Path = PROJECT_ROOT, **keys) -> dict:
    return {
        "Label": f"com.ideascout.{name}",
        "ProgramArguments": command,
        "WorkingDirectory": str(directory),
        "RunAtLoad": True,
        "StandardOutPath": str(LOGS / f"{name}.out.log"),
        "StandardErrorPath": str(LOGS / f"{name}.err.log"),
        **keys,
    }


def jobs(
    uv: str, gateway: Path, profile: Path, port: int, daily_run_time: time
) -> list[dict]:
    dependency = ["/bin/sh", str(PROJECT_ROOT / "scripts/start-local-dependency.sh")]
    idea_scout = [uv, "run", "--locked", "python", "-m", "ideascout"]
    return [
        agent("chrome", [*dependency, "chrome", str(profile)], StartInterval=60),
        agent(
            "gateway",
            [*dependency, "gateway", uv, str(port)],
            gateway,
            StartInterval=60,
            EnvironmentVariables={
                "GATEWAY_DRY_RUN": "false",
                "GATEWAY_UV_BIN": uv,
                "GATEWAY_CDP_URL": "http://127.0.0.1:9222",
            },
        ),
        agent("bot", [*idea_scout, "bot"], KeepAlive=True, ThrottleInterval=30),
        agent(
            "daily",
            [*idea_scout, "scheduled"],
            StartCalendarInterval={
                "Hour": daily_run_time.hour,
                "Minute": daily_run_time.minute,
            },
            StartInterval=300,
        ),
    ]


def install(agents: list[dict], *, check: bool) -> None:
    domain = f"gui/{os.getuid()}"
    target = Path.home() / "Library/LaunchAgents"
    with TemporaryDirectory() as tmp:
        files = []
        for config in agents:
            path = Path(tmp) / f"{config['Label']}.plist"
            path.write_bytes(plistlib.dumps(config))
            files.append(path)
        subprocess.run(["/usr/bin/plutil", "-lint", *files], check=True)
        if check:
            return

        subprocess.run([LAUNCHCTL, "print", domain], stdout=subprocess.DEVNULL, check=True)
        target.mkdir(parents=True, exist_ok=True)
        LOGS.mkdir(exist_ok=True)
        for config in reversed(agents):
            service = f"{domain}/{config['Label']}"
            result = subprocess.run([LAUNCHCTL, "print", service], capture_output=True, check=False)
            if result.returncode == 0:
                subprocess.run([LAUNCHCTL, "bootout", service], check=True)
        for config, path in zip(agents, files):
            installed = target / path.name
            staged = installed.with_suffix(".tmp")
            staged.write_bytes(path.read_bytes())
            staged.replace(installed)
            subprocess.run([LAUNCHCTL, "enable", f"{domain}/{config['Label']}"], check=True)
            subprocess.run([LAUNCHCTL, "bootstrap", domain, installed], check=True)
            print(f"已加载 {config['Label']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="仅检查配置，不安装或启动")
    parser.add_argument("--gatecrawler-dir", type=Path, default=PROJECT_ROOT.parent / "gatecrawler")
    parser.add_argument("--chrome-profile", type=Path, default=Path.home() / "gatecrawler-chrome")
    args = parser.parse_args()
    if sys.platform != "darwin" or os.getuid() == 0:
        parser.error("请在已登录的 macOS 用户会话中运行，直接执行即可")
    uv = shutil.which("uv")
    if uv is None:
        parser.error("找不到 uv")
    gateway = args.gatecrawler_dir.expanduser().resolve() / "gateway"
    if not (gateway / "pyproject.toml").is_file():
        parser.error(f"找不到 GateCrawler 网关项目：{gateway}")
    profile = args.chrome_profile.expanduser().resolve()
    if not profile.is_dir():
        parser.error(f"找不到已有的爬虫 Chrome 配置：{profile}")
    settings = Settings(_env_file=PROJECT_ROOT / ".env")
    url = urlsplit(settings.gatecrawler_base_url)
    if url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost"} or url.path not in {"", "/"}:
        parser.error("请将 GATECRAWLER_BASE_URL 设置为本机 HTTP 网关地址")
    agents = jobs(uv, gateway, profile, url.port or 80, settings.daily_run_time)
    install(agents, check=args.check)


if __name__ == "__main__":
    main()
