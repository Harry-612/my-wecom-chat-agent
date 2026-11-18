# 在本机启动

新电脑恢复历史或初始化空白工作台，优先按 [个人电脑恢复指南](personal-computer.md) 执行。Windows 的 `scripts/start-local.ps1` 已支持 `-BackupArchive`、自动初始化以及 `-Port`。下面保留样例和各服务的独立启动方式。

## 预览 13 步 SOP 报告

在仓库根目录使用 Python 3.12 或 3.13 运行以下命令。在 Windows 上可以将 `python` 替换为 `py -3.13`。

```sh
python -m scripts.preview
```

打开 <http://127.0.0.1:5173/>。页面复用项目的报告渲染器和步骤定义，展示一个合成批次及一条缺失重量的待确认事项。预览使用 Python 标准库，无需安装依赖、申请凭据或准备数据库。端口冲突时可运行 `python -m scripts.preview --port 5174`。使用 Ctrl+C 结束。

健康状态地址是 `/api/health`。预览只提供报告和健康状态，未接入团队登录、消息存档、网盘、模型调用或外发操作。

使用 Docker 预览同一个样例可运行 `docker compose --profile preview up -d --build preview`。样例服务不挂载任何业务目录。

## 在本地 Docker 打开真实团队系统

默认的 `team` 服务使用原团队网页和后端，监听宿主机 <http://127.0.0.1:18790/>。使用个人保存的独立数据副本，勿将旧系统正在写入的数据库直接挂入。以 PowerShell 为例：

```powershell
$env:DS_LOCAL_STATE = 'D:/ds/my-wecom-chat-agent-local'
docker compose up -d --build team gateway
docker compose ps
```

首次标准构建会拉取官方 Python 基础镜像并安装 `requirements-team.txt`。团队服务需要以下本地目录结构：

```text
<DS_LOCAL_STATE>/
  config/   credentials.local.json、participants.json、可选的非机密字段映射
  data/     archive.db、team.db、原有索引和元数据
  media/    独立附件副本
  reports/  独立报告副本
  logs/     本地运行记录
```

本地模式下 `credentials.local.json` 可用空对象 `{}`；请使用旧系统的参与人员配置副本，或同结构的空白模板。SQLite 快照应通过一致性备份或在原数据停止写入后取得，同时迁移依赖的索引。通过启动脚本初始化或恢复的工作台使用状态目录 `local-login.json` 和 `role-logins.json` 中新生成的账号密码；原电脑未经恢复的现有副本仍使用其原账号密码。只有在需要新建管理员时才设置当前终端的 `TEAM_ADMIN_USER`、`TEAM_ADMIN_PASS`，该配置不会重置已有用户。健康检查接口为 `/api/client_version`。

团队后端只接入 Docker 内部网络。单独的转发容器将宿主机回环端口转发到固定的团队服务地址，不挂载业务数据。配置、附件以只读方式挂载，数据、报告与日志的副本可以写入。团队服务未启动旧 supervisor 的隧道、采集、姓名同步或定时重算任务。外发、金山实际写入和网盘执行器接口在此入口返回 403，Python 主动对外建立连接也会被拒绝。历史消息和报表能展示多少取决于副本已有的数据及附件。

### 仅限已有旧镜像的电脑

如果这台电脑已经缓存了 `wecom-agent:local-20261116`，可在同一终端使用以下命令免下载启动：

```powershell
docker compose -f compose.yaml -f compose.cached-local.yaml up -d --no-build --pull never team gateway
docker compose -f compose.yaml -f compose.cached-local.yaml ps
```

这条路径利用本机现有镜像里的 Python 和依赖，仓库覆盖容器的 `/app`，并强制使用本地模式入口。旧镜像仅供本机使用。要在其他机器分发镜像，请从仓库的 Dockerfile 正常构建。停止本机服务可运行 `docker compose down`。默认的项目名为 `my-wecom-chat-agent-local`，与旧容器分开。

## 网盘的只读检查

在保存着原始加密网盘凭据的 Windows 主机，用仓库根目录作工作目录。以下 PowerShell 命令读取原配置，对共享及目标目录请求既有目录句柄，用权限位检查能否新增文件和子目录。它不会创建目录、写探针或传送附件。如果目标尚未建立，诊断会分别给出该事实和最近现存父目录的权限。

