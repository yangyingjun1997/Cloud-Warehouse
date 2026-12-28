# 变更记录

## 2026-12-28

- 建立独立公开版初始目录；不继承内部仓库的 Git 历史、内部评审文档和历史数据库。
- 将资产永久编号、二维码格式、编码前缀和 SN 占位词抽取为 `apps.inventory.code_rules`，支持环境变量配置，默认值兼容既有格式。
- 组织自编号前缀改为由基础资料维护，不再在代码中写死具体业务前缀；导入、表单、API、后台和标签共用同一套规则。
- 将迁移中的真实厂家/型号种子替换为通用示例；移除绑定内部台账的导入命令和转换脚本。
- 品牌、通知和页面文案改为通用默认值；部署脚本与系统服务前缀改为 `asset-warehouse`。
- PWA 图标和标签 Logo 替换为通用图形素材；打印客户端文档和打包配置移除内网地址与绝对路径。
- 新增公开 README、贡献指南、安全策略、第三方组件说明和 CI（SQLite + PostgreSQL）。
- 在 NUC 的隔离目录 `/home/robot/asset-warehouse-public-test` 用独立 SQLite 和 `127.0.0.1:18000` 完成部署验证：NUC 全量测试 1291 项通过（skipped=41），`smoke_business_flows --rollback` 通过，健康检查正常；生产实例未改动。
- 保留 `WarehouseLabelClient.spec` 可移植打包配置，`.gitignore` 不再忽略该文件。
- 初始化为独立 Git 仓库的 `main` 分支并建立本地初始提交；不继承内部仓库的 205 条历史提交。

## 验证记录

- SQLite：1291 项测试，OK（skipped=41）。
- PostgreSQL 14：1291 项测试，OK（skipped=15）。
- `manage.py check` 与 `manage.py makemigrations --check --dry-run` 通过。
