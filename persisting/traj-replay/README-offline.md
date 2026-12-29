# Worker 上的单条轨迹离线流程

工作目录：`/mnt/shared-storage-gpfs2/persisting/zsq/traj-replay`。

使用 Python 3.10+，在工作目录执行：

```bash
python3 -B scripts/run_session_offline.py \
  attachments/claude-code-2610180120-liudongrui-0914/incomplete__3ebb4737-d0be-474d-85fd-93da8264761f.json \
  --output-dir runs/incomplete-3ebb4737-offline
```

脚本复用 `convert_safactory.py`，转换为单条 ACTF JSONL，通过
`python -m trajectory_audit ingest` 入库，检查工具调用和观察结果保留情况，
再通过 `export` 导出。不执行轨迹中的工具命令、不调用模型、不启动任务环境。
重复执行会复用相同 case，重新生成转换和导出文件。

主要产物：

- `summary.json`：来源哈希、覆盖率、缺失结果、回放限制与导出统计。
- `conversion.json`：私有转换记录、源步骤到工具调用的映射。
- `audit-input.jsonl`：ACTF 输入。
- `normalized.json`：入库后的规范化轨迹。
- `audit/audit_state.sqlite`：由 audit CLI 管理的状态库。
- `audit/exports/normalized_trajectories.jsonl`：规范化导出。
- `ingest.*`、`export.*`：CLI 输出与进度记录。

目标样本对应 `arvo_62175`。预期 80 个步骤、99 个工具调用、98 个匹配结果，
最后一步 `call_b499517789c14e2e9148306b` 没有观察结果，不能补造。
应得到 `R4_offline_only`、178 个可定位但不可重放的边界，case 保持 `ready`。
`audit_reports.jsonl`、`refined_trajectories.jsonl` 等没有条目是正常的：
这一步只验证数据接入，没有完成模型审计或验证恢复。

原始 JSON 不能直接交给 ingest：当前格式识别会因 `steps[].step_id` 将其
误识别为 ACTF，但不会读取 `response.content` 中的工具调用。
现有转换器仍是原型；任务 ID 和原始 outcome 记录在 summary/conversion 中，
没有完整映射进 audit 的任务和验证证据契约。

后续完整审计需补 Claude Code/Harbor 适配、模型配置；真实重放还需要
原生会话、执行状态、audit 边界与重放批次映射及新执行的 benchmark verifier。
不要用 SWE、Science 或 OpenHands 的 profile 冒充本样本的运行环境。
