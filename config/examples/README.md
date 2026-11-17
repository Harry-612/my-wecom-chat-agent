# 配置字段示例

`credentials.example.json` 展示会话存档采集器所识别的字段，所有凭据均留空。本机离线历史查阅使用数据库和媒体，不需要填写此文件，也不需要企业微信私钥。

本地预览应保留 `wecom_outbound.enabled` 和 `allow_send` 为 `false`，外发 Secret 和应用 ID 留空；不向容器注入外发 Secret。原配置可能含线上访问权限，仅提取本地查阅需要的项。

`participants.example.json` 使用虚构身份。需要成员映射的功能，可在私有配置目录准备 `participants.json`。保存真实名单、群关联、业务表 ID 与业务版 SOP 的位置也应在版本库之外。

本地数据的备份和挂载准备参见 [本地历史恢复说明](../../docs/migration.md)。
