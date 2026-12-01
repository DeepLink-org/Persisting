# Changelog

## [0.3.2] - 2026-12-01

### Changed

- 统一 Alpha 里程碑 `v1.0alpha`：Python 包与 Rust workspace 版本同步提升至 0.3.2。
- 发布校验器新增显式里程碑标签映射（`MILESTONE_TAGS`）。`v1.0alpha` 只有在三个版本文件均为 0.3.2 时才通过校验；未登记的预发布标签仍被拒绝，普通稳定标签 `vX.Y.Z` 的校验规则保持不变。

### Documentation and notices

- 变更记录标明 `v1.0alpha` 与包版本 0.3.2 的对应关系，便于从该标签构建的 wheel 回溯源码提交。

## [0.3.1] - 2026-11-30

### Changed

- 将源码构建的最低 Rust 版本明确为 1.95，并在 Cargo 元数据和中英文安装文档中保持一致。
- 在 manylinux wheel 构建中显式选择稳定 Rust toolchain，避免仓库组件自动安装与容器既有 `cargo-fmt`/`cargo-clippy` 二进制冲突。

### Documentation and notices

- 补充贡献、安全、行为准则和变更记录入口。
- 为 dldb、jieba-rs 和 Python jieba 词典数据保存可直接审查的 MIT 许可文本与归属，并更新根目录 NOTICE。

## [0.3.0] - 2026-09-11

### Added

- 发布包含 `pchronicle` 命令的 Python 平台 wheel。
- 提供 Agent 轨迹 Dataset 的导入、浏览、查询、交换和只读 Web/API 服务入口。
- 提供本地/S3 catalog、严格格式导出、确定性示例和发布物验证流程。
