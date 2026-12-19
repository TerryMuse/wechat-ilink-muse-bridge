# v2 worker contract（切换后写入 hook prompt 的增量）

在现有 bridge `AGENTS.md` step 2 契约之上，v2 只加四条，其余不变
（认领 mv、touch 续租、连发合并、幂等 key、只回主人、订阅/更新
标记、memory-events 回写、绝不批准新发信人、绝不外发 session.json）。

## 1. 冷启动只读快照
冷唤醒时先读 `~/hooks/state/shared-context.md`（6 小时内新鲜才读，
由 `context_snapshot.py` 定时刷新，≤6KB）。快照够用就直接回复；
只有话题明显超出快照时才去翻 MEMORY.md / 日记。热态续聊不重读。

## 2. 长任务先发确认气泡
认领后先用 `ack_policy.needs_ack(msgs)` 判断：媒体、长文、或
生成/查/做类任务，先在数秒内发一条短确认（`ack_text`），
幂等 key 用 `<message_id>-ack`；正式回复仍用 `-1`/`-2` 后缀。
短闲聊不发确认，typing 指示已足够。

## 3. 延迟打点
认领后、确认后、正式回复后各打一针（失败不阻塞回复）：
```
python3 ~/workspace/wechat-ilink/v2/latency.py stamp claim      --batch <message_id>
python3 ~/workspace/wechat-ilink/v2/latency.py stamp ack_sent   --batch <message_id>
python3 ~/workspace/wechat-ilink/v2/latency.py stamp reply_sent --batch <message_id>
```
watch 脚本已打 `poll_received`/`wake`，warm-wait 已打 `warm_hit`。

## 4. 媒体按策略发
发视频/文件前先跑 `media_policy.decide(path)`：
- `direct`：原样直发。
- `compress`：`compress_to_target` 压到目标体积再直发，回复里
  明说压过、原片可走链接补发，不许静默降质。
- `link`：临时下载链接兜底，回复里写清有效期
  （60 分钟）和过期可重开。
上传失败不手动重试同一路径；降一级策略（direct→compress→link）。

## 5. 热等待用 v2 参数
回复后跑 `v2/scripts/ilink-warm-wait-v2.sh`
（idle 900s / 总上限 7200s / poll 2s，均可 env 覆盖），
替代 upstream 的 180s/1800s/5s。

## 6. 常驻轮询器（拾取不依赖 hook 调度，2026-12-18 上午追加）
hook 调度实测成串运行、串间静默 10–28 分钟，静默期没人 poll，
这是拾取延迟主因。切换后：
- 每次处理完批次（及冷启动醒来发现轮询器心跳陈旧时），以
  background exec 拉起常驻轮询器，命令：
  `ILINK_DATA_DIR=~/workspace/wechat-ilink/data ILINK_HOOK_STATE_DIR=~/hooks/state python3 ~/workspace/wechat-ilink/v2/resident/resident_poll.py --mode live --log-file ~/workspace/wechat-ilink/v2/resident/resident.log`
  它持驱动锁连续长轮询（hook 自动让路），拉到消息落盘 pending
  + typing 后退出，退出回投即唤醒信号。
- 收到轮询器完成回投时按退出码处理：10=NEW_MESSAGES 认领
  pending 正常回复；11=TOKEN_EXPIRED 生成重扫链接发 side chat；
  12=POLL_FAILING / 13=REARM / 14=PENDING_EXISTS 检查队列与
  心跳后处理。处理完一律重新拉起轮询器，再进 warm-wait。
- 不要同时跑 systemd 版轮询器；驱动锁冲突时后到者退出
  LOCK_HELD，属正常，不要重试抢锁。
