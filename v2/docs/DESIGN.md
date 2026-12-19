# 微信 iLink 驱动 v2 设计

2026-12-18 夜，用户 批准开工。约束：管道仍走腾讯官方 iLink 接口；
不做个人微信协议模拟/桌面自动化；新旧并行，切换需 用户 确认。

## 1. 延迟诊断（现行驱动）

### 现行链路
```
用户 微信发消息
  -> iLink getupdates 长轮询（服务端 hold ≤35s，有消息应立即返回）
  -> hook 脚本 ilink-watch.sh（hook 每 5s 触发一轮，单实例锁；
     每轮本身就是一次长轮询，实际近似常驻轮询）
  -> 批次落盘 ilink-pending.json，立即点亮 typing
  -> wake 一个 Muse worker（冷启动：加载上下文/记忆后才回复）
  -> worker mv 认领、组织回复、ilink.py send（实测发送本身
     中位 1.43s，n=126 条审计，min 0.92s / max 3.46s）
  -> 回复后 warm-wait 守候：idle 180s、总上限 1800s、poll 5s；
     超过 3 分钟没说话 worker 退出，下一条重新冷启动
```

### 今晚实测样本（2026-12-18 凌晨）
- 02:42 用户 连发三条（截图时间，分钟精度）
- 02:45 本机才出现收到痕迹（seen/contacts 文件 mtime）
- 02:47 worker 认领处理（processing 文件 mtime）
- 02:48 两条回复发出（send_audit）
- 总延迟约 6 分钟：拾取约 3 分钟 + worker 处理约 3 分钟。

### 各段归因
| 段 | 理论值 | 实际问题 |
|---|---|---|
| hook 调度 | 5s 间隔，但长轮询占满，轮间空隙秒级 | **2026-12-18 上午修正：这才是拾取延迟主因，见第 7 节**。hook 日志实测调用成串运行约 2 分钟、串间静默 10–28 分钟，静默期根本没人在 poll |
| getupdates 长轮询 | 有消息立即返回 | 轮询本身正常（每轮 hold 约 19s）；昨晚拾取慢约 3 分钟、今早约 6 分钟，都是消息落在 hook 静默期、等下一串才被拉到 |
| wake 冷启动 | — | worker 每次冷启动要读记忆/上下文，分钟级；warm 只保 180s，隔久必冷 |
| worker 处理 | 简单回复应秒级 | 今晚 worker 还去查了链接过期原因，属任务本身耗时；但全程无任何中间反馈，用户感知就是“掉线” |
| send 本身 | 中位 1.43s | 不是瓶颈 |

poll.log 全量 143 条均为 POLL_ERROR（远端断开），2026-12-16 11:05
至 12-17 17:35 UTC；抖动频繁但告警闭环（满 10 分钟才报）工作正常。

### 诚实上限
Muse hook 机制决定了**没有真正常驻的 agent 会话**：worker 是被
wake 出来的，warm-wait 是用一个阻塞脚本把会话“吊”住。v2 能做的
是把 warm 窗口拉长、冷启动读的东西压小、长任务先给反馈、每段打点
可观测；做不到像本地聊天 App 那样毫秒级。典型文字回复目标：
热态十几秒内、冷态先 typing+确认气泡、正式回复分钟内。

## 2. v2 方案（已实现于本目录，未切换）

| 改动 | 文件 | 说明 |
|---|---|---|
| warm 窗口拉长 | `scripts/ilink-warm-wait-v2.sh` | idle 180→900s、总上限 1800→7200s、poll 5→2s，均 env 可调；代价是 worker 会话占用更久，靠总上限兜底 |
| 延迟打点 | `latency.py` + watch/warm 脚本埋点 | poll_received/wake/warm_hit/claim/ack_sent/reply_sent 写 `~/hooks/state/latency.jsonl`，`latency.py stats` 出各段中位/p90 |
| 冷启动快照 | `context_snapshot.py` | 预生成 ≤6KB `shared-context.md`（长期事实摘录+近期微信事件），冷 worker 只读这一份；需配 cron 每小时刷新（切换时加） |
| 长任务确认气泡 | `ack_policy.py` + `WORKER_CONTRACT.md` | 媒体/长文/生成查办类任务认领后数秒先发“收到，我来处理”，短闲聊不打扰 |
| 媒体策略 | `media_policy.py` | 按实测阈值 direct/compress/link 三档，压缩明说不静默降质，失败降档不重试同路 |
| watch 脚本 | `scripts/ilink-watch-v2.sh` | upstream 脚本 + 打点，其余语义（锁、队列、告警闭环、typing 秒亮）原样保留 |

typing 指示现行版已是落盘即亮，v2 保留。

## 3. 媒体实测（upload-only，不投递）

方法：`upload_probe.py` 只做 getuploadurl + CDN upload，
不调用 sendmessage，用户 微信不会收到任何东西。
2026-12-18 凌晨实测：

