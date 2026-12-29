# 科学接口 v1 实施记录

日期：2026-09-15。协议：[一页内部协议](../EXPERIMENT_PROTOCOL.md)，[完整细则](../EVALUATION_PROTOCOL_DETAILS.md)。本轮完成协议与接口修正，不包括主实验运行或训练效果结论。

## 实现

- `core/evidence.py`：基线/fresh verifier 共用判定；保留 FAIL_TO_PASS、PASS_TO_PASS、tests_status、failure_summary、pytest_returncode、timed_out、patch_applied、修改文件；缺失字段为 null。异常退出/超时/不完整测试不再传播成有效失败。保留原始 reported_is_correct 供诊断。
- `core/report.py`：统一 `audit-report/v2` 的全部字段；责任步、onset、manifestation 分开；验证步骤 ID、时间顺序及有限 confidence。控制/处理结果、fidelity、verifier evidence 由持久化记录编译；只允许六种 causal_status。运行状态 not_failed/budget_exhausted 独立保留。最后可恢复位置只表示已观察到的最晚有效恢复边界。
- `core/service.py`、Pi prompt/extension：Agent 获取详细 verifier 和干预证据；matched 双臂预算必须相同；报告必须引用支持结论的配对；不能通过省略实验把删失/双方成功升级成因果证据。boundary view 暴露 phase/环境锚点。
- Mini-SWE adapter：接收回执的数量/hash 与应用证据分开；传输失败仍保留已获得的 fidelity/verifier 诊断。`intervention_effective=null` 表示尚未独立测量行为遵循，不从成功 outcome 猜测。
- 本地 AgentCompass 的 `sandbox/SandboxReplay/.../mini_swe_agent.py`：从 continued transcript 的插入位置验证消息应用；`src/agentcompass/benchmarks/swebench_verified.py`：记录 patch apply 结果、实际 tracked/untracked 修改文件；缺失测试从失败名单分离并令 evaluation incomplete。
- normalizer v3 保留 ACTF 原始 step ID（含 0）及 agent 身份，报告输出 source refs；这里提供 Who&When 对齐所需字段，不宣称已实现其原始 history 格式的专用 importer 或官方评分器。
- usage：auditor_turns、replay_jobs、verifier_calls、environment_seconds/sandbox_seconds、wall_seconds；0/missing token 标为 partial_or_unreported、auditor_tokens_total=null，auditor_tokens 是已上报下界。支持 totalTokens/cache usage。
- exporter：monitor 主门控只接纳严格配对、有效失败基线且责任步明确的标签；policy/refined/preference 还要求真实回放轨迹、neutral control、已应用干预。monitor 输入移除最终 outcome。全轨迹 monitor 文件仍是标签中间产物，部署前缀窗口编译和实际训练属于后续研究。

## 验证

[机器可读测试记录](scientific_interface_v1_tests.json)：11/11 组通过，含新增 6 个科学契约测试与 Mini-SWE 传输失败/无效基线回归。覆盖 config、SDK、normalizer、store/service、exporter、RPC、supervisor、Mini-SWE、OpenHands、安装后的 CLI。

额外通过：SandboxReplay 的两个 mini_runner 消息注入测试；在自带 AgentCompass Python 环境验证 SWE fallback 的 missing/failed/passed 三种结果；Pi 原生 extension loader 加载并注册六个工具；Python compileall 与 git diff --check。

默认 Python 没有安装 trajectory-audit 控制台入口；CLI 检查使用 `/tmp/trajectory-audit-science-venv`，通过本地 editable 安装（no-deps/no-build-isolation），未修改系统 Python。SWE evaluator 检查使用项目自带 `.venv/bin/python`；普通 m3-agent 环境缺少 tabulate，未将其导入失败视为测试通过。

## 后续运行与兼容性

1. 重新从原始 JSONL ingest 到**新输出目录/SQLite**。旧案例同 ID 会被 INSERT OR IGNORE，resume 不会重算旧 normalizer/标签；本轮没有迁移或覆盖历史库。旧 final 的 v1 schema 继续保留来源版本，不能混入 v2 主实验。
2. 若 replay config 指向外部 AgentCompass checkout 或已有打包 runtime，必须同步这两处上游源码并重建相应 runtime，才能获得新的 applied/modified_files/patch_apply 回执。缺少新证据时保持 null，不能强制设置 true；因此历史恢复样本可能不再满足严格训练门控。
3. 当前 Mini-SWE launcher 没有模型 RNG seed 应用回执。matching.seed_applied=null，seed 是配对标识；strict_fidelity 仅证明记录的前缀观察一致，不证明隐藏环境状态/模型随机性一致。
4. sandbox_seconds 是 adapter 执行墙钟上界（含启动/排队）；不能当精确容器计费时间。verifier_calls 是返回产物中可观察到的调用数，进程崩溃且无产物时可能少计；未来正式成本实验需后端生命周期/计费日志补齐。
5. 本轮没有提交真实 RJob/远程 sandbox 实验，没有验证新打包 runtime 的线上端到端结果。主实验前先做小规模 fresh control/treatment smoke，再冻结任务样本量、重复数、模型/提示/预算与 seeds。
