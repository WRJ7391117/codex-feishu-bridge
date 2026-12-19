# DeepOri Bridge for macOS

连接 Codex 与飞书，把飞书 Bot 变成 Codex Desktop 的移动入口：在飞书里按项目选择桌面版左侧栏中的 Task，发送文字、图片、文件或音频，并接收可更新的运行状态和最终结果。

DeepOri Bridge 是独立开源工具，并非 OpenAI、飞书或 Lark 官方产品。

版本说明：当前源码为 `1.11.23 (build 103)`，支持 `macOS 13` 或更高版本。不得用旧版本或同版本不同构建覆盖。

Mac 保持开机、唤醒、联网且桥接运行时，可以从飞书继续原 Task。即使 ChatGPT 桌面端空闲时仍持有该 Task 的写入权限，支持原生队列的 Codex 也能在原对话里接收纯文字，无需回到 Mac 重开应用。

面向其他 macOS 用户的 BYOA 产品边界和 2.0 验收标准见 [`docs/PRODUCTIZATION.md`](docs/PRODUCTIZATION.md)，当前已验证与待实机验证范围见 [`docs/TEST_MATRIX.md`](docs/TEST_MATRIX.md)。

## 能力

- 飞书机器人一级菜单为“Task 管理”“桌面task”“模型设置”和“提示灯”；“提示灯”下只提供“我的提示灯”和“灯光状态说明”
- “修改当前 Task 模型”可读取并切换当前 Task 的模型、分析强度与速度；运行中修改会保存给下一条尚未开始的消息，压缩上下文仍要求 Task 空闲并二次确认
- “桌面task”→“接续当前 Task”只读取该飞书用户在桥接中选择的当前 Task，并先显示项目、Task 标题和桌面状态供确认；没有有效当前 Task 时只打开选择卡，不自动猜测其他 Task
- 每位授权用户可独立订阅最多 20 个有权访问的 Task；这些 Task 在 Codex Desktop 出现人工门时自动推送操作卡片，完成新运行后自动推送结果，订阅前的历史结果不会补发
- 按 `项目 · Task 标题` 显示所有未归档本地 Task，每页 50 条，可翻页和按标题搜索
- 项目筛选独立列出已授权的本地项目；兼容 Codex Desktop 的 JSONL 和数据库分页历史，迁入数据库的对话不会再因旧文件不存在而被隐藏
- 选中后持续保持当前 Task；并行 Task 返回最终结果时，当前 Task 自动跟随最后送达的结果，便于直接继续追问
- 运行、排队、授权和结果卡片按真实关系显示“当前 Task”“运行 Task”“排队 Task”或“结果所属 Task”，避免切换后旧卡误称当前
- 新版 Desktop 的旧 IPC 不再监听时，自动通过官方共享本地服务继续原 Task；旧版返回 `no-client-found` 时仍可通过官方 deep link 激活一次，并保留未提交消息的手动选择入口
- Desktop 实时同步只订阅当前 turn 的状态变化，不再回放完整历史，避免同一条飞书消息在桌面界面重复显示
- 每位用户有一张持续更新的当前状态卡，集中显示项目、Task、运行/排队状态、最近提问、最近回复和完成时间
- Mac App 显示 Codex 官方接口返回的剩余额度与重置时间；飞书“Codex 额度用量”入口打开的卡片提供实时用量、当日 Task 用量分析和当期 Task 用量分析，不占用当前 Task 状态卡
- Task 卡可切换“全部 Task / 最近使用 / 我的收藏”，收藏和最近记录按飞书用户独立保存
- 指定飞书用户白名单，每位用户独立保持自己的当前 Task
- 按 Codex 项目限制每位用户可查看和提交的 Task
- 未授权用户可在 Bot 单聊中自助提交申请，由 Mac 机主在 App 中分配明确项目后生效
- 可从独立卡片选择项目后新建 Task，也可在卡片中明确取消并退出新建流程
- 可在“切换 Task”卡片中查看已归档 Task，恢复后自动设为当前 Task
- 归档成功后可立即撤销归档、切换到其他 Task 或新建 Task
- 将飞书文字、图片、文档、代码文件和音频提交给同一个 Codex Desktop Task
- 支持单张图片消息和富文本中的多张图片，默认每轮最多 4 张、单张 20 MB
- 使用同一张进度卡持续更新“读取附件、运行、使用工具、整理回复、等待授权、完成”等阶段
- Desktop 接受运行后立即持久化原消息、进度卡和 turn 游标；桥接重启时卡片改为“恢复中”，新版启动后继续跟踪并用原幂等键补齐完整结果
- 同一 Task 运行中收到的新消息会按顺序排队；不同 Task 可并行，排队卡会区分同 Task 串行、Desktop 忙或全局并发已满
- 可在进度卡中停止当前运行；停止结果会区分“已确认”和“未确认”
- Codex 请求命令、文件修改或临时权限时，可在飞书卡片中“允许一次”或“拒绝”
- 完成后先回复文字结果，再逐张回复 Codex 生成或引用的图片
- Codex 明确链接的 Opus/Ogg Opus 音频会作为飞书原生语音返回；MP3、WAV、M4A 等格式会作为音频附件返回
- Codex 明确链接的 PDF、Office、文本和代码结果文件会自动作为飞书附件返回
- 结果图片及附件可来自该 Task 所属本地项目已配置的任一目录，仍会拒绝其他项目目录和符号链接越界；支持将明确链接的 `.3mf` 结果模型作为附件返回并在发送失败时补发
- 最终文字、结果图片、结果音频、结果文件和进度卡发送失败都会持久化；网络恢复后补发而不重跑 Codex
- 标准 macOS 主窗口集中显示事件消费者、运行 Task、排队消息、待补发、最近事件、提示灯配置、诊断和日志入口，并可设置 1～8 个并发 Task；提示灯区域直接发现、选择和绑定实体灯，并显示已验证硬件与中继版本
- 菜单栏保留随时开启、关闭和快速打开控制中心的入口
- 用户级 LaunchAgent 常驻，异常退出后自动重启
- App 内置修复卡片回执的专用 `lark-cli`，避免项目或 Task 已选中但飞书仍提示 `108002`
- App 使用 Sparkle 2，在启动、激活或重开窗口、收到新的飞书事件时检查签名 appcast，不做定时轮询；激活检查限频一分钟并跳过正在进行的更新，事件检查按上次检查时间限频，也可在控制中心手动检查。发现新版本后默认自动下载，存在运行、排队或待补发工作时会等到 Bridge 空闲后再安装；后台更新先停止接收新事件并通过 nonce 握手确认所有事件通道和队列已排空，新组件恢复到三个事件消费者后才完成，否则回滚旧 runtime。`1.11.12` 首次迁移到该机制时 App 本体会正常升级，但旧 runtime 无法参与握手，需要在方便时停止一次桥接运行来完成后台同步
- 支持 Apple Silicon 和 Intel Mac

