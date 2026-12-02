# agent-system

选择主模型拆分任务、分派给不同厂商的 Agent，再由同一个主模型汇总结果。也可以在 Codex 对话里直接调度。浏览器看板用于管理账户、额度窗口、任务类型和队列。服务在本机运行，使用 Python 3.10+ 和 SQLite。

## 安装和启动

以下步骤面向 Windows PowerShell。先安装 **Python 3.10 或更高版本** 和 **Git**，并确保终端能运行 `python --version` 和 `git --version`。调度台和演示任务使用 Python 标准库即可运行。使用 Kimi Work 时，还需安装并登录 Kimi Work，再安装下面列出的两个 Python 依赖。

```powershell
git clone https://github.com/Zhouzia/agent-system.git
Set-Location .\agent-system

# 使用 Kimi Work 本机连接时安装
python -m pip install psutil websocket-client

python .\agent_hub.py serve
```

保留服务终端，打开 [本机调度台](http://127.0.0.1:8765/)。默认数据库 `.agent-hub/state.sqlite3` 保存账户配置、额度、任务正文和结果。端口被占用时可运行 `python .\agent_hub.py serve --port 8766`，并打开 [8766 端口的调度台](http://127.0.0.1:8766/)。使用 `--db <路径>` 可指定独立数据库。

已有安装可在原项目目录完成更新。等执行中的任务结束后，在服务终端按 `Ctrl+C`，拉取新版本再启动。原目录中的 `.agent-hub` 包含现有账户和历史，更新时请保留。

```powershell
git pull --ff-only
python .\agent_hub.py serve
```

## 第一次使用

### 用演示账号验证调度

1. 打开右下角 **设置 → Agent 账户**。首次启动的空白账户页可点击 **添加演示 Agent**。
2. 打开 **设置 → 任务队列 → 新建任务**，填写一项子任务的标题和任务说明，在 **执行账户** 中选中 **演示 Agent**，点击 **提交调度**。
3. 等任务变为 **已完成**，点击任务标题查看模拟结果。此流程可验证本机派单与回收。聊天编排需要一名可自动执行的主 Agent 和至少一名独立执行 Agent。

### 配置真实账户并发起聊天

1. 打开 **设置 → Agent 账户 → 添加 Agent**，填写名称和厂商，然后选择执行接口。
   - Kimi 选 **Kimi Work 本机 JSON-RPC**。点 **添加额度窗口**，填写总额度和剩余额度。首次验证可设为 **任务次数**，总额度和剩余额度各填 3，作为本地调度预算。保存后点 **检测连接**。
   - DeepSeek 选 **DeepSeek API**，填入自己的 API Key，点 **测试连接** 后保存。
2. 点击左上角 **新对话**，通过聊天顶部的 **＋** 加入已有账户，然后拖动卡片调整顺序。第一位负责拆分和汇总，后续账户可接子任务。例如，可用 DeepSeek 作主 Agent、Kimi Work 作执行账户，确认 DeepSeek 余额和 Kimi 的连接及手动额度均可用。
3. 输入目标并点击 **发送**，例如「分别检查配置、数据库和回滚准备，汇总为简短的上线前清单」。聊天区会显示运行阶段和最终答复。通过 **查看子任务** 可看派单、执行结果与用量。上一轮完成后可以继续追问，也可从左侧历史重新打开任务。

## 账户接入

| 接入方式 | 任务执行 | 额度数据 |
| --- | --- | --- |
| Codex CLI | 使用本机 `codex` 的 ChatGPT 登录 | 官方 App Server 同步默认 Codex 账户窗口，可叠加手动窗口 |
| Claude Code CLI | 使用本机 `claude` 登录 | 手动录入，或配置自己的额度接口 |
| Antigravity CLI | 使用本机 `agy` 登录 | 手动录入，或配置自己的额度接口 |
| Kimi Work 本机 JSON-RPC | 自动启动已安装的 Kimi 原生后台运行时，通过回环 WebSocket 发送 JSON-RPC 任务并回读消息 | 回收本轮日志中的 token 用量，会员剩余额度按手动窗口管理 |
| DeepSeek API | 直接填写 DeepSeek 开放平台 API Key，可只读测试连接 | 自动查询 API 余额并显示币种，余额可用时参与派发 |
| Chat Completions API | 调用指定模型的完整 `/chat/completions` URL | 手动录入，或配置自己的额度接口 |
| Webhook | 调用可处理任务并同步返回结果的 HTTP 接口 | 手动录入，或配置自己的额度接口 |
| 人工 | 看板分派并显示任务；在其他应用执行后回填结果 | 手动录入 |
| 模拟 | 本地演示 | 可添加手动窗口测试调度 |

每种本机 CLI 使用当前登录账户，可以启用一个对应的 Agent。CLI 任务在独立临时目录运行，按纯文本任务配置，适用于审阅、生成和分析。Codex 主会话与子 Codex 使用相同登录时会共享厂商额度。通用 API 账户填写密钥所在的环境变量名，并在启动服务的终端设置该变量。该环境变量的密钥用于同一 Agent 的执行接口与额度接口。

```powershell
$env:MY_AGENT_API_KEY = '你的密钥'
python .\agent_hub.py serve
```

使用 **DeepSeek API** 时，在账户表单的密码框粘贴从开放平台生成的 API Key，然后可用 **测试连接** 检查密钥、模型和余额。测试调用官方只读接口。密钥由当前 Windows 用户的 DPAPI 加密保存在本机数据库，编辑时留空会保留已有密钥。DeepSeek 余额按币种显示，可以另外添加手动任务额度。 [DeepSeek API 快速开始](https://api-docs.deepseek.com/zh-cn/) · [余额接口](https://api-docs.deepseek.com/zh-cn/api/get-user-balance/)

## 额度与任务分配

- 同一 Agent 可配置多个窗口，例如 **5 小时** 和 **月度**。调度要求每个窗口都有剩余。厂商窗口定期同步；任务消耗额度后，在该账户下一次派发前重新同步已接入的厂商数据。过期或待同步的厂商窗口会显示为暂不可用。
- 手动次数窗口每次派发预留 1 次，手动百分比窗口每次预留 1 个百分点。百分比扣减是本地估算，可按厂商页面修正。填写固定周期可让本地窗口按该周期恢复；只填下次重置时间时，到期后需要更新余额。日历月的下次重置时间按厂商页面填写。
- Agent 可以自动建议擅长的任务类型，也可以手动设置。任务可明确指定类型或根据标题和正文归类。调度优先选择匹配类型的可执行账户，再看各窗口中最低的剩余比例；通用 Agent 可以接其他类型。明确指定 Agent 时仍检查额度。
- 厂商明确限流时，系统释放本地预留并尝试其他符合条件的账户。执行期间断线或服务退出可能留下 **待确认** 任务，可在找回结果后回填，或确认可重新执行后手动重试。

## 自选主模型和执行账户

打开调度台即进入 **聊天** 首页，直接输入消息并发送。历史任务显示在左侧菜单栏。右侧功能栏底部的 **设置** 菜单集中提供额度总览、Agent 账户、本机 AI 发现和任务队列入口。聊天区顶部固定显示 Agent 图标，拖动图标即可改变调用顺序。第一位为主 Agent，负责思考、拆分、调度和汇总，其余账户负责执行。顶部可选择按顺序消耗额度或任务适配优先，点击加号可添加已有账户。配置保存在当前浏览器，调整会用于下一条消息。当前轮次按发送时的配置执行。

也可使用左右方向键或图标上的箭头调整顺序。主 Agent 须支持自动执行。消息区自动刷新阶段和最终答复，可通过 **查看子任务** 检查阻塞与完整结果。每轮完成后可继续追问，下一轮携带上一轮目标和最终答复的摘录，并使用顶部当前的 Agent 分工。历史任务可点击打开，编排详情也可选择 **在聊天中打开**。聊天历史保存在本机数据库。

- **额度使用顺序优先** 按你配置的账户次序选择当前可用的执行账户。
- **任务适配优先** 先选声明支持该任务类型的账户，再选通用账户，最后考虑其余已选账户。同一匹配级别按配置顺序选择。

主模型先生成至多六个独立子任务，执行账户按额度和可用状态接单。执行结束后，原主模型收到结果和失败信息并给出最终答复。待确认的任务需要到任务队列核实和回填或重试。编排详情列出各阶段、执行账户和结果，也显示连接器提供的 token 用量。单项结果超过 8000 字符时，汇总输入使用前 8000 字符，全文可在任务详情查看。拆分和汇总分别使用主模型的额度。

## 在 Codex 里调度

打开这个工作区的 Codex 聊天，启动服务后可以使用下面的指令。

> 先检查已启用的 Agent 和额度，把需求拆成可以并行的子任务。用调度中心执行，收回各自的结果。遇到冲突时再发一轮复核，最后给我汇总结论。

在项目的 `.codex/config.toml` 中注册 `agent_quota_hub`，将示例路径换成本机的 Python 和项目路径。新开这个工作区的 Codex 聊天可以调用 `quota_status`、`submit_tasks`、`group_status` 和 `refresh_agent`，现有聊天也可直接调用下方的项目 CLI。新一轮用 `parent_group_id` 关联上游任务组，Codex 选择哪些结果进入复核提示。 [Codex MCP 配置](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)

```toml
[mcp_servers.agent_quota_hub]
command = 'C:\path\to\python.exe'
args = ['C:\path\to\agent-system\agent_hub.py', 'mcp']
cwd = 'C:\path\to\agent-system'
```

```powershell
python .\agent_hub.py status
python .\agent_hub.py submit --file .\tasks.json
python .\agent_hub.py group <任务组ID>
python .\agent_hub.py refresh <AgentID>
```

下面是 `tasks.json` 的示例。

```json
{
  "title": "评审缓存策略",
  "tasks": [
    {"title": "审查一致性", "type": "review", "prompt": "评估旁路缓存的一致性风险，列出三个测试用例。"},
    {"title": "写迁移说明", "type": "writing", "prompt": "为从进程内缓存迁移到 Redis 写一份简短操作说明。"}
  ]
}
```

## Webhook 与额度接口

执行接口接受 `POST` JSON，字段为 `id`、`group_id`、`title`、`prompt`、`type`，返回 `{"result":"文本结果"}`。HTTP 429 可带 `Retry-After`。额度接口接受 `GET`，返回以下格式，`reset_at` 是 Unix 秒，可为 `null`。`unit` 可用 `jobs` 或 `percent`，百分比的 `capacity` 为 `100`。

```json
{
  "windows": [
    {"id": "short", "label": "5 小时", "capacity": 100, "remaining": 63, "unit": "percent", "reset_at": null, "period_seconds": 18000}
  ]
}
```

服务仅监听本机回环地址。接入的执行接口会收到对应任务的标题和正文。 [Codex 账户额度接口](https://learn.chatgpt.com/docs/app-server#6-rate-limits-chatgpt) · [Claude Code 非交互模式](https://code.claude.com/docs/en/headless) · [Antigravity CLI 非交互模式](https://antigravity.google/docs/cli/headless/)

## Kimi Work 原生网络接入

账户的执行接口选择 **Kimi Work 本机 JSON-RPC**。调度服务自动发现原生控制端口，并在需要时使用 Kimi 安装包自带的后台运行时启动 `start --control`。任务通过 `conversations.create` 和 `conversations.send` 派发，完成状态及正文通过 `conversations.getBusy`、`conversations.getMessages` 回收。控制令牌从本机运行状态读取，使用 Bearer 认证访问回环地址。任务执行使用现有 Kimi Work 登录。

此连接需要安装 Kimi Work，以及 Python 可选依赖 `psutil` 和 `websocket-client`。默认从 Kimi 的数据目录定位 `daimon-bundle`，从运行进程或 Windows 安装记录定位 `Kimi.exe`。目录无法自动识别时，在启动调度服务的环境中设置 `KIMI_DESKTOP_EXECUTABLE`（Kimi.exe 绝对路径）及 `KIMI_DAIMON_BUNDLE`（daimon-bundle 绝对路径）。

```powershell
python -m pip install psutil websocket-client
python .\agent_hub.py serve
```

账户卡片显示本机连接状态，并可点击 **检测连接** 重新检查。任务详情的用量包含 `result_transport`、`conversation_key`、`turn_id` 和本轮 token 明细。会员剩余额度与 token 日志分别记录，手动百分比窗口仍按调度预留规则扣减。

## Kimi Work 共享文件夹接入

调度服务和 Kimi 执行端通过 `.agent-hub/kimi-mailbox` 交换 JSON 文件。启动并登录 Kimi Work 后，在另一个终端运行下面的命令。执行端使用本机已安装的 `psutil` 和 `websocket-client` 检查桌面进程及其回环控制端口。

```powershell
python .\agent_hub.py kimi-worker
```

在看板中把 Kimi 账户的执行接口设为 **Kimi Work 共享文件夹**。文件夹留空即可使用默认路径。执行端离线时任务排队。上线后领取 `inbox` 中的任务，使用 Kimi Work 的本机会话执行，再把回复和本地 token 记录写到 `results`。调度台会把它们存入任务详情。已领取的任务若失联，会标记待确认。共享目录应只由本机用户和执行端写入。

`kimi-usage` 读取桌面版 Daimon 的 `wire.jsonl`，默认跟随 `%APPDATA%\kimi-desktop\daimon-storage.json` 的数据目录设置。传入单个文件或会话目录可缩小统计范围。输出包括输入、输出和缓存 token、有效记录数及跳过的记录数。累计 token 代表本地日志中的用量，会员剩余额度以订阅页为准。

```powershell
python .\agent_hub.py kimi-usage
python .\agent_hub.py kimi-usage 'D:\path\to\conversation'
```

已验证 Kimi Work 安装包自带的 Daimon 可以在隔离目录启动本机控制服务，并通过 WebSocket 响应 `runtime.status`。已有独立启动的 Daimon 控制服务时，可以使用它公布的地址和临时 Bearer 令牌进行探测。探针从当前终端的 `KIMI_DAIMON_TOKEN` 环境变量读取令牌，需要可选的 `websocket-client` 包。

```powershell
python .\agent_hub.py kimi-probe ws://127.0.0.1:实际端口/control
```

已通过本机原生运行时验证任务发送、助手回复与 token 用量回收。`10086` 对应浏览器扩展的 WebBridge。调度连接使用原生运行时发布的回环控制端口。

## 本机 AI 发现

在调度台打开 **本机 AI 发现**，点击 **开始扫描**，也可运行 `python .\agent_hub.py discover`。Windows 扫描匹配已知 AI 软件的安装记录、进程和 PATH 命令。安装 `psutil` 后可枚举运行进程。Kimi Work 通过本机日志提供累计 token，运行时可查询桌面模型。Codex 额度读取调度台已同步的账户快照，DeepSeek API 账户显示在云端账户区。界面标明应用自报、厂商同步、本地日志和调度台手动额度。仅被识别的软件可能暂无模型或额度数据。

### 应用接入

默认广播目录是项目中的 `.agent-hub/ai-discovery`。自定义数据库时，该目录位于数据库旁边。应用或适配器监听 `requests/*.json`，读取 `protocol`、`scan_id` 和 Unix 秒时间戳 `expires_at`。在默认两秒的应答期内，先写临时文件，再原子重命名为 `responses/<scan_id>/<app_id>.json`。扫描结束后，调度台清理本轮请求和应答。共享目录由当前用户和其接入的程序写入。

应答示例（数值为示例）：

```json
{
  "protocol": "local-ai-status/1",
  "scan_id": "<复制请求中的 scan_id>",
  "app_id": "example-ai",
  "name": "Example AI",
  "version": "1.0",
  "model": "example-model",
  "usage": {"value": 18000, "unit": "tokens", "scope": "当前会话"},
  "quota": [{"label": "5 小时", "remaining": 75, "capacity": 100, "unit": "percent"}]
}
```

`app_id` 与文件名一致，由小写字母、数字、点、下划线和连字符组成，以字母或数字开头，最长 64 字符。Kimi Work 和 Codex 分别使用 `kimi` 和 `codex` 关联到已有软件记录。`version`、`model`、`usage`、`quota` 为可选字段，额度窗口可附 `reset_at`（Unix 秒）。应答上限为 16 KiB，仅提交可显示的状态字段。

## 验证

```powershell
python -m unittest -v
```
