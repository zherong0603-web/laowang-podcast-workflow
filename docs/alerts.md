# 晚间检查与通知

项目以北京时间运行。17:00、18:00、21:00 的本地检查分别核对次晨 07:00 的稿音、发布包和同一集的预约回执。回执须晚于或等于本轮检查时间，且发布时间、单集版本和发布包摘要均匹配。18:00 或 21:00 检查成功时，显式运行的 `--live` 会向原飞书记录写入“次晨预约实核日”，并重新读取确认。

15:00 至 17:00 前，次日预约的浏览器断线（`NATIVE_BROWSER_UNAVAILABLE`）交给原任务恢复。17:00 还未确认预约，桌面和飞书各提醒一次。18:00 同一故障沿用原回执，补齐缺失的版号。若曾恢复后再次失约，单独提醒。飞书写入后若仍显示旧日期，等 2 秒、4 秒各读一次，只写一次。飞书延迟不改变小宇宙已保存的预约结果。20:30 云端检查独立运行。

每天 21:00 到次日 10:00 前只记录结果。为给发送留出一分钟，桌面和私信从 20:59 起停止新发送。平台可能延迟显示已提交的消息。次日 10:00 由原调度器核对当天公开、验播及留档。已恢复的跳过，只把仍需处理的问题用当天日期、检查点 `10:00` 和 `MORNING_UNRESOLVED` 合并提醒一次。

## 本地检查

先按根目录说明准备个人配置与 SQLite 数据库。独立检查入口默认预览，以下命令均可从仓库根目录运行。

```sh
python3 media/tools/podcast_watch.py tick
python3 media/tools/podcast_desktop_sentinel.py
python3 media/tools/podcast_alert.py dispatch --event /path/to/event.json
```

为事件文件填写 `release_date`、`checkpoint`、`issue_code`、`title` 和 `message`。例如检查点可填 `17:00`，故障代码可填 `MISSING_NATIVE_SCHEDULE`。选填 `edition_id`、`base_record_id` 可将事件绑定到原有资产，`program_id` 默认取本机配置的节目 ID。

通知默认关闭。实际发送需在本机配置中启用 `notifications.enabled`，并在命令中显式指定 `--live`。飞书通道使用操作者自己的 `lark-cli`、机器人身份和收件人绑定（`owner_open_id`、`feishu_chat_id`、`feishu_app_id`）。晚检原表回读使用用户身份，读取 `review.base_token`、`review.table_id` 和 `review.base_url`。若账本记录显示请求结果未知，可用同一事件运行 `podcast_alert.py reconcile --event /path/to/event.json --live` 回读原回执。

## 独立的飞书私群

默认沿用原来的本人私信。要把新提醒发往专群，在本机私有配置的 `notifications` 中设置 `feishu_target` 为 `private_group`，将 `feishu_chat_id` 改为该群 ID。若有历史私信，将旧会话 ID 存为 `previous_dm_chat_id`，只供核对已有回执。保留本人和原机器人的身份配置。请勿将真实 ID 提交到仓库。

使用 `python3 media/tools/podcast_alert.py check-group --live` 只读核验。允许发送的时段内，须确认登录应用匹配、群为内部私群、群主为本人、成员只有本人和指定机器人。仅在退出码为 0 且 `verified` 为真时，其他预约回执工具才可使用返回的 `chat_id`。群成员变化或读取失败时停止发送，保留原通知，待下次核实后再试。已提交或结果未知的消息只查原会话，不向新群重投。桌面提醒和独立的云端后备各自运行。

## macOS 桌面后备

独立看守只读取检查心跳和系统通知记录。在最近一轮晚间检查过去十分钟后，若仍无有效心跳，启用的看守可通过原生助手申请一次桌面通知。账本记录发送结果不明时只按原请求 ID 回读。macOS 可确认通知已接收或出现在通知中心，横幅可见性和人工阅读状态仍需单独验证。

原生助手需在 macOS 上使用 Swift 工具链编译，且以具有稳定签名和标识的应用包运行。以下命令演示如何在当前目录生成应用包。临时签名可验证包结构，持续使用时需维护自己的签名和系统通知授权。

```sh
app='Podcast Alert.app'
mkdir -p "$app/Contents/MacOS"
cp media/templates/macos/Info.plist "$app/Contents/Info.plist"
swiftc media/tools/notification_probe.swift -o "$app/Contents/MacOS/notification_probe"
codesign --force --sign - "$app"
codesign --verify --strict "$app"
```

实际使用时，将应用包和 `podcast_desktop_sentinel.py` 放到 `~/Library/Application Support/PodcastWorkflow/evening-watch/`。将 `notifications.desktop.backend` 配为 `native`，`executable` 配为该包内可执行文件的绝对路径。查看设置用 `--settings`，首次需要本人同意时可显式运行助手的 `--request-authorization`。

[launchd 模板](../media/templates/macos/evening-watch.plist.in) 的 `@SUPPORT_ROOT@` 需替换为当前用户 `Library/Application Support/PodcastWorkflow` 的绝对路径。核对其中 Python 路径支持 Python 3.9 及以上版本。模板启用后会调用看守的 `--live`，单独下载或运行单测均不会安装定时任务。

## 飞书云端晚检

[晚检模板](../media/templates/feishu/evening-watch.json) 在每天 20:30 查询专属节目表中“次晨预约实核日”为当天的记录。查询为零时向指定负责人发一条含原表链接的私信，有匹配记录时结束检查。该查询按节目专属表和日期判断。一个表含多档节目时应先增加节目筛选，否则另一档节目的记录可能抑制提醒。

| 占位符 | 本机副本中填写的值 |
| --- | --- |
| `{{CLIENT_TOKEN}}`、`{{PROGRAM_TITLE}}` | 本次工作流创建请求的幂等键和节目名称 |
| `{{FIRST_DATE_YYYY_MM_DD}}` | 首次执行日期，格式 YYYY-MM-DD。触发器所在时区选北京时间 |
| `{{TABLE_NAME}}`、`{{EDITION_FIELD}}`、`{{CHECK_DATE_FIELD}}` | 节目表名称、版本列、日期时间列。沿用本地晚检时，两列分别命名为“版本”和“次晨预约实核日” |
| `{{RECIPIENT_OPEN_ID}}`、`{{RECIPIENT_DISPLAY_NAME}}` | 操作者有权通知的收件人标识和姓名 |
| `{{REVIEW_BASE_URL}}` | 收件人可访问的节目原表链接 |

字段 `today` 由平台在执行时按日解析。步骤 ID 和 `$.read_stamp.recordNum` 是模板内部引用。可在本地使用 `python3 -m json.tool media/templates/feishu/evening-watch.json` 校验 JSON，填值后的平台连接、表结构、时区和发送权限均须在自己的飞书环境确认。云端缺少当天标记只表明缺少回填，次晨预约结果以原单集回执为准。
