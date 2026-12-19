# ilink.py 媒体上传 curl 兜底补丁（相对上游 v1.3.3）

## 问题
部分主机上，`urllib` 经代理向微信 CDN 上传媒体时连接被重置
（RemoteDisconnected），而同一代理下 `curl` 成功。上游 v1.3.3 的
`_upload_media` 只用 urllib，无等效兜底。

## 改法
在 `bridge/ilink.py` 的 `_upload_media` 中，把 CDN POST 包一层
try/except：urllib 失败时改走 curl 子进程重传同一份密文字节。

要点：
- 上传 URL（含 upload_param）经 stdin 的 curl config（`curl -K -`）
  传入，不进 argv，避免参数出现在进程列表。
- 密文写临时文件，`data-binary @file` 上传；`dump-header -` 从响应头
  解析 `x-encrypted-param` 作为 download_param。
- curl 失败抛 `ConnectionError`，让上游 M-35 的 transient 重试逻辑
  重新走一次 getuploadurl 再试，而不是直接判死。
- 不改变加密、getuploadurl 参数与消息构造，纯传输层兜底。

## 代码片段
插入位置：`_upload_media` 内构造 `req` 并 `urlopen` 的那段，
替换为 try（urllib）/ except（curl）结构，except 分支如下
（与本 fork 中实际运行的代码一致）：

```python
            req = urllib.request.Request(url, data=ciphertext, method="POST",
                                         headers={"Content-Type": "application/octet-stream"})
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    download_param = resp.headers.get("x-encrypted-param")
            except Exception:
                # Local fix 2026-12-17 (re-applied on v1.3.3 2026-12-18):
                # on this host urllib's proxy path to the WeChat CDN is
                # reset (RemoteDisconnected) while curl via the same
                # proxy succeeds. Fall back to curl; URL goes via stdin
                # config so the upload param stays out of argv. A curl
                # failure raises ConnectionError so the M-35 transient
                # retry above re-runs getuploadurl once.
                import subprocess
                import tempfile
                download_param = None
                with tempfile.NamedTemporaryFile(delete=False) as tf:
                    tf.write(ciphertext)
                    tmp_path = tf.name
                try:
                    cfg = (f'url = "{url}"\n'
                           f'data-binary = "@{tmp_path}"\n'
                           'header = "Content-Type: application/octet-stream"\n'
                           'dump-header = "-"\noutput = "/dev/null"\n'
                           'silent = true\nshow-error = true\nmax-time = 120\n')
                    cr = subprocess.run(["curl", "-K", "-"], input=cfg,
                                        capture_output=True, text=True,
                                        timeout=140)
                    for line in cr.stdout.splitlines():
                        if line.lower().startswith("x-encrypted-param:"):
                            download_param = line.split(":", 1)[1].strip()
                    if not download_param:
                        raise ConnectionError(
                            f"CDN upload curl fallback failed rc={cr.returncode}: "
                            f"{(cr.stderr or cr.stdout)[:200]}")
                finally:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
            if not download_param:
                raise RuntimeError("CDN upload: no x-encrypted-param header")
            return {
                "media": {"encrypt_query_param": download_param,
                          "aes_key": base64.b64encode(aeskey_hex.encode("ascii")).decode("ascii"),
                          "encrypt_type": 1},
                "md5": body["rawfilemd5"],
                "rawsize": len(data),
```
