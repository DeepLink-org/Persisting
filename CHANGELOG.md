# Changelog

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
