---
name: monitor-changes
description: 用本地 Python 对比已授权的文件、作业快照、派工信箱、指定回信、轮询配置和期限，在变化或异常时写入去重事件队列。用于低成本巡检、跨机回执复核和作业状态追踪。
---

# 变化监测

在技能目录使用 Python 3.11+。复制 [配置示例](example.json)，只保留获准的监测项，路径相对配置文件。每套配置使用独立的本机状态目录，避免同步 SQLite 文件。脚本一次执行一轮，使用已有调度入口即可，不调用模型、联网、执行外部命令、修改输入或唤醒其他会话。

```powershell
python -B -X utf8 scripts/monitor_changes.py --state ./local-state scan ./example.json
python -B -X utf8 scripts/monitor_changes.py --state ./local-state pending
python -B -X utf8 scripts/monitor_changes.py --state ./local-state ack 1 2
```

先看 `new` 和 `errors`，再用 `pending` 查看未处理事件，每次最多 100 条。同一状态不重复入队。只有处理并记录了事件后才按实际事件号 `ack`，它只清除本地队列对应记录。退出码 0 表示队列空，1 表示有待处理记录，2 表示输入或运行异常。输入异常时其他有效监测项仍可入队。首次正常静态检查建立基线，异常、已到期、已收到的回信、已匹配的信箱和终态作业会立即提示。

## 配置字段

每项使用固定且唯一的 `id`、`kind` 和 `path`，仅期限无需路径。配置只来自可信来源。删除监测项后别把旧 ID 用于另一项任务。所有时间用带时区的 ISO 8601。

| kind | 读取及判定方式 |
|---|---|
| file | 默认对单个文件计算 SHA-256。大文件可设 `metadata_only: true`，只比较大小和修改时间。可用 `stale_s` 指定多久未更新视为过期。 |
| job | 从本地或已同步的 JSON 快照读取 `job_id`、`status` 和可选的 `updated_at`。支持 running、pending、queued、completed、failed、timeout、cancelled 等，大小写不限。用配置中的字符串 `job_id` 防止串单。可设 `stale_s`，无时间字段时用文件修改时间。运行中仅心跳刷新不提醒。过期需要核实连接和作业，不能据此重投。 |
| deadline | 用 `at` 标记截点。到期后的首次扫描入队一次。精确时点保留专门计时器，低频扫描可能迟报。 |
| mailbox | 路径指向信箱目录，指定 `project`、`sender`、`recipient`。依赖同级 inspect-mailbox 和 PyYAML 6，按 mailbox-v1 检查版本。多条直接回执可改用 file 分别监测上下行文件，再人工复核。 |
| reply | 依赖 PyYAML 6，查目录内文件名含 `-发件人-` 的 Markdown，用 YAML 头核对 `agent`、`session_id`、`recipient`、`contact_id`、`reply_to`，按 `round_id` 去重。只统计回信类型，ack 仅代表收到，身份与结果仍需核实。 |
| schedule | 查 JSON 快照的 `agents[].name`、`effort`、`schedules[].minutes/status`。配置指定 `agent`、`effort`、`minutes`、`status`、`stale_s` 和可选的 `since`。优先使用 schedule_as_of，缺省使用 as_of。过期或早于申请的快照记为 unverified。 |

作业快照示例为 `{"job_id":"42","status":"running","updated_at":"2030-01-01T08:00:00+08:00"}`。由已有作业系统原子写入或同步，脚本不登录服务器。JSON 和单条留言限制为 4 MiB。队列只记监测项标识、状态和必要的核对字段。监测结果不授予派工、重试、暂停或验收权限。
