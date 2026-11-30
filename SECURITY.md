# Security Policy

## 支持范围

安全修复以当前维护的 `0.3.x` 系列和最新源码为主。报告时应提供实际使用的发布版本、提交 SHA、操作系统、Python/Rust 版本及部署方式。

## 私密报告

请勿在公开 Issue、Discussion 或 PR 中发布尚未修复漏洞的可利用细节。

优先使用 [GitHub Private Vulnerability Reporting](https://github.com/DeepLink-org/Persisting/security/advisories)。无法使用该入口时，可发送邮件至 reiase@gmail.com，标题包含 `[SECURITY]`。

报告请包含受影响组件、复现步骤、概念验证、潜在影响、相关日志和可行的缓解措施。维护者会根据证据评估影响并协调修复与披露。

## 部署安全边界

- `pchronicle serve` 的默认目标是 loopback-only、read-only Dataset UI/API；如需暴露到其他主机，应另行配置认证、TLS、访问控制和网络策略。
- 导入不可信轨迹、JSON、ATIF、ACTF 或 OpenAI Messages 时，应使用资源限制并控制输入来源，避免把服务侧解析结果直接当作可信指令。
- 使用 S3 或其他对象存储时，遵循最小权限原则，不在命令行、日志、文档或公开 Dataset 中泄露凭证。
- 示例数据和临时 Dataset 仅用于演示，不应直接作为生产访问控制或持久化安全边界。
- Agent 轨迹可能包含提示词、工具参数、文件内容和令牌。分享 Dataset、截图或日志前必须审查并脱敏。

感谢以负责任的方式报告安全问题。
