# 贡献指南

欢迎为 Persisting 贡献文档、测试、示例和代码。当前默认贡献范围是 pChronicle 及其轨迹导入、存储、转换、查询、CLI 和 Web UI。

## 开始前

1. 阅读仓库根目录的 `AGENTS.md`，特别是默认范围和测试命令。
2. 按[安装文档](docs/src/zh/installation.md)准备 Python 3.10+；源码构建需要 Rust 1.95 或更新版本。
3. 从[工程说明](docs/src/zh/project/engineering.md)了解构建、测试、示例和发布工具。
4. 对涉及多个子系统、公开数据格式或 API 的改动，先通过 Issue 讨论范围和兼容性。

## 开发流程

- 从最新 `main` 创建聚焦分支，每个 PR 只处理一个主要问题。
- 修复行为问题时先添加能复现问题的测试，再做最小修改。
- 新增或改变用户可见行为时，同步更新对应文档和示例。
- 不修改与任务无关的模块，不通过删除测试或降低断言强度消除失败。
- 对数据集、日志和文档中的敏感信息进行脱敏。

## 验证

从仓库根目录运行与修改范围匹配的命令：

```bash
# 仅修改 Python 打包或发布脚本时
python -m pytest tests/test_release_packaging.py -q

# pChronicle CLI 的 Rust 修改
just test pchronicle-cli

# 文档或用户可见流程修改
just docs-build
just examples

# 提交前按改动范围执行
just fmt-check
just lint
```

在 PR 中说明修改原因、实际运行的命令、结果、平台限制和尚未覆盖的场景。CI 通过是合并条件之一，不能用本地描述替代实际 CI 结果。

## 安全与行为

安全问题请按照 [Security Policy](SECURITY.md) 私密报告，不要在公开 Issue 中披露可利用细节。参与社区时遵守[行为准则](CODE_OF_CONDUCT.md)。