```powershell
py -3.13 -m scripts.check_netdisk --legacy-root D:/ds --output D:/ds/my-wecom-chat-agent-local/config/netdisk-check.json
```

结果仅含核验时间、是否可连接、授权范围与错误代码。各批次的上传预览显示这份本机检查结果。容器默认不挂载网盘，`NETDISK_WRITE_ENABLED=0`，确认接口将拒绝任何上传。持有父目录的新增权限并不验证剩余空间、目标文件兼容性或端到端传输。

将来若另行授权在指定目录真实写入，先在宿主机挂好目录并确认 Docker 可以访问，再按单独的 `compose.netdisk.yaml` 配置目的地标识和挂载路径；只有显式启用其写开关才可在页面逐批确认。服务使用预览清单生成回执，遇到内容不同的同名文件保留原件，逐文件读回 SHA-256 后才把批次标为已上传。

## 在本机持续接收企业微信存档

先按上面的步骤启动工作台，再运行以下 PowerShell 命令。`-StateDirectory` 必须与启动工作台时使用的目录一致；以下示例采用个人电脑恢复指南中的目录。将凭据路径替换为已授权的会话内容存档配置。脚本读取其中的 `wecom_archive` 和对应 RSA 私钥，把接收专用配置放在仓库外的数据目录。原文件保持原位。

```powershell
.\scripts\start-collector.ps1 -StateDirectory "$HOME\wecom-local-state" -CredentialFile "D:\private\config\credentials.local.json"
```

采集器沿用本机存档的 `last_seq` 断点。成功后每分钟再拉一次，拉取失败后每三分钟重试。企微会话存档需要允许实际的出口 IP，接收容器只调用会话读取、解密和附件下载接口。工作台与采集器通过本机存档交接，已读群消息和文件按可确认的批次归属参与追问、开发模板和汇报。

在工作台查看接收状态，或打开私有目录的 `reports/collector-status.json` 查看上次结果。状态为 `connected` 且 `fetched=0` 表示上次请求成功且没有新消息。状态为 `error` 或回执超时时，追问和汇报使用本机已归档的资料。需要停止接收时，从仓库目录运行 `docker compose -f compose.yaml -f compose.collector.yaml stop collector`，并先把 `DS_LOCAL_STATE` 设置为该私有目录。

### 仅让采集器使用指定的 Windows 物理出口

如果本机常用网络拦截企微 HTTPS，且管理员已允许这台机器使用另一块物理网卡访问企微，可单独配置接收器。在 PowerShell 运行 `Get-NetAdapter -Physical` 查看网卡名称，然后在仓库目录执行（替换下方示例路径和网卡名称）。

```powershell
.\scripts\start-collector.ps1 -StateDirectory "$HOME\wecom-local-state" -CredentialFile "D:\private\config\credentials.local.json" -WindowsEgressInterface "Ethernet"
```

Windows 上需要可运行 Python 3.10 或更高版本的 `pythonw.exe`；可用 `-WindowsEgressPython` 指定完整路径。中转只监听本机回环地址，只接收通过独立随机凭据认证的企微官方 `qyapi.weixin.qq.com:443` 隧道。宿主机上的中转使用配置网卡的标识选定实际 IPv4 出口，Docker 通过 `host.docker.internal` 访问它。默认端口 18791，可在启用时通过 `-WindowsEgressPort` 修改。工作台和其他容器继续使用各自现有的网络。

脚本会在当前用户的 Windows 启动文件夹中创建 `WeComArchive-Egress-…` 快捷方式，用户登录时会在后台启动中转。启动参数只包含程序和配置路径，随机凭据保存在仓库外的私有 `collector` 目录。工作台显示企微返回的采集状态。如果企微提示出口 IP 未获准，请企业管理员在会话内容存档的可信 IP 设置中追加该出口。
要停止中转、移除这个启动快捷方式并恢复 SDK 默认出口，可执行以下命令。

```powershell
.\scripts\start-collector.ps1 -StateDirectory "$HOME\wecom-local-state" -CredentialFile "D:\private\config\credentials.local.json" -DisableWindowsEgress
```
