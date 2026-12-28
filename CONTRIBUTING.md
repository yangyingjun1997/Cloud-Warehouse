# 贡献指南

欢迎提交问题、改进和文档。

## 开发流程

1. 从 `main` 创建分支。
2. 保持改动聚焦，不在同一提交中混入无关重构。
3. 风险变更请补充测试和迁移说明。
4. 创建 Pull Request，说明行为变化、测试方式和未验证项。

## 本地检查

```bash
cd backend
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test --noinput
```

如果改动涉及锁、并发或审计触发器，请同时使用 PostgreSQL 运行相关专项测试。

## 测试与数据

- 测试优先使用 `apps.common.testing.fixtures.WarehouseTestFixture` 或手工创建的最小对象。
- 不要提交真实库存、供应商、客户、员工资料、密钥、`.env`、数据库快照、日志或构建产物。
- 新增编码规则时优先使用 `apps.inventory.code_rules`，不要在页面、导入、标签和 API 中重复硬编码。

## 行为准则

交流请保持专业和尊重。不要公开他人隐私、凭据或生产环境细节。

## 许可证

提交贡献即表示同意按本项目的 MIT License 发布。