## 原理

```text
飞书文字 / 图片 / 文件 / 音频 / 卡片 / Bot 菜单
            ↓ WebSocket 长连接
   App 内置 lark-cli
            ↓ NDJSON 事件
     本地 bridge.py
       ├─ 读取 Codex Desktop 本地 Task 目录
       ├─ 检查“飞书用户 → 允许项目”权限
       ├─ 保存“飞书用户 → 当前 Task”状态
       ├─ 持久跟踪“飞书用户 → 多个 Task → 新桌面结果”订阅
       ├─ 向所有白名单用户展示同一 Mac 账户的 Codex 实时额度
       ├─ 将飞书附件下载到本轮受限临时目录
       ├─ 后台运行并原地更新进度卡
       └─ 通过官方共享 app-server 继续同一个 Task（兼容旧版 IPC）
                         ↓
                  Codex 执行与输出
                         ↓
       lark-cli 更新进度卡并回复文字、图片、文件结果
                         ↓
                       飞书
```

这里的 Task 就是 Codex Desktop 左侧栏中的一条对话。项目是 Task 的归类；每次发送消息或附件只是该 Task 内的一轮，不会新建 Task。

桥接在 Mac 本机运行，因此 Mac 必须开机、联网，Codex Desktop 的本地数据必须可用。飞书 Bot 本身不运行 Codex。

