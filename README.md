# 老王说跨境 · 每日播客工作流

这套工作流把一篇经过审校的卖家经营稿做成完整播客，归档到飞书，在小宇宙预约次日早上 7 点发布。运营者可以分别核对三个结果：音频是否合格、平台是否保存预约、听众是否能播放。

**流程**　选题与三审三校 → 配音与整期校验 → 飞书原行归档 → 平台查重与一次提交 → 重开单集核预约 → 公开验播

## 先在本地跑一次

在仓库根目录运行。需要 Python 3.9 或以上版本、SQLite 命令行、系统时区数据，以及 FFmpeg 和 ffprobe。两者需在 PATH 中，或分别用环境变量 `FFMPEG`、`FFPROBE` 指定完整路径。离线测试也会实际编解码合成音频。

```sh
sqlite3 publication_ledger.sqlite3 < schema.sql
python3 media/tools/podcast_daily.py schedule-state --date 2030-01-02
python3 -m unittest discover -s media/tools -p 'test_*.py'
```

第一行仅用于全新目录。空账本查询用于检查安装；离线测试使用临时目录和模拟的外部服务，可以验证空期告警、预约查重和断线后读取原记录等路径。

## 实际运行

- 制作入口是 `media/tools/podcast_daily.py`。用 `stage` 冻结稿件与审稿记录，用 `prepare` 检查素材，明确开启 `--live` 后才调用语音服务。用 `release-package` 校验最终发布包。
- 预约时先运行 `publish-check --live-check`。只有 `reserve-schedule` 成功预留才能通过小宇宙创作中心提交一次。重新打开原单集读回预约时间后，使用 `record-schedule` 留存平台证据。结果未知时回原单集核对。
- `media/tools/podcast_watch.py` 核查晚间成品与预约，`podcast_alert.py` 处理桌面通知和飞书私信，`podcast_desktop_sentinel.py` 负责 macOS 桌面提醒兜底。
- 接入自己的节目需要配置节目与飞书表、具备权限的飞书 CLI、已授权的音色和语音凭据、FFmpeg/ffprobe，以及能操作小宇宙创作中心的已登录浏览器。部署者自行接入调度器和浏览器执行环境。克隆仓库本身不会启动发布。

首次接入时，复制 `podcast_config.json` 为 `podcast_config.local.json`，在私有副本中填写自己的配置。配音前还需在私有运行目录写入已试听音色的绑定文件 `owner_voice_binding.json`，并通过环境变量 `DASHSCOPE_API_KEY` 或 macOS 钥匙串提供语音凭据。示例关闭通知及自动授权，测试可以直接运行。macOS 和飞书云端提醒的部署入口见[告警设置](docs/alerts.md)。

每天各时段的动作、主编审稿要求和验收证据见[运营流程](docs/workflow.md)。本仓库是公开源码导出版。节目素材、账号授权、发布账本和运行回执保存在各自部署环境。
