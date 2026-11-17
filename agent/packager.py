from __future__ import annotations

"""Employee portable package builder.

Produces a folder (and zip) that can be copied to any Windows PC:

    示例企业资料整理智能体-员工版-20261020/
        首次配置.cmd          one-time wizard: unlock netdisk credentials
        启动审核工作台.cmd      start the local review workbench
        启动13步报告.cmd      open the standalone SOP report
        agent/ frontend/ sop/ code + UI + rules
        runtime/python/       bundled embeddable CPython
        work/deps3/           third-party wheels (pure runtime deps)
        config/               config template + encrypted netdisk bundle
        data/                 archive.db snapshot (+ optional media)
        reports/              latest generated reports
        docs/                 manuals and rule documents

Secrets are handled in two steps so the package itself never needs a
password in clear text:

1. The boss creates ``config/netdisk.credentials.portable.json`` -- AES-GCM
   encrypted with a passphrase (``netdisk-setup --portable``).  The file
   travels with the package.
2. On the employee PC, ``首次配置.cmd`` asks for that passphrase once and
   writes a machine-local ``config/netdisk.credentials.enc`` (Windows DPAPI,
   current user).  Every later run is unattended.

The WeCom archive secret and the cloud server password are never included.
"""

import json
import shutil
import zipfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Iterable

SHANGHAI = timezone(timedelta(hours=8))

PACKAGE_PREFIX = "示例企业资料整理智能体-员工版"

RUNTIME_EXCLUDE = {"__pycache__", "*.pyc", "*.pyo"}


def _stamp() -> str:
    return datetime.now(SHANGHAI).strftime("%Y%m%d")


