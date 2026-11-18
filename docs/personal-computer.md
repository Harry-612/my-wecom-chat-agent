# 在个人电脑恢复

## 下载内容

登录有权访问 `Harry-612/my-wecom-chat-agent` 的 GitHub 账号，下载仓库代码及 [Releases](https://github.com/Harry-612/my-wecom-chat-agent/releases) 的历史迁移包。代码包含全部 Docker 构建文件和启动入口；大体积历史附件随 Release 资产保存。

最新资产的文件名、标签、字节数和 SHA-256 见 [`migration/latest.json`](../migration/latest.json)。本次历史包采用分片下载：`history-20261118.manifest.json` 是分片清单，`history-20261118.zip.part001` 等文件是数据分片。清单和全部分片必须放在同一个文件夹，保留原文件名；只下载仓库的代码 ZIP 不包含历史数据。

推荐使用已登录的 GitHub CLI 一次下载本次全部资产：

```powershell
gh release download portable-20261118 --repo Harry-612/my-wecom-chat-agent --pattern 'history-20261118.*' --dir "$HOME\Downloads"
```

也可以在 Release 页面逐个下载清单和全部分片。先核对分片清单本身的 SHA-256，与 `migration/latest.json` 中该资产的哈希比较：

```powershell
Get-FileHash -Algorithm SHA256 "$HOME\Downloads\history-20261118.manifest.json"
```

恢复工具会按分片清单中的顺序检查每个分片的大小与 SHA-256，合并后再核验完整 ZIP，随后检查 ZIP 内的逐文件哈希。完整 ZIP 的元数据也记录在 `migration/latest.json` 的 `assembled_archive` 中。缺少分片或校验不符时会停止恢复，不会覆盖已有状态。

## Windows 首次恢复

安装 Docker Desktop 并启动 Linux 引擎。在下载的项目根目录打开 PowerShell。

```powershell
.\scripts\start-local.ps1 -StateDirectory "$HOME\wecom-local-state" -BackupArchive "$HOME\Downloads\history-20261118.manifest.json"
```

首次构建会下载 Python 镜像、Python 依赖及 RAR 解压工具。setup 容器以只读方式挂载下载目录，在容器 `/tmp` 合并临时 ZIP，再执行解压、逐文件校验、数据库路径迁移与账号初始化，随后启动 team 和 gateway。状态目录必须是新的或空目录。

为下载分片、临时完整 ZIP 和解压后的状态数据同时预留磁盘空间，另留镜像构建空间。临时 ZIP 占用 Docker 的存储空间；Windows 上还应检查 Docker Desktop 虚拟磁盘的可用空间。恢复工具仍支持旧版单个 ZIP：将 `-BackupArchive` 指向该 ZIP 即可。

打开 <http://127.0.0.1:18790/app>。管理员账号见 `wecom-local-state/local-login.json`，数据、运营和开发账号见 `wecom-local-state/role-logins.json`。密码在这次恢复时生成，迁移包里的旧会话已清理。

后续启动使用：

```powershell
.\scripts\start-local.ps1 -StateDirectory "$HOME\wecom-local-state"
```

需要一个空白开发环境时，把 `-StateDirectory` 指向另一个新目录并直接运行同一个启动命令。端口已占用时可以加 `-Port 18792`，然后打开相应地址。修改 Dockerfile 或依赖后使用 `-Rebuild`。

## Linux 首次恢复

安装 Docker Engine 与 Compose 插件。在项目根目录执行以下命令。将分片清单和全部分片放在个人 Downloads 目录，并按迁移清单核验清单文件的 SHA-256。

```bash
gh release download portable-20261118 --repo Harry-612/my-wecom-chat-agent --pattern 'history-20261118.*' --dir "$HOME/Downloads"
sha256sum "$HOME/Downloads/history-20261118.manifest.json"
docker build --target setup -t my-wecom-chat-agent-setup:local .
docker run --rm --network none \
  --mount "type=bind,source=$HOME,target=/state-parent" \
  --mount "type=bind,source=$HOME/Downloads,target=/backup,readonly" \
  my-wecom-chat-agent-setup:local restore \
  --archive /backup/history-20261118.manifest.json --state /state-parent/wecom-local-state
export DS_LOCAL_STATE="$HOME/wecom-local-state"
docker compose up -d --build team gateway
```

setup 会把状态文件所有权设为容器使用的 uid 65532。主机读取账号文件时可能需要 `sudo cat "$HOME/wecom-local-state/role-logins.json"`。恢复单个 ZIP 时，保持 Downloads 的只读挂载，将 `--archive` 改为 `/backup/<ZIP 文件名>`。空白初始化可以在 setup 容器中执行 `init --state /state-parent/wecom-local-state`，省略数据包挂载。

## 恢复验收

- 使用新生成的三个岗位账号登录。
- 打开批次工作流，核对原有批次和供应商缩写名单。
- 查询早期、近期消息，并抽查图片、Excel、PDF 和压缩包。
- 参考迁移清单中的媒体覆盖情况。数据包保留本机已有附件，已有损坏文件会记录在包内 `manifest.json` 的警告中。
- 后续启用实时采集时，按照 [`local-run.md`](local-run.md) 配置本机授权的企微凭据、RSA 私钥和可信出口。恢复历史本身使用空白外部凭据。

## 重新导出历史

在有 Python 3.12 或更高版本的本机，从仓库根目录执行：

```powershell
python -m scripts.portable_state export --state "$HOME\wecom-local-state" --output "$HOME\Downloads\history-new.zip"
```

导出使用 SQLite 在线备份，保留业务数据及实际附件，清理会话、旧密码哈希和外部凭据。要获得跨数据库与附件完全同一时刻的快照，先停止这个本地工作台及其采集器再导出。保存新的文件哈希和覆盖信息后，将新资产放入同一私有仓库的 Release。