| 文件 | 体积 | 出口 | 结果 | 耗时 | 速度 |
|---|---|---|---|---|---|
| sample-video.mp4 | 1.66MB | 本机 curl | 200 成功 | 2.96s | 562KB/s |
| sample-480p.mp4 | 2.43MB | 本机 curl | 200 成功 | 2.32s | 1.05MB/s |
| sample-480p.mp4 | 2.43MB | 本机 urllib | 200 成功 | 2.90s | — |
| zaoyang 720p | 6.64MB | 本机 curl | **500 失败** | 32.86s | 202KB/s |
| zaoyang 720p（重测） | 6.64MB | 本机 curl | 200 成功 | 4.21s | 1.59MB/s |
| zaoyang 原片 | 21.6MB | 本机 curl | 200 成功 | 10.33s | 2.14MB/s |
| sample-480p.mp4 | 2.43MB | 远程出口 curl | 连接超时 | 180s | 0（scp 到远程机 仅 4.37s，卡在 远程出口→CDN） |

结论：
1. **不是体积上限**：21.6MB 直传成功。昨晚 2.4/6.4/21MB 全灭、
   今晚同文件全过，变量是当时出口速度。
2. **500 是上传时长窗口**：唯一失败样本字节全部传完、耗时
   32.86s、均速 202KB/s；成功样本全部 ≤10.33s。推断 CDN 对
   单次上传有约 30s 窗口，速度塌陷超时即 500。
3. **远程出口到不了微信 CDN**（180s 连接超时、0 字节），
   换远程出口上传这条路不通；临时隧道 只适合做下载链接
   （方向相反，昨晚已验证 1.9MB/s）。
4. 本机出口速度波动大（0.56–2.14MB/s），策略必须带守卫。

`media_policy.py` 阈值（以实测为准）：
- ≤25MB 直接直发（21.6MB 已证），curl 加
  `--speed-limit 256KB/s --speed-time 10` 守卫，速度塌陷
  提前中止、不等 30s 窗口白耗；
- 上传失败用新 getuploadurl 重试 1 次（upload 阶段重试安全，
  未投递；sendmessage 绝不盲重试）；
- 仍失败则压缩到约 6MB 再直发（明说压过）；
- >25MB 或压缩会毁画质（视频码率 <400kbps）走临时链接兜底。

## 4. 会话过期自动告警

现行 alert loop 已具备：watch 脚本发现 TOKEN_EXPIRED 立即 wake
一次、之后每小时复报，恢复后 wake recovered，交付面是 side chat
「微信」。v2 改进两点（切换时生效）：
1. wake 时附带一键重扫：worker 收到 token_expired 后直接生成
   新二维码链接发到 side chat（`ilink.py qrcode` + 后台
   `login <id>` 等待），用户 点开扫完即恢复，不用先来问。
   2026-12-17 22:28 手工流程已验证这条路通（32 小时过期→
   扫码→LOGIN_OK），v2 把它自动化。
2. latency 打点记 token_expired/recovered，可统计会话实际寿命，
   以后能预判过期窗口提前提醒。

注意：过期后微信侧发不出任何消息，告警只能走 Muse side chat；
用户 说过有时看不到主聊天消息，Muse 聊天
各报一次更稳（切换时确认投递面）。

## 5. 切换 / 回滚步骤（需 用户 醒来确认后执行）

切换（约 5 分钟，期间微信消息不丢，队列落盘）：
1. 备份现行 hook 定义与脚本：
   `cp ~/hooks/definitions/ilink-wechat-watch.json v2/backup/`，
   同理 `~/hooks/scripts/ilink-wechat-watch.sh`。
2. wrapper 脚本改指向 v2 watch：
   `~/hooks/scripts/ilink-wechat-watch.sh` 里 exec 改为
   `v2/scripts/ilink-watch-v2.sh`（env 不变）。
3. hook prompt 追加 `WORKER_CONTRACT.md` 四条增量
   （快照/确认气泡/打点/媒体策略/warm v2 脚本路径）。
4. 加 cron：每小时 `context_snapshot.py` 刷新快照；
   每天 `latency.py stats` 汇总（静默，异常才报）。
5. 用户 在微信发一条测试消息，核对：typing 秒亮、回复到达、
   latency.jsonl 有完整分段；再发一条隔 5 分钟的，验证 warm 命中。

回滚：wrapper exec 指回 bridge 的 ilink-watch.sh、hook prompt
去掉增量、删 cron。队列/会话/绑定文件 v2 未改格式，回滚无数据风险。

## 6. 未做 / 做不到
- 真正常驻 agent 会话：hook 机制不支持，warm 拉长是上限内的最优。
- 突破 iLink 协议本身的限制（会话约 32 小时过期、媒体单 POST
  上传）：只能靠自动重扫告警 + 媒体分档策略绕。
- 今晚未做任何切换、未停旧 hook、未向 用户 微信发测试消息。

## 7. 根因修正（2026-12-18 上午）：hook 成串调度 + 常驻轮询

