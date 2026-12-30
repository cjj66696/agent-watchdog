# Agent Watchdog

A local change detector for agent workflows. Scan files, job snapshots and deadlines, then review only the events that need attention. Runs without an LLM or network calls.

让 Python 做重复检查。文件变化、作业结束、到期、回信和配置漂移会进入本机队列。下次扫描跳过已经记录的相同状态。

## Try it · 两轮扫描

Python 3.11+。在仓库根目录打开终端。下面的命令只读取随附的示例配置，并在本机建立独立状态目录。

```sh
cd .agents/skills/monitor-changes
python -B -X utf8 scripts/monitor_changes.py --state local-state scan example.json
python -B -X utf8 scripts/monitor_changes.py --state local-state scan example.json
python -B -X utf8 scripts/monitor_changes.py --state local-state pending
```

第一次正常扫描建立基线。要模拟变化，可在本机给示例文件末尾添加一个空行后再次扫描。处理完事件后，用实际编号执行 `python -B -X utf8 scripts/monitor_changes.py --state local-state ack 1`。

| Exit | Meaning | 处理方式 |
| --- | --- | --- |
| 0 | Clear | 无待处理事件 |
| 1 | Events pending | 查看队列，确认处理后再签收 |
| 2 | Input or runtime error | 核对路径、配置或数据格式，同时检查其他已入队的事件 |

## Integrate · 接入

- [技能说明与六类配置](.agents/skills/monitor-changes/SKILL.md) · [示例配置](.agents/skills/monitor-changes/example.json)
- 文件、作业快照、期限只需要 Python 标准库。使用信箱和回信时安装 `PyYAML>=6,<7`，保留两个技能目录的相对位置。
- 每个配置使用单独的本机状态目录。跨设备仅传递获准的输入快照，避免同步运行中的 SQLite。
- 由现有调度器定时调用一次扫描。脚本不会登录服务器、提交作业或唤醒其他会话。

## Tests

在仓库根目录执行。

```sh
python -m pip install "PyYAML>=6,<7"
python -B -X utf8 -m unittest discover -s tests -v
```
