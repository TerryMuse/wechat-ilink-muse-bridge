# v2 二次开发层（常驻轮询唤醒 + 媒体策略）

本仓库是 [gfydfhcf/wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge)
的 fork。上游桥负责腾讯官方 iLink 接口的登录、收发与媒体加解密；
`v2/` 目录是我们在其上加的一层，解决实测中遇到的三个问题：
**消息拾取延迟、媒体上传被掐、长任务静默像掉线**。

> 非腾讯官方、非 Muse 官方项目。管道仍走腾讯官方 iLink 接口，
> 不模拟个人微信登录。原作者 gfydfhcf，MIT 协议（见根目录 LICENSE）。

## v2 增加了什么（相对上游 v1.3.3）

1. **常驻轮询唤醒层**（`resident/resident_poll.py`）
   实测 hook 调度成串运行、静默期 10–28 分钟，消息可能躺几分钟
   没人拾取。常驻轮询器由 agent 以 background exec 拉起、连续长轮询，
   拉到批次后原子落盘 pending + typing + 两段式 commit，然后**退出**，
   靠后台完成回投唤醒 agent 回复，回复后重新拉起。持共享驱动锁，
   hook 见锁让路。退出码：10 新消息 / 11 token 过期 / 12 轮询持续失败 /
   13 满时长重拉 / 14 已有 pending / 2 锁被占。
   另有 `--mode shadow` 只观测不消费，用于上线前验证拾取连续性。
2. **媒体上传速度守卫 + curl 兜底**（`media_policy.py` + `patches/`）
   实测 CDN 上传失败是约 30 秒的上传时长窗口被掐，不是体积上限：
   速度塌陷时大文件必死。策略：≤25MB 直发、curl 速度守卫
   （<256KB/s 持续 10 秒中止）、新 getuploadurl 重试 1 次 →
   压缩到约 6MB → 临时链接兜底；压缩必须明说并提供原片。
   另给 `ilink.py._upload_media` 打了 curl 兜底补丁（urllib 经代理
   被重置时改走 curl），见 `patches/ilink-curl-fallback.md`。
3. **延迟全链路打点**（`latency.py`）
   poll_received / wake / claim / ack_sent / reply_sent 等事件逐行
   JSON 落盘，可出分段延迟统计，定位慢在哪一段。
4. **长任务确认气泡**（`ack_policy.py`）
   生成/渲染/下载类长任务先发一句短确认再干活，短聊天不打扰。
5. **冷启动上下文快照**（`context_snapshot.py`）
   把回复所需的上下文预消化成 ≤6KB 快照，冷 worker 先读它，
   不必每次全量加载记忆。
6. **warm-wait**（`scripts/ilink-warm-wait-v2.sh`）
   回复后 worker 短暂保活，紧接着的追问免冷启动；心跳过期自愈，
   hook 恢复正常唤醒。
7. **watch 脚本 v2**（`scripts/ilink-watch-v2.sh`）
   上游 watch + 延迟打点 + token 过期/轮询失败告警闭环
   （首次立即报、每小时复报、恢复报好）。

设计背景与实测数据见 `docs/DESIGN.md`，worker 行为契约见
`docs/WORKER_CONTRACT.md`。

## 架构

```
微信消息 -> iLink getupdates 长轮询
         -> resident_poll.py（常驻，持驱动锁）
         -> pending 文件落盘 + commit + typing -> 进程退出
         -> 后台完成回投唤醒 agent
         -> agent 认领 pending（mv -> processing）-> 回复
         -> 重新拉起 resident_poll.py
hook watch 脚本为兜底：resident 不在时仍能拾取（延迟较高）。
```

## 安装 / 覆盖到 fork

前置：先按上游 README 完成桥的安装、扫码登录与主人绑定
（`bridge/ilink.py`、数据目录、hook 定义均来自上游）。

1. 把本包内容复制到仓库的 `v2/` 目录（保持目录结构）。
2. 按 `patches/ilink-curl-fallback.md` 给 `ilink.py` 的
   `_upload_media` 打 curl 兜底补丁（可选，urllib 上传正常可跳过）。
3. hook wrapper 指向 `v2/scripts/ilink-watch-v2.sh`；
   agent 侧按 `docs/WORKER_CONTRACT.md` 处理 pending 与退出码，
   回复后重新拉起 resident。
4. 可选：`resident/ilink-resident.service` 为 systemd 单元示例
   （注意 systemd 单独只能拾取、唤醒不了 agent，见 DESIGN 第 7 节；
   路径中的 `%h` 按部署目录调整）。
5. 跑测试：`python3 -m pytest v2/tests/`（或 unittest）。

环境变量：`ILINK_DATA_DIR`（桥数据目录，含登录凭证，勿入库）、
`ILINK_HOOK_STATE_DIR`（pending/心跳等状态目录）。

## 要求

- Python 3.10+；媒体兜底需要系统 `curl`。
- 上游桥 v1.3.3（resident 已适配其 poll 不下载媒体、
  落盘后跑 `fetch-media` 的语义）。
- 能以 background exec 拉起长驻进程并接收完成回投的 agent 运行时
  （Muse）；无此机制时 resident 退化为纯拾取，唤醒仍靠 hook。

## 安全须知

- 登录凭证（`data/session.json` 等）、主人 ID、聊天记录、媒体文件
  **绝不入库**，`.gitignore` 已覆盖 data/、session、media、日志与备份。
- 机器人只处理已绑定主人的消息；批准新发信人只能由主人在主聊天操作。

## 致谢与协议

上游 [wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge)
作者 gfydfhcf。MIT License，版权声明见根目录 `LICENSE`，二开保留原声明。