Bridge 通过官方 app-server 接收进度、结果、一次性审批和停止确认。服务可连接不代表桌面端与 Bridge 共用同一实例。Task 的目录、模型、分析强度、速度和权限继承原设置。旧版 IPC 仍保留兼容：`no-client-found` 可通过受支持的 `codex://threads/<Task UUID>` 入口激活一次，旧 socket 明确缺失或拒绝连接时自动改用公开协议。任何可能已提交的请求都不会换后端重发；桥接先持久化消息标识，连接中断后按原 Task 历史恢复，并阻止同 Task 后续消息抢先执行。

共享事件连接负责 Task 订阅、桌面接续和提示灯。分页历史以数据库为准，旧 JSONL 残留不会覆盖新记录。

### 桌面端独占对话时

- 桥接只在恢复原 Task 明确遇到写入冲突时使用 Codex 的实验性队列。卡片先显示“等待执行”，确认原 Task 内出现对应消息后才显示运行状态。完成后结果回复到原飞书消息，其他获授权订阅者仍可收到各自的推送。
- 如果回应丢失，卡片显示“确认中”。桥接按 Task 和消息标识核对记录，不自动重发。持有写入权限的进程退出后，共享服务可恢复原对话中的同一条队首消息。桥接不会抢锁、关闭应用或替你批准操作。
- 原生队列沿用原对话设置。图片、音频、文件、待生效的模型设置，以及明确不支持队列的版本，继续在桥接本地按顺序等待写入权限。此时可以在飞书取消本地排队。已交给独立桌面进程的消息，飞书暂不能保证中断或接收其审批请求。

### 断线后如何处理结果

- 正文按顺序分段发送。进度卡失败时会单独补发，已完成的 Task 会释放执行名额。自动回传期间接续同一轮只更新卡片，稍后仍可主动查看。
- 补发前重新核对收件人、会话、项目和 Task。取消后重订从新订阅开始，不补发上一次订阅的结果。旧版本积压的消息如果无法核实归属，会保留在本机，需从原 Task 主动查看。
- 更新前会等待已接收的队列处理完成。桌面端已接收但还未确认开始的消息计入等待数量。

## 安装

### 1. 前置条件

- macOS 13 或更新版本
- 已安装并使用 Codex Desktop / ChatGPT Desktop
- 一个启用了机器人能力的飞书自建应用

App 已内置桥接所需的专用 `lark-cli`；普通用户无需先安装命令行工具。

### 2. 下载 App