def _ignore_pycache(directory: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        if name == "__pycache__" or name.endswith((".pyc", ".pyo")):
            ignored.add(name)
    return ignored


def _copy_tree(source: Path, target: Path, skip: Iterable[Path] = ()) -> int:
    if not source.exists():
        return 0
    skip_set = {Path(item).resolve() for item in skip}
    count = 0
    target.mkdir(parents=True, exist_ok=True)
    for item in sorted(source.iterdir()):
        if item.name == "__pycache__":
            continue
        try:
            if item.resolve() in skip_set:
                continue
        except OSError:
            continue
        if item.is_dir():
            count += _copy_tree(item, target / item.name, skip_set)
        else:
            shutil.copy2(item, target / item.name)
            count += 1
    return count


REPORT_FILE_ALLOWLIST = (
    "latest.json", "latest.md", "sop_run.json", "sop_run.md", "sop_run.html", "sop_run.xlsx",
    "gates.json", "conversations.xlsx", "conversations.html", "conversations.json",
    "all_messages.xlsx", "all_messages.html", "all_messages.json",
    "ota_draft.xlsx", "netdisk_check.json",
)


def _copy_reports(reports_dir: Path, target: Path, skip: Iterable[Path] = ()) -> int:
    """Copy only the generated report files -- never previous package folders."""
    if not reports_dir.exists():
        return 0
    target.mkdir(parents=True, exist_ok=True)
    skip_set = {Path(item).resolve() for item in skip}
    count = 0
    for name in REPORT_FILE_ALLOWLIST:
        source = reports_dir / name
        if not source.exists():
            continue
        try:
            if source.resolve() in skip_set:
                continue
        except OSError:
            continue
        shutil.copy2(source, target / name)
        count += 1
    return count


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _read_endpoint_from_credentials(data_home: Path) -> tuple[str, str]:
    """Read the employee read-only endpoint from the local credentials.

    The token is kept out of the source tree: it is copied in at packaging
    time from ``config/credentials.local.json`` (which never ships as code).
    """
    path = Path(data_home) / "config" / "credentials.local.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        cloud = data.get("cloud_server") or {}
        return str(cloud.get("read_url") or ""), str(cloud.get("read_token") or "")
    except Exception:
        return "", ""


def _config_template(agent_home_note: str, read_url: str = "", read_token: str = "") -> str:
    """A credentials file without any real secret."""
    return json.dumps({
        "_note": "员工现场配置模板。企微存档与云服务器密钥不随包分发；"
                 "会话采集在云端完成，员工端只做本地核对与审核。",
        "wecom_archive": {
            "corpid": "",
            "secret": "",
            "private_key_path": "",
            "public_key_path": "",
            "_note": "员工端不需要；需要时由管理员在本机单独配置。",
        },
        "cloud_server": {
            "_note": "员工端通过只读接口拉取最新聊天数据；不含 SSH 密码。",
            "read_url": read_url,
            "read_token": read_token,
        },
        "netdisk": {
            "host": "192.0.2.42",
            "share": "示例企业",
            "credential_path": "config/netdisk.credentials.enc",
            "credential_scheme": "dpapi_current_user",
            "write_policy": "read_only_until_confirmed",
            "_note": "首次配置.cmd 会用可移植凭据包的口令在本机生成 DPAPI 凭据文件。",
        },
        "_agent_home": agent_home_note,
    }, ensure_ascii=False, indent=2)


def _setup_cmd() -> str:
    return (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "title 示例企业资料整理智能体 - 首次配置\r\n"
        "cd /d \"%~dp0\"\r\n"
        "if not exist \"runtime\\python\\python.exe\" (\r\n"
        "  echo [错误] 缺少内置 Python 运行时，请重新获取完整压缩包。\r\n"
        "  pause\r\n"
        "  exit /b 1\r\n"
        ")\r\n"
        "echo.\r\n"
        "echo ============================================\r\n"
        "echo   示例企业资料整理智能体 - 首次配置向导\r\n"
        "echo ============================================\r\n"
        "echo.\r\n"
        "echo 这一步只在本机做一次：把随包携带的加密凭据包解开，\r\n"
        "echo 用本机 Windows 账号加密保存，之后不再需要输入口令。\r\n"
        "echo.\r\n"
        "echo 请向管理员索取\"凭据包口令\"。\r\n"
        "echo.\r\n"
        "\"runtime\\python\\python.exe\" -m agent.cli netdisk-unlock\r\n"
        "if errorlevel 1 (\r\n"
        "  echo.\r\n"
        "  echo [失败] 凭据解锁未完成，网盘相关功能暂不可用。\r\n"
        "  echo        可先使用报告与审核工作台，稍后重试本步骤。\r\n"
        "  pause\r\n"
        "  exit /b 1\r\n"
        ")\r\n"
        "echo.\r\n"
        "echo [完成] 配置成功，现在可以双击\"启动审核工作台.cmd\"。\r\n"
        "pause\r\n"
    )


def _workbench_cmd() -> str:
    # 用 pythonw 静默启动：不再常驻一个黑窗口；日志写到 logs\workbench.log。
    return (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "cd /d \"%~dp0\"\r\n"
        "if not exist \"runtime\\python\\pythonw.exe\" (\r\n"
        "  echo [错误] 缺少内置 Python 运行时，请先双击\"首次配置.cmd\"或重新获取完整包。\r\n"
        "  pause\r\n"
        "  exit /b 1\r\n"
        ")\r\n"
        "set \"AGENT_HOME=%~dp0\"\r\n"
        "set \"PYTHONPATH=%~dp0work\\deps3;%~dp0\"\r\n"
        "if not exist \"logs\" mkdir \"logs\"\r\n"
        "start \"\" \"%~dp0runtime\\python\\pythonw.exe\" -m agent.cli workbench --port 5173 >> \"%~dp0logs\\workbench.log\" 2>&1\r\n"
        "exit /b 0\r\n"
    )


def _stop_cmd() -> str:
    # 单引号避免与 cmd 的外层双引号冲突（原来 -Filter "Name='...'" 会把命令截断）
    ps = (
        "Get-CimInstance Win32_Process "
        "| Where-Object { $_.Name -eq 'pythonw.exe' -and $_.CommandLine -like '*agent.cli*workbench*' } "
        "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
    )
    return (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "echo 正在关闭审核工作台...\r\n"
        'powershell -NoProfile -Command "' + ps + '"\r\n'
        "echo 已关闭。\r\n"
        "timeout /t 2 >nul\r\n"
    )


def _report_cmd() -> str:
    return (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "title 示例企业资料整理智能体 - 生成 13 步报告\r\n"
        "cd /d \"%~dp0\"\r\n"
        "if not exist \"runtime\\python\\python.exe\" (\r\n"
        "  echo [错误] 缺少内置 Python 运行时，请重新获取完整压缩包。\r\n"
        "  pause\r\n"
        "  exit /b 1\r\n"
        ")\r\n"
        "set \"AGENT_HOME=%~dp0\"\r\n"
        "set \"PYTHONPATH=%~dp0work\\deps3;%~dp0\"\r\n"
        "echo 正在按本包内的数据快照重新执行 13 步流程...\r\n"
        "echo.\r\n"
        "\"runtime\\python\\python.exe\" -m agent.cli run\r\n"
        "if errorlevel 1 (\r\n"
        "  echo.\r\n"
        "  echo [失败] 13 步流程执行出错，请把上面的报错发给管理员。\r\n"
        "  pause\r\n"
        "  exit /b 1\r\n"
        ")\r\n"
        "echo.\r\n"
        "if exist \"reports\\sop_run.html\" (\r\n"
        "  start \"\" \"reports\\sop_run.html\"\r\n"
        ") else (\r\n"
        "  echo 未生成 reports\\sop_run.html，请把上面的报错发给管理员。\r\n"
        "  pause\r\n"
        ")\r\n"
    )


def _build_readme(package_name: str, stats: dict[str, Any]) -> str:
    return f"""# 示例企业资料整理智能体｜员工现场版

生成时间：{datetime.now(SHANGHAI).strftime('%Y-%m-%d %H:%M')}
包名：{package_name}

## 这个包是什么

一台自带 Python 的工作台：13 步 SOP 规则引擎 + 审核工作台前端 + 报告导出。

- **读**：从云端只读接口拉最新聊天记录（不需要服务器密码，只能读、不能改）。
- **不做**：不采集企微原始数据、不发送消息、不自动写网盘。
- 员工端只做**本地核对与人工确认**，所有对外发送和外部写入都要人确认。

## 第一次使用（只做一次）

1. 双击 `首次配置.cmd`。
2. 输入管理员发给你的**凭据包口令**（用于解开随包的加密网盘凭据）。
3. 成功后本机会生成 `config\\netdisk.credentials.enc`（Windows DPAPI 加密，仅当前账号可读）。
4. 之后不再需要口令。

口令错误或没有口令时，报告与审核工作台仍可正常使用，只有网盘相关功能不可用。

## 日常使用（只需要这一个）

**双击 `启动审核工作台.cmd`** 就够了，它会自动做完三件事：

1. 在后台启动服务（**不会弹黑窗口**）；
2. 从云端拉取最新聊天记录并重新计算 13 步；
3. 打开浏览器进入工作台，页面顶部会显示同步进度。

服务在后台运行，关掉浏览器不影响。不需要时双击 **`关闭审核工作台.cmd`** 停止。

启动日志在 `logs\workbench.log`，出问题时把这个文件发给管理员。

进去以后：

- 右上角 **「同步最新数据」**：点一下就重新拉云端最新数据并刷新报告（约 10 秒）。看到「已同步到 XXXX-XX-XX XX:XX」就说明是最新的。
- 右上角 **「打开 13 步报告」**：打开刚刚同步生成的完整报告（每次都是最新的，不会读到旧缓存）。
- 顶部会显示 **「数据截止 ...」**，这一行就是当前数据的新鲜度。

`启动13步报告.cmd` 仍然保留，作用和「同步最新数据」按钮一样（不打开浏览器，只生成报告）。

## 人工确认规则（不要跳过）

- 所有**对外发送**（供应商追问、运营通知、价格变动提醒）必须人工确认后才发出。
- 所有**外部写入**（金山 Ota 表、网盘）必须人工确认后才写入。
- 涉及价格承诺、认证适用性、图片同款、收款账号的不确定项，一律进人工确认队列，不猜值。

## 目录说明

| 目录 | 内容 |
| --- | --- |
| `agent/` | 13 步 SOP 引擎、规则库、报告与工作台服务 |
| `frontend/` | 审核工作台前端（纯静态，无外部依赖） |
| `sop/` | 13 步定义与命名归档规则 |
| `runtime/python/` | 内置 Python 运行时（3.13，绿色免安装） |
| `work/deps3/` | 第三方依赖（openpyxl / Pillow / pypdf / PyYAML / pycryptodome 等） |
| `config/` | 配置模板与加密凭据 |
| `data/` | 会话存档快照 `archive.db`（供离线核对） |
| `reports/` | 生成的报告（Excel / HTML / JSON） |
| `docs/` | 使用说明与规则文档 |

## 包内统计

- 数据快照消息数：{stats.get('message_count', 'n/a')}
- 批次 / SKU：{stats.get('batch_count', 'n/a')} / {stats.get('sku_count', 'n/a')}
- 待人工确认：{stats.get('pending_gate_count', 'n/a')}
- 媒体文件：{stats.get('media_files', 'n/a')} 个（{'已包含' if stats.get('with_media') else '未包含'}）

## 边界

- 会话存档为只读；发送能力需要管理员单独开通企业微信应用凭据。
- 本包不含企微密钥、私钥、云服务器密码的明文。
- 网盘 `\\\\192.0.2.42\\示例企业` 权限由公司控制；默认只读，写入需显式确认。
"""


def _redact_package(root: Path, data_home: Path) -> dict[str, Any]:
    """Strip known credentials from every artefact that leaves the machine.

    The archive contains raw chat history, and a real credential was pasted
    into a chat at some point.  A package that ships that text would hand
    the secret to every employee, so it is masked before packaging.
    """
    from .redact import (
        redact_database,
        redact_text_file,
        redact_workbook,
        secret_values,
    )

    credentials: dict[str, Any] = {}
    credentials_file = Path(data_home) / "config" / "credentials.local.json"
    if credentials_file.exists():
        try:
            credentials = json.loads(credentials_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            credentials = {}
    secrets = secret_values(credentials, data_home)
    if not secrets:
        return {"cells": 0, "files": 0}

    cells = 0
    files = 0
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        if suffix == ".db":
            cells += redact_database(path, secrets)
        elif suffix == ".xlsx":
            cells += redact_workbook(path, secrets)
        elif suffix in (".json", ".html", ".md", ".txt", ".csv", ".yaml", ".yml"):
            if redact_text_file(path, secrets):
                files += 1
    return {"cells": cells, "files": files, "secret_count": len(secrets)}


def build_employee_package(
    *,
    source_root: Path,
    data_home: Path,
    reports_dir: Path,
    output_dir: Path,
    package_name: str | None = None,
    with_media: bool = False,
    include_runtime: bool = True,
    portable_credential: Path | None = None,
    run_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble the portable employee package on disk and zip it."""
    source_root = Path(source_root)
    data_home = Path(data_home)
    reports_dir = Path(reports_dir)
    output_dir = Path(output_dir)
    name = package_name or f"{PACKAGE_PREFIX}-{_stamp()}"
    # Stage in a temporary directory so the deliverable stays a single zip in
    # the chosen output folder instead of leaving a 130 MB unpacked tree there.
    import tempfile

    staging = Path(tempfile.mkdtemp(prefix="dhpkg-"))
    root = staging / name
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)

    copied: dict[str, int] = {}

    # 1. code + UI + rules
    copied["agent"] = _copy_tree(source_root / "agent", root / "agent")
    copied["frontend"] = _copy_tree(source_root / "frontend", root / "frontend")
    copied["sop"] = _copy_tree(source_root / "sop", root / "sop")
    if (source_root / "docs").exists():
        copied["docs"] = _copy_tree(source_root / "docs", root / "docs")
    if (source_root / "requirements.txt").exists():
        shutil.copy2(source_root / "requirements.txt", root / "requirements.txt")

    # 2. runtime + dependencies
    if include_runtime and (source_root / "runtime" / "python").exists():
        copied["runtime"] = _copy_tree(source_root / "runtime" / "python", root / "runtime" / "python")
    if (source_root / "work" / "deps3").exists():
        copied["deps3"] = _copy_tree(source_root / "work" / "deps3", root / "work" / "deps3")

    # 3. config: template + portable credential bundle
    config_dir = root / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    read_url, read_token = _read_endpoint_from_credentials(data_home)
    _write(config_dir / "credentials.local.json", _config_template("包根目录", read_url, read_token))
    participants = data_home / "config" / "participants.json"
    if participants.exists():
        shutil.copy2(participants, config_dir / "participants.json")
    bundle = Path(portable_credential) if portable_credential else None
    if bundle and bundle.exists():
        shutil.copy2(bundle, config_dir / bundle.name)
    else:
        _write(config_dir / "netdisk.credentials.portable.json", json.dumps({
            "_warning": "尚未生成可移植凭据包。管理员执行 "
                        "`netdisk-setup --portable` 后把该文件放到此目录。",
            "scheme": "portable-aes",
        }, ensure_ascii=False, indent=2))

    # 4. data snapshot
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db = data_home / "data" / "archive.db"
    if db.exists():
        shutil.copy2(db, data_dir / "archive.db")
    media_files = 0
    media_source = data_home / "data" / "media"
    if with_media and media_source.exists():
        media_files = _copy_tree(media_source, data_dir / "media")

    # 5. reports
    copied["reports"] = _copy_reports(reports_dir, root / "reports", skip=[root])

    # 6. redact anything that leaves the machine
    redactions = _redact_package(root, data_home)

    # 6. launchers
    _write(root / "首次配置.cmd", _setup_cmd())
    _write(root / "启动审核工作台.cmd", _workbench_cmd())
    _write(root / "关闭审核工作台.cmd", _stop_cmd())
    _write(root / "启动13步报告.cmd", _report_cmd())

    stats = dict(run_summary or {})
    stats["media_files"] = media_files
    stats["with_media"] = with_media
    stats["redacted_cells"] = redactions.get("cells", 0)
    _write(root / "员工现场使用说明.md", _build_readme(name, stats))

    archive = output_dir / f"{name}.zip"
    if archive.exists():
        archive.unlink()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zip_file:
        for path in sorted(root.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                zip_file.write(path, path.relative_to(staging))

    shutil.rmtree(staging, ignore_errors=True)

    return {
        "name": name,
        "directory": str(archive.parent),
        "zip": str(archive),
        "zip_mb": round(archive.stat().st_size / 1024 / 1024, 2),
        "files": copied,
        "media_files": media_files,
        "with_media": with_media,
        "has_portable_credential": bool(bundle and bundle.exists()),
        "redactions": redactions,
    }
