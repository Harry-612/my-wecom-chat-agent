# 企业微信会话资料工作台

本项目整理企业微信存档中的供应商资料，提供历史查询、附件查看、SOP 审核和团队工作台。此版本面向 **Windows 上的本地 Docker Desktop**。工作台只在本机回环地址提供服务，直接读取本机存档。使用获授权的会话存档凭据可单独启动接收容器，持续接收消息和附件。工作台默认关闭企微外发和网盘写入。

## 在新电脑上恢复完整工作台

1. 安装 Git 和 Docker Desktop，启动 Docker Desktop 的 Linux 引擎。
2. 登录有权访问本私有仓库的 GitHub 账号，下载源码，以及 [Releases](https://github.com/Harry-612/my-wecom-chat-agent/releases) 中的历史迁移清单和全部分片。最新资产的文件名、SHA-256 和已知历史缺口见 [迁移清单](migration/latest.json)。已登录 GitHub CLI 时可一次下载：

   ```powershell
   gh release download portable-20261118 --repo Harry-612/my-wecom-chat-agent --pattern 'history-20261118.*' --dir "$HOME\Downloads"
   ```

3. 将 `history-20261118.manifest.json` 与全部 `history-20261118.zip.partNNN` 文件放在同一目录。在项目根目录打开 PowerShell，运行以下命令，将清单路径替换为实际下载位置。

   ```powershell
   .\scripts\start-local.ps1 -StateDirectory "$HOME\wecom-local-state" -BackupArchive "$HOME\Downloads\history-20261118.manifest.json"
   ```

4. 打开 <http://127.0.0.1:18790/app>。新生成的管理员账号保存在状态目录的 `local-login.json`，数据、运营、开发账号保存在 `role-logins.json`。

以后启动时使用相同的 `-StateDirectory`，省略 `-BackupArchive`。首次恢复会检查分片与完整 ZIP 的哈希、整理附件路径并生成新的本地密码。setup 容器在 `/tmp` 临时合并 ZIP，需要为下载分片、临时 ZIP 和解压数据预留空间。程序会拒绝覆盖已有数据目录；旧版单个 ZIP 仍可直接传给 `-BackupArchive`。只需要空白开发环境时，对新的状态目录执行启动脚本即可自动初始化。

让新电脑上的 AI 帮忙时，可以直接发送：

> 请先阅读仓库根目录 AGENTS.md 和 docs/personal-computer.md，按 migration/latest.json 下载并校验历史迁移包，将工作台恢复到我的个人电脑，启动 Docker 并验证登录、批次和附件。企微及网盘密钥在本机另行配置。

完整步骤和 Linux 命令见 [个人电脑恢复指南](docs/personal-computer.md)。首次构建需要联网下载基础镜像和依赖，之后可以使用本机已构建的镜像。

## 在已整理的电脑上打开

1. 启动 Docker Desktop，等 Linux 引擎就绪。
2. 在仓库根目录打开 PowerShell，运行以下命令。

   ```powershell
   .\scripts\start-local.ps1
   ```

3. 打开 <http://127.0.0.1:18790/app>。本机副本的独立管理员登录信息保存在仓库旁的私有目录 `my-wecom-chat-agent-local/local-login.json`。

脚本默认使用仓库旁的私有数据目录，可以通过 `-StateDirectory` 指定其他快照。源码位于 Git 提交中，经授权迁移的历史库和附件位于私有 Release 的数据包中。只查看合成样例时可启动 preview 服务。

## 目录

| 位置 | 内容 |
| --- | --- |
| `agent/` | 会话处理、SOP、报表、团队服务及集成模块 |
| `frontend_team/`、`frontend/` | 团队界面、原报表工作台界面 |
| `sop/`、`config/examples/` | 脱敏后的流程示例、空配置样例 |
| `scripts/`、`Dockerfile`、`compose.yaml` | 本地启动入口和镜像定义 |
| `tests/` | 随源码整理的回归用例 |
| 仓库根部 Python 工具 | 历史采集、成员映射、归档等维护程序；独立于本地服务启动 |

## 运营确认补货

在团队工作台打开 **补货确认**。运营账号可以在有零库存证据的记录上确认是否有补货计划；数据岗可以查询状态。同一批中只要有一个 SKU 库存为 0，整批暂停。运营确认所列零库存 SKU 均有补货计划后，整批放行；若无补货计划，则跳过整批，并保留确认人、时间和说明。首次使用独立副本时，可以在登录页注册运营账号，再由管理员审批。

## 历史与上线边界

本地副本可以在其私有 `config/sop_steps.yaml` 中保存原有流程；团队服务启动时优先使用该文件，显式指定的 `SOP_PATH` 仍然优先。历史迁移包包括经授权的成员映射、业务规则、数据库和附件。恢复后从独立状态目录读取。源码中的 SOP 和配置用于空白开发环境及独立演示。

本地状态使用数据库备份和独立媒体目录。工作台对数据库的修改只写入快照。原工程里的云隧道、定时采集、对客外发和网盘写任务不会随本地服务启动。原始定制 SOP、成员配置、账户和内部运维资料由其持有人在私有环境管理。启用接收时，按[本地运行指南](docs/local-run.md)启动独立采集器。工作台显示其最近一次拉取结果。

后续源码修改提交本仓库目录。历史更新通过 `scripts.portable_state export` 制作新的迁移包并上传到私有 Release，生成的账号文件和外部服务密钥保存在运行电脑上。检查 `git status --short` 后再提交源码。测试中的域名、标识和参与者使用示例数据。
