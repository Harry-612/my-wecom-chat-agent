# 在本机启动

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

本地模式下 `credentials.local.json` 可用空对象 `{}`；请使用旧系统的参与人员配置副本，或同结构的空白模板。SQLite 快照应通过一致性备份或在原数据停止写入后取得，同时迁移依赖的索引。现存用户通过原账号密码登录。只有在需要新建管理员时才设置当前终端的 `TEAM_ADMIN_USER`、`TEAM_ADMIN_PASS`，该配置不会重置已有用户。健康检查接口为 `/api/client_version`。

团队后端只接入 Docker 内部网络。单独的转发容器将宿主机回环端口转发到固定的团队服务地址，不挂载业务数据。配置、附件以只读方式挂载，数据、报告与日志的副本可以写入。团队服务未启动旧 supervisor 的隧道、采集、姓名同步或定时重算任务。外发、金山实际写入和网盘执行器接口在此入口返回 403，Python 主动对外建立连接也会被拒绝。历史消息和报表能展示多少取决于副本已有的数据及附件。

### 仅限已有旧镜像的电脑

如果这台电脑已经缓存了 `wecom-agent:local-20261116`，可在同一终端使用以下命令免下载启动：

```powershell
docker compose -f compose.yaml -f compose.cached-local.yaml up -d --no-build --pull never team gateway
docker compose -f compose.yaml -f compose.cached-local.yaml ps
```

这条路径利用本机现有镜像里的 Python 和依赖，仓库覆盖容器的 `/app`，并强制使用本地模式入口。旧镜像仅供本机使用。要在其他机器分发镜像，请从仓库的 Dockerfile 正常构建。停止本机服务可运行 `docker compose down`。默认的项目名为 `my-wecom-chat-agent-local`，与旧容器分开。

## 将来恢复新服务器采集

恢复前需要确定固定公网出口及企微可信 IP、会话存档的密钥与权限、SQLite 及附件备份、团队访问方式。再单独部署采集服务，核对断点与重复拉取，并保留外发关闭。本地快照服务与线上迁移是两个独立环境。凭据、真实消息和附件通过独立的备份或密钥管理渠道传递。
