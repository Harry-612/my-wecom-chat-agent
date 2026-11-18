# 新电脑部署与维护

本项目是企业微信会话资料工作台。当前交付目标是从本私有 GitHub 仓库恢复到个人电脑，通过 Docker 运行已有功能和经授权迁移的历史。

## 先读

- `README.md` 给出 Windows 启动入口。
- `docs/personal-computer.md` 给出数据包下载、校验、恢复、登录及 Linux 命令。
- `migration/latest.json` 标明对应 Release、分片清单资产的文件名、SHA-256、文件大小、`assembled_archive` 完整 ZIP 元数据和历史缺口。
- `docs/local-run.md` 说明实时企微采集、网盘和各容器的运行方式。

## 操作顺序

1. 检查 Docker Linux 引擎、磁盘空间及端口。恢复时需要同时容纳已下载分片、setup 容器 `/tmp` 中合并的完整 ZIP 和解压状态数据，另留镜像构建空间。Windows 还需检查 Docker Desktop 虚拟磁盘可用空间。
2. 使用用户已授权的 GitHub 登录读取本私有仓库 Release。推荐 `gh release download portable-20261118 --repo Harry-612/my-wecom-chat-agent --pattern 'history-20261118.*' --dir <下载目录>`。将 `history-20261118.manifest.json` 和全部 `history-20261118.zip.partNNN` 保持原名放在同一目录，先按 `migration/latest.json` 校验清单文件哈希。仓库代码的 Download ZIP 与历史数据资产分别下载。
3. 确定个人电脑的新状态目录。Windows 首次恢复使用 `scripts/start-local.ps1 -StateDirectory <目录> -BackupArchive <下载目录>/history-20261118.manifest.json`。工具按清单顺序校验全部分片、合并 ZIP、核验完整 ZIP 和包内文件。Linux 把下载目录只读挂载到 `/backup`，传入 `--archive /backup/history-20261118.manifest.json`。旧版单个 ZIP 仍可恢复。已有非空状态目录应继续使用或换一个新目录进行恢复，脚本不会覆盖它。
4. 从状态目录的 `local-login.json`、`role-logins.json` 读取新账号供本机登录，核验管理员及数据、运营、开发岗位。
5. 核验 `/api/client_version`、工作流批次、供应商缩写名单、历史消息和可用附件。迁移清单中的旧附件缺口和损坏状态需要在交付时说明。
6. 用户要接入实时企微时，再使用其新电脑的授权配置运行 `scripts/start-collector.ps1`。核验实际采集回执并处理可信 IP。原电脑的出口地址或代理不能当作新机器的默认值。

## 文件和数据

- Git 保存源码、Dockerfile、Compose、依赖清单、初始化与恢复脚本。
- Release 保存获准迁移的历史快照。`scripts/portable_state.py` 导出时清理登录会话和旧密码哈希，初始化及恢复时生成新密码。
- 企微 Secret、RSA 私钥、网盘密码、代理口令及个人 GitHub 凭据在运行机器上另行设置。空白凭据配置可以浏览历史。
- `scripts/start-local.ps1` 默认保留旧电脑的镜像启动兼容路径。新电脑从 Dockerfile 构建；`-Rebuild` 可强制使用当前 Dockerfile。
- 本地数据服务使用专用内部网络，通过 gateway 绑定本机回环端口。现有业务规则包括零库存暂停整批、运营确认补货计划、外发关闭、网盘写入关闭。

## 修改验证

按修改范围运行相关测试。迁移模块的回归入口为 `python -m unittest discover -s tests -p test_portable_state.py`。全量标准库测试入口为 `python -m unittest discover -s tests`。新的启动流程应使用空目录和独立 Compose 项目验收，并确认恢复后的登录和附件访问。
