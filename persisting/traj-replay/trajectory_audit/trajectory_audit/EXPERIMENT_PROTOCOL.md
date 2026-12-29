# 内部实验协议 v1（2026-09-15 冻结）

目的：检验“主动选择证据 + 执行验证 + 监督数据编译”能否改善失败定位、因果证据与下游训练，不预设正结论。协议标识 `trajectory-audit-protocol/v1`；输出 `audit-report/v2`。标签与分析口径变更必须另起版本，禁止覆盖旧结果。[评测与接口细则](EVALUATION_PROTOCOL_DETAILS.md) 是本协议的组成部分。

**输入：** 一条自然失败 trajectory、任务描述、原始 outcome/verifier 证据、可选 replay 环境和 boundary 清单。保留清单，注明原始步骤、执行前/后位置、可回放性与环境锚点；不可回放时为空。boundary 只限定干预位置，不能代替责任步骤。恢复主实验要求原始 verifier 有效且失败；无效基线单列删失，成功源轨迹仅作额外负对照。

**每条输出：** `failure_type, responsible_step_id, onset_step_id, manifestation_step_id, last_recoverable_boundary_id, causal_status, confidence, supporting_step_ids, supporting_experiment_ids, control_result, treatment_result, prefix_fidelity, verifier_evidence, uncertainty`。未知步骤为 null；两臂结果与 fidelity 用 experiment ID 索引，主机从持久化记录编译。

**定位定义：** responsible=被判断有错的决策/行动；onset=错误开始影响状态的最早步骤；manifestation=失败表现；last_recoverable=已测试边界中最晚有有效 treatment 成功的位置，不是全局极限。confidence 是定位自报置信度。保留原始 step/agent 映射，Who&When 比较使用 responsible，不用 onset 或 boundary 替代。失败类型暂为开放分类，不作 v1 主指标。

| causal_status（仅六种） | 固定证据规则 |
|---|---|
| confirmed_causal | 有效失败基线；同 boundary、seed/trial 标识、预算与运行/verifier 配置；neutral control 失败、active treatment 成功；双臂严格前缀复现；干预已传输且应用。 |
| supported_causal | 相同有效配对及应用证据，但前缀不严格；保留混杂风险。 |
| recoverable_not_causal | 有效 treatment 成功但没有匹配失败 control，或应用证据不足；双方成功也属此类。 |
| inconclusive | 双臂有效但均失败，或预算内证据不足。 |
| infra_censored | 原始 verifier 无效，或关键实验因超时、环境/传输/执行错误、无效 verifier 缺失。 |
| not_testable | 无执行条件且无执行证据；成功源轨迹另记 operational status=not_failed。 |

无效基线优先；否则完整严格配对 > 完整非严格配对 > 关键删失 > 无配对恢复 > inconclusive/not_testable。保留全部尝试与不确定性。预算耗尽不是第七种因果标签；单次 confirmed 只表示该边界/干预的操作性证据，不证明文字根因或总体效应。

**三个实验：** ① 同模型、同任务/原始 verifier 信息比较静态 judge、主动读取无 replay、固定边界 matched replay、主动 matched replay；主指标责任 agent/step/joint accuracy，辅以 ±1 步、coverage、校准。null 在全量 accuracy 计错。② 对相同 treatment 比较单臂与 matched control，再消融 strict fidelity；报告 recovery、confirmed/supported、双方成功/失败、有效配对覆盖率和删失率，分别给全体/有效配对分母。③ 同下游模型、训练配置和 task split 比较普通 LLM 标签、审计未门控、审计+verifier 门控；等样本量与全产量均报告。因果主训练集只取严格配对和有效失败基线；monitor 需责任步，policy 需真实 continuation；monitor 特征只能含部署时可见前缀。

**冻结与报告：** 按 task/repository 隔离 train/dev/test；所有派生尝试同 split；gold blame/参考解仅评分端可见。开发集冻结提示、预算、seed、版本、来源 SHA 与步骤映射；主实验前另行固定样本量/功效与重复数。报告 task 级配对差值及聚类 bootstrap 95% CI（10,000 次，seed=0）。记录 auditor turns、replay jobs、verifier calls、sandbox 秒与 wall 秒；0/missing token 为未知，总量 null。sandbox 秒当前是 adapter 执行时长上界；Mini-SWE RNG seed 未回执，只能称配对标识。
