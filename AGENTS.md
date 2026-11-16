# 在本项目中使用 Agent 调度中心

当用户要求使用调度中心或把任务分给其外部 Agent 时，可在当前 Codex 对话中完成拆分、执行和汇总。

本工作区默认由 Codex 分析需求、拆分和派发子任务、收集结果并汇总。提交前检查本机应用的连接状态与额度，逐项显式指定 `agent_id`。常规和中等难度任务优先交给已验证的 Kimi 本机连接器，复杂推理和多约束复核优先交给已验证的 DeepSeek 本机连接器。Kimi 可用且暂时忙碌时，常规任务优先排队。本机连接器不可用时，报告具体阻塞，或按用户指定的备选方式派发。Codex 账户仅承担协调。

1. 用 `quota_status` 查看 Agent、任务类型和额度。也可运行 `python agent_hub.py status`。后台执行由 `python agent_hub.py serve` 提供。
2. 为每个子任务提供独立可理解的目标、输入和交付要求。选择任务类型 `code`、`review`、`research`、`writing`、`data`、`design`、`general`，或使用 `auto`。用 `submit_tasks` 提交，或运行 `python agent_hub.py submit --file <JSON文件>`。只把用户任务所需的内容发送给所配置的 Agent。
3. 用 `group_status` 或 `python agent_hub.py group <任务组ID>` 读取状态、尝试记录和完整结果。提交后继续跟进，直到结果可用于汇总，或者出现需要用户处理的实际阻塞。待确认表示厂商可能已经收到任务，检查已有结果再决定如何处理。
4. 需要第二轮时，在新任务组上填写 `parent_group_id`，并把必要的上游结果写进子任务正文。最终答复由当前 Codex 对话汇总。