### 新证据
用户 约 09:40 发微信、09:47 才收到回复，他 09:46 打开 Muse app
与恢复时刻重合。查 `~/hooks/logs/ilink-wechat-watch.jsonl`（3543 次
调用）实测：hook 并非每 5 秒连续运行，而是成串运行约 2 分钟后
静默 10–29 分钟（今早 08:04–08:06、08:34–08:36、08:50–08:52、
09:04–09:06、09:34–09:36 各一串）；全程 78 次超过 2 分钟的空洞，
最长 28.3 分钟。09:40 的消息落在静默期，下一串 09:46:28 才启动
并拉到（new_wechat_messages），09:47 回复。打开 app 与恢复重合
是巧合还是调度随前台活跃，单样本不能断言；能断言的是静默期
没人 poll，拾取延迟上限 = 静默剩余时长。昨晚 v2 治了冷启动与
媒体、没治这一层，特此修正第 1 节归因。

### 唤醒路径评估（关键约束）
常驻进程写 pending 文件本身不会 spawn agent。逐条评估：
- **hook wake**：唯一现成的事件唤醒，但调度成串，就是病灶本身。
- **cron agent**：能唤醒，但同样是调度机制、会迟到，只适合做
  恢复/看门狗，不适合做拾取主路径。
- **systemd 常驻服务**：能连续 pickup（长轮询+落盘+typing），
  但进程退出/写文件不唤醒 agent，单独不够。实测服务上下文：
  直连 iLink 超时、经本地代理（host:port、无凭证写入 unit）可达，
  网络可行；`systemd-run` 在工具环境连不上 bus，装 unit 需走
  systemctl + canonical unit 文件。VM replacement 后 unit 文件
  本身不保证恢复，需 recovery cron 重新 install/enable。
- **后台 exec 完成回执**：agent 以 background exec 启动常驻轮询器，
  轮询器拉到消息落盘后退出，运行时把完成结果作为 handoff 送回
  启动它的 agent——这是有实证的唤醒通道（本运行时后台命令完成
  即回投）。**选定此为唤醒主路径。**
- **热 worker 自轮询**：与上条同族（worker turn 内阻塞轮询，
  warm-wait 是先例）；后台 exec 形态不占 worker turn、退出即回投，
  更干净。两者可组合：回投唤醒的 worker 回复后重新拉起轮询器。

### 选定方案（resident/）
`resident/resident_poll.py` 常驻长轮询，复用 ilink.py poll/commit
两段式与队列语义：
- live 模式持共享驱动锁 `ilink-driver.lock`（hook 脚本见锁自动
  让路，不双 poll 抢游标）；拉到批次→原子写 pending→typing→
  commit 账本→退出码 10 NEW_MESSAGES（回投唤醒 agent）。
- token 过期退出 11（agent 生成重扫链接）、轮询连续失败 10 分钟
  退出 12、pending 已存在退出 14、满 6 小时退出 13 REARM，
  每种退出都回投唤醒 agent 处理并重新拉起。
- 心跳文件每轮刷新；warm marker 同步维护兼容旧脚本。
- 兜底链：轮询器/agent 死了→驱动锁释放→hook 下一串按旧路径
  拾取并唤醒 worker，worker 重新拉起轮询器；另配 cron 看门狗
  （约 15–30 分钟）查心跳陈旧则 agent 重拉。兜底延迟上限回到
  现状量级，不会比现在更差。
- systemd unit 模板 `resident/ilink-resident.service` 作为可选
  pickup 加强层保留（canonical unit 存 persistent home、绝对
  路径、Restart=always、default.target），但不单独宣称可靠：
  它不唤醒 agent，且 replacement 恢复靠 recovery cron。与后台
  exec 轮询器二选一运行，驱动锁防双跑。

### 切换 / 回滚（在第 5 节基础上追加，需 用户 确认）
1. 先按第 5 节切 v2 watch/warm/contract。
2. worker 契约追加：每次回复后（及冷启动处理完批次后）以
   background exec 拉起 `resident_poll.py --mode live`；收到其
   完成回投时按退出码处理（10 认领 pending 回复、11 发重扫
   链接、12/13/14 检查后重拉），处理完再次拉起。
3. 加 cron 看门狗：查 resident 心跳 >10 分钟陈旧且无 pending
   处理中，则重新拉起轮询器（静默，失败才报）。
4. 实测：用户 微信发一条，核对 typing 秒亮、回复分钟内、
   latency 打点完整；隔 15 分钟（跨 hook 静默期）再发一条，
   核对拾取不再等下一串。
回滚：停拉起轮询器（或 kill 进程，锁自动释放），hook 旧路径
立即恢复；删看门狗 cron。队列/会话格式未改，无数据风险。

### 实测（影子模式，不消费真实消息）
见 REPORT.md 追加节与 `resident/shadow-20261218.log`：影子轮询
真实调用 getupdates（只拉不提交、不写 pending、不 typing，
独立影子锁不挡现行 hook），证明 hook 静默期也能连续长轮询。