从 [Releases](https://github.com/WRJ7391117/codex-feishu-bridge/releases) 下载 `Codex-Feishu-Bridge-macOS-universal.zip`，解压后把 `Codex 飞书桥接.app` 拖入“应用程序”。

当前 Release 使用 ad-hoc 签名且不经过 Apple 公证，另一台 Mac 首次打开时请在 Finder 中右键 App →“打开”。不要用脚本移除系统隔离属性。

### 3. 添加飞书 Bot，再使用首次连接向导

首次打开 DeepOri Bridge 后，先在首页点击“添加 Bot”，输入 App ID 和 App Secret，并通过 Bot 身份与飞书网络检查。Bot 连接成功后，再点击“首次连接向导”，选择“让 Codex 帮我配置”或“我自己手动配置”。Codex 路线会从 App 内本地安装专用配置 Skill，并生成一段可复制到任意 Codex Task 的指令；不需要安装飞书插件。手动路线使用两步向导完成机器人后台设置和使用者授权。

App Secret 只在首页的 DeepOri Bridge 安全输入框中填写。Secret 只通过 stdin 交给内置 `lark-cli`，由它存入 macOS Keychain，不会进入 Codex 对话、进程参数、桥接 `config.json` 或日志。

需要用终端维护时，才使用系统 `lark-cli`：

```bash
lark-cli --profile codex-notify doctor
```

App 运行时优先使用随安装包提供的 `1.0.92-codex-feishu.3`，它在官方 `v1.0.92` 基础上修复 `card.action.trigger` 的 WebSocket 回执类型并同步显示“正在处理…”反馈；Profile 和 Keychain 凭据仍与系统 `lark-cli` 共用。

### 4. 配置飞书开发者后台

在飞书开放平台中完成：

1. 启用机器人能力，并把应用发布到当前租户。
2. 开通消息收发所需权限；至少包括接收单聊消息、读取消息及消息资源、发送/更新消息和上传结果图片（`im:resource`）。文件与音频输入同样依赖读取消息资源。可根据 lark-cli 返回的 `missing_scopes` 精确补充。
3. 在“事件与回调”中启用长连接，并订阅：
   - `im.message.receive_v1`
   - `application.bot.menu_v6`
4. 在“回调配置”中启用卡片回调 `card.action.trigger`。只启动监听但未配置这里时，卡片选择不会产生事件。
5. 在机器人菜单中配置四个主菜单：
   - 主菜单“Task 管理”下添加四个子菜单，动作均选择“推送事件”：
     - “当前 Task” → Event Key `current_task`
     - “切换 Task” → Event Key `select_task`
     - “新建 Task” → Event Key `new_task`
     - “归档当前 Task” → Event Key `archive_task`
   - 主菜单“桌面task”下添加三个子菜单，动作均选择“推送事件”：
     - “订阅桌面 Task” → Event Key `task_subscriptions`
     - “接续当前 Task” → Event Key `sync_desktop`
     - “接续其他 Task” → Event Key `sync_desktop_switch`
   - 主菜单“模型设置”下添加三个子菜单，动作均选择“推送事件”：
     - “修改当前 Task 模型” → Event Key `task_settings`
     - “压缩当前 Task 上下文” → Event Key `compact_task_context`
     - “Codex 额度用量” → Event Key `codex_usage`
   - 主菜单“提示灯”下添加两个子菜单，动作均选择“推送事件”：
     - “我的提示灯” → Event Key `promlight`
     - “灯光状态说明” → Event Key `promlight_legend`
6. 创建并发布新的飞书应用版本；发布成功后菜单可能需要约 5 分钟生效。机器人菜单仅在与 Bot 的单聊中显示。

首次连接向导可启动一次两分钟监听。让机主单聊 Bot 并发送 App 当次显示的六位验证码后，App 才会识别该消息的 `open_id`，但不会自动授予任何项目。终端备用方式如下：

```bash
lark-cli --profile codex-notify event consume im.message.receive_v1 \
  --as bot --max-events 1 --timeout 2m
```

### 5. 配置并开启桥接

打开 `Codex 飞书桥接.app`，主控制窗口会自动出现：

1. 完成首页飞书 Bot 检查，再通过“首次连接向导”识别首位用户；
2. 在“授权用户”中填写备注名，并从 Codex Desktop 左侧栏读取的项目列表中明确选择允许项目；
   - `*` 表示允许访问全部项目；
   - 多个项目用逗号分隔，名称必须与 Codex Desktop 左侧栏完全一致；
   - 点击“添加用户”可继续添加白名单用户；
3. 群 Chat ID 可留空，先使用与 Bot 的单聊；
4. 打开“登录后自动启动”，再点击“立即开启”；
5. 确认 App 中的十二个 Event Key 与飞书后台完全一致，然后分别测试模型设置、上下文压缩、额度用量、订阅、接续和提示灯入口。

未授权用户也可以先私聊 Bot 发任意消息。Bot 只会登记访问申请，不会开放任何 Task；机主在 App 的“待审批访问申请”中点击“配置授权”，填写明确项目并保存后才会生效。

关闭主窗口不会关闭后台桥接。再次点击 Dock 中的 App，或点击菜单栏双向箭头 →“打开控制中心”，即可重新打开窗口。

桥接会在当前 macOS 用户登录后自动启动，但不会自动弹出 App 窗口。首页会区分“正在启动”和“已开启”；三类飞书事件监听全部连接后才显示为已开启。“停止本次运行…”只停止当前登录会话，自动启动开关保持不变；只有明确关闭“登录后自动启动”开关，后续登录才不会自动恢复。

### 6. 卸载或恢复

控制中心的“移除后台服务…”会先确认队列为空，再停止 LaunchAgent 和事件总线、移除运行组件，同时保留飞书 Profile、授权配置、Task 状态和日志。以后重新打开 App 即可恢复安装；要移除 App 本身，再把它移到废纸篓。

只有确认要同时清除本机 Profile、配置、状态和日志时，才运行完整清除；命令会要求在 stdin 中再次输入 `PURGE`：

```bash
"/Applications/Codex 飞书桥接.app/Contents/Resources/bridge/uninstall.sh" --purge
```

## 飞书里的日常操作

- 点击 Bot 菜单“Task 管理”→“当前 Task” → 在聊天底部打开最新状态卡；仅在尚未选择 Task 时进入选择页面
- 点击 Bot 菜单“Task 管理”→“切换 Task” → 卡片只负责先选择项目、再从完整列表中切换到 `项目 · Task 标题`；取消切换时保持原 Task
- 点击 Bot 菜单“桌面task”→“订阅桌面 Task” → 新增订阅时按项目筛选授权 Task；取消时只列出本人已订阅的 Task，可多选一次取消或直接取消全部；订阅不改变当前 Task，Desktop 以后出现的人工门和完成结果会自动推送，收到结果后当前 Task 跟随该结果以便直接追问
- 点击 Bot 菜单“桌面task”→“接续当前 Task” → 卡片显示本人的桥接当前 Task、所属项目和桌面状态；确认“接续当前 Task”后，已完成结果立即推送，运行中的结果跨桥接重启持续跟踪并在完成后推送
- 点击 Bot 菜单“桌面task”→“接续其他 Task” → 先切换 Task，再通过“接续选定的 Task”确认；没有有效当前 Task 时“接续当前 Task”也会进入同一选择流程，不会自动猜测其他 Task
- 点击 Bot 菜单“模型设置”→“修改当前 Task 模型” → 修改当前 Task 的模型、分析强度和标准/快速速度；设置仅影响下一条尚未开始的消息，运行中的这一轮不会改变
- 点击 Bot 菜单“模型设置”→“压缩当前 Task 上下文” → 查看当前项目和 Task，Task 空闲时二次确认后总结较早内容
- 点击 Bot 菜单“模型设置”→“Codex 额度用量” → 打开独立用量卡；卡片内可继续选择“当日 Task 用量分析”或“当期 Task 用量分析”，查看有权访问项目中的 Task Token 排名、占比、单次模型调用用量、主要消耗原因及是否偏高。“当日”从本地当天 00:00 开始，“当期”与当前 Codex 主额度重置周期一致；Token 用于 Task 间比较和异常诊断，不等同于官方额度或账单的按 Task 扣减
- 点击 Bot 菜单“提示灯”→“我的提示灯” → 查看本人名下提示灯、在线状态、默认灯、当前中继、最后逻辑状态和每灯独立的 Task 白名单；安装包已内置 Universal PromLight Helper，无需另装 PromLight App；设备连接和用户归属在 Mac App 首页完成，飞书卡片再分为“提示灯关联哪些 Task”和“提示灯设备设置”两条路径；取消关联时只列出这盏灯已关联的 Task，可多选一次取消或直接取消全部；“解除与 Bridge 的绑定”会停止提醒并清除关联列表，但不会断开 macOS 蓝牙
- 点击 Bot 菜单“提示灯”→“灯光状态说明” → 查看绿常亮、黄常亮、黄闪、红闪及多 Task 聚合优先级；只有显式关联的 Task 参与，离线与设备 ACK/真实灯效验证严格区分
- 多个 Task 并行时，运行进度不会改变当前 Task；某个 Task 完成、失败或停止并返回最终内容后，当前 Task 自动跟随该结果。下一条消息会直接进入刚返回结果的 Task；随后另一个 Task 再返回时，当前 Task继续跟随最新结果
- 在 Task 卡的“显示范围”中切换“全部 Task / 最近使用 / 我的收藏”；可收藏或取消收藏当前 Task
- 项目 Task 超过 50 条时点击“上一页/下一页”；发送“搜索 关键词”可按标题筛选，卡片中可一键清除搜索
- 点击 Bot 菜单“Task 管理”→“新建 Task” → 在独立卡片中选择项目并确认 → 发送 Task 标题 → Bot 创建并自动选择该 Task；点击“取消新建”可随时退出
- 点击 Bot 菜单“Task 管理”→“归档当前 Task” → 独立卡片显示当前 Task → 可取消或二次确认归档
- 归档成功卡片可“撤销归档”“切换到其他 Task”或“新建 Task”
- 点击 Bot 菜单“Task 管理”→“切换 Task” →“查看已归档 Task”→ 选择并确认恢复；恢复后自动成为当前 Task
- 选中一次后直接发送文字 → 始终继续当前 Task
- 直接发送一张图片 → 图片进入当前 Task；没有附带文字时会使用中性的图片提示
- 富文本消息可同时包含文字和多张图片
- 直接发送 PDF、Office 文档、文本、代码文件或音频 → 附件进入当前 Task；默认每轮最多 4 个、单个 50 MB
- 运行期间查看同一张进度卡；需要时点击“停止运行”
- Task 运行中继续发送消息 → Bot 显示排队位置，当前运行完成后自动执行；可点击“取消排队…”
- 收到授权卡片时，核对请求说明后点击“允许一次”或“拒绝”
- Codex 返回图片 → Bot 先回复文字，再把图片回复在同一条消息下
- Codex 返回本机 PDF、Office、文本或代码文件链接 → Bot 把文件作为附件回复在同一条消息下
- 再次点击“切换 Task” → 切换到另一个 Task，或点击“取消切换”保留当前 Task
- 发送“当前” → 查看当前 Task
- 发送“对话” → 在消息中重新打开 Task 卡片
- 发送“帮助” → 查看备用文字命令

## 本地文件

```text
/Applications/Codex 飞书桥接.app
~/Library/Application Support/Codex Feishu Bridge/
├── bridge.py
├── config.json
├── control.sh
├── diagnose.sh
└── promlight-helper
~/Library/LaunchAgents/com.deepori.codex-feishu-bridge.plist
~/.codex/feishu-bridge/state.json
~/.codex/log/feishu-bridge.log
```

`config.json` 保存 Profile 名、用户白名单、项目权限和菜单设置，不保存 App Secret。`state.json` 按用户分别保存当前 Task、收藏/最近记录、最近对话摘要、桌面结果订阅、访问申请、搜索/分页状态、待执行输入队列，以及尚未送达飞书的最终文字、图片、音频、文件或卡片。本地待补发图片复制到 `~/.codex/feishu-bridge/reply-images/`，音频和文件复制到 `reply-files/`，送达后自动删除。队列和桌面结果订阅跨桥接重启保留；配置、状态与日志都限制为仅当前 macOS 用户可访问。

## 从源码构建

需要 Xcode Command Line Tools、Go 和网络连接。构建脚本通过 SwiftPM 固定 Sparkle `2.9.6`，校验官方 `lark-cli v1.0.92` 的固定提交和应用仓库中的最小补丁，运行对应 Go 单测，并生成 Apple Silicon + Intel 通用二进制：

```bash
./scripts/build-app.sh
./scripts/install-local.sh
```

`install-local.sh` 会重新构建并先安全更新 LaunchAgent 实际使用的运行脚本，再复制 App；存在活动飞书运行或待处理队列时会拒绝覆盖。

将来如需恢复 Apple Developer 发布，可使用 Developer ID 和 Keychain 中的 notarytool Profile 构建公证包：

```bash
CODE_SIGN_IDENTITY="Developer ID Application: Example (TEAMID)" \
NOTARY_PROFILE="codex-feishu-notary" \
./scripts/build-app.sh
```

没有这两个凭证时构建脚本生成 ad-hoc 包，不会伪装成已公证。每次构建同时生成 `.sha256` 和 `update.json`。当前 Release 工作流使用 ad-hoc 签名，并继续通过 `SPARKLE_PRIVATE_KEY` 生成签名 `appcast.xml`；Sparkle 私钥不写入仓库或日志。

发布时由版本标签触发 `.github/workflows/release.yml`，该工作流是 GitHub Release 的唯一发布入口。发布者只提交并推送版本代码，再推送与 App 版本一致的 `vX.Y.Z` 标签；不要提前手动执行 `gh release create`。工作流会构建并验证 ad-hoc Universal App，生成签名 appcast，先创建并校验草稿 Release，再公开，且拒绝覆盖同版本资产。`update.json` 与旧更新助手暂时保留，用于 `1.11.12` 升级到首个 Sparkle 版本。

构建产物：

- `build/Codex 飞书桥接.app`
- `dist/Codex-Feishu-Bridge-macOS-universal.zip`
- `dist/appcast.xml`（仅 Release 签名步骤生成）

## 安全边界

- 默认只接受配置白名单中的飞书 `open_id`，不会自动开放给同租户其他用户
- 每位用户只能查看和提交其 `allowed_projects` 中的项目；列表展示和提交前都会校验
- 每位用户的当前 Task 独立保存；权限被移除后，原 Task 选择自动失效
- 群聊必须显式列入允许列表，或先由同一用户通过受信任卡片建立状态
- 消息按飞书 `message_id` 去重，回复使用幂等键
- 最终文字回复失败时会记录脱敏原因并进入持久化补发队列；网络恢复后使用原幂等键自动补发
- 安装器在复制任何运行文件前预检全部安装资源、内置 CLI、配置、状态和日志；运行文件先完整暂存，替换失败时回滚，避免半升级
- 排队卡或进度卡更新失败时会保存待补发状态；同一张进度卡只保留最新版本，网络恢复后自动更新，不会重新执行 Codex
- 如果排队消息已经开始执行，尚未送达的旧“已排队”卡会被丢弃，避免恢复后显示过期状态
- 提交结果不确定时不会自动重复执行，避免同一任务运行两次
- 输入图片、文件和音频只从当前飞书消息的资源键下载，限制在本轮临时目录，并在回复完成后删除
- 默认每轮最多输入 4 张图片、单张 20 MB，只接受实际内容为 PNG、JPEG、GIF 或 WebP 的文件
- 默认每轮最多输入 4 个文件、单个 50 MB；只接受常见文档、文本、代码和音频格式，不自动处理压缩包或可执行文件
- 同一 Task 同时只运行一条消息；后续消息进入有界持久队列，默认每个 Task 最多 10 条、全局最多 50 条
- 默认全局最多同时运行 2 个 Task；更多用户或其他 Task 的消息进入队列，避免内存随用户数无界增长
- 队列保留原飞书消息关联和附件资源引用；轮到执行时才下载附件，完成后删除临时文件
- 飞书停止按钮通过 Codex Desktop 中断协议执行；未收到 Desktop 确认时会明确提示用户检查桌面版
- 飞书授权只支持“允许一次”或“拒绝”，不会授予永久权限，也不会绕过 Desktop 的权限模型
- 每轮最多发送 8 张结果图片；本地图片只接受 Codex 明确返回且实际存在的常见图片格式
- 单张待补发结果图片默认最多 20 MB，补发缓存总量默认最多 100 MB；超限会淘汰最旧缓存
- 每轮最多发送 4 段结果音频、单段 50 MB；只处理 Codex 最终回复明确链接的受支持本机音频
- Opus（`.opus`）和 Ogg Opus（`.ogg`）使用飞书原生播放器；其他支持格式作为附件发送
- 每轮最多发送 4 个结果文件、单个 50 MB；只处理 Codex 最终回复明确链接的受支持本机文件
- 待补发结果音频和文件复制到私有缓存，总量默认最多 200 MB；普通网页链接不会自动上传
- 桥接不绕过 Codex 的权限、沙箱或用户确认
- 公开仓库不包含任何 App Secret、Token、用户 ID、Chat ID 或本机 Task 数据

## 与 Codex Remote 的当前差异

Desktop 的“置顶”目前没有可供第三方稳定调用的 Codex app-server 方法，因此桥接不直接修改 Codex SQLite 或 Electron 私有状态；置顶仍在 Desktop 中操作。飞书真实点击、结果文件、文件/音频输入和授权回调仍需要在目标租户中做端到端验收，本地自测不能替代该证据。

## License

[MIT](LICENSE)
