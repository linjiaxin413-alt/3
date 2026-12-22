# 停用工具存档

已经停用的小工具，只保存，不再维护。

**仅存档，未授权使用。**

- **X 发帖队列**：`scripts/publish/run_queue.py` 按清单定时发帖，带每日上限、内容哈希核对和相似度检查；`scripts/ops/queue_manifest_sync.py` 核对清单。真正调用 X 接口的脚本没有放进来，所以只能预演，不能发帖。
- **看画面学习**：`scripts/visual_study.py` 从视频里挑画面变化的时刻，用本地视觉模型读屏；`scripts/video_watch_browser.mjs` 在不登录的浏览器里播放公开视频并截图。`fetch`、`watch` 两个子命令和浏览器播放脚本都要用没放进来的脚本，不能直接用。

跑测试：`python -m pytest`，`node --test tests/*.mjs`。
