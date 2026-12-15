# 排障手册（ykt-helper）

## 0. 通用诊断顺序

1. `ykt doctor` —— 看配置文件、服务地址、访问口令是否设置、服务连通、登录状态、引擎状态、课程数。**doctor 恒以退出码 0 结束**，要读输出里的「服务连通 : 失败：…」。
2. `ykt status` —— 登录、引擎、课程与进度汇总。`ykt status --json` 可看原始结构。
3. `ykt logs -n 80` —— 最近日志；`ykt live` 看实时观看状态。
4. 内容类命令再加一步 `ykt auth-check`（输出「登录有效」或「登录已失效，请重新扫码」）。
5. 平台接口疑似异常/改版：`ykt probe`。

CLI 错误统一写到 stderr，形如 `错误：<原因>`，退出码 1（参数错误退出码 2）。常见原因只有四类：

| 文案 | 含义 |
| --- | --- |
| `无法连接服务 <url>（…）。请先启动服务（ykt serve）或用 --url 指定地址。` | 服务没起、地址写错、网络不通、代理问题 |
| `访问口令不正确或未提供：请用 --token 指定，或 ykt config --token <口令>` | **所有** HTTP 401 都被客户端映射成这一句：可能是访问口令错/缺，也可能是平台登录失效 |
| `服务返回错误 HTTP 4xx/5xx：<detail>` | 服务端返回的业务错误（`detail` 才是真正原因） |
| `服务响应超时（…）` | 客户端等待超时（服务可能仍在处理，见第 3 节超时说明） |

## 1. 服务与登录

| 现象 | 处置 |
| --- | --- |
| 服务没启动 | 用户本机 `ykt serve`（默认 `127.0.0.1:8765`，看板同地址）；远程机器用 `ykt config --url http://<host>:<port> --token <口令>`，或每条命令加 `--url`/`--token` |
| 怀疑 `--token` 或配置口令不对 | `ykt status` 也报 `访问口令不正确或未提供` 时就是口令/地址问题；`ykt config --token <口令>` 重设，或命令里用 `--token` |
| 登录过期 / `auth-check` 显示「登录已失效，请重新扫码」 | `ykt login`：二维码图片保存到 `~/.ykt-helper/login-qr.png`（或 `.jpg`），并打印看板地址；把路径/地址交给用户，**用户本人微信扫码并确认**，最多等 5 分钟。成功后 `ykt auth-check` 应为「登录有效」。`--no-wait` 只生成二维码不等待；`--cookie` 仅在用户主动提供 Cookie 时用。不要反复 `login` 刷二维码 |
| `ykt login` 输出「登录未完成：…」或「等待超时，请重新执行 ykt login」 | 二维码过期/用户未确认；重新执行一次 `ykt login` 让用户扫 |
| 登录后引擎没继续 | 视需要 `ykt start`（或 `ykt course <id> start`）恢复 |
| 需要重装 CLI / MCP / 技能 | `ykt setup --client all`（或 `--client codex claude workbuddy`；`--mcp-only` / `--skill-only` / `--skip-config`）；会把 `skills/ykt-helper/` 整个目录（含 `references/`）链/复制到客户端技能目录，并注册 `ykt` MCP 服务。不要向用户回显 `ykt mcp-print` 的输出——其中可能含访问口令 |

## 2. 视频托管

| 现象 | 处置 |
| --- | --- |
| `ykt start` 后引擎在跑但 `ykt live` 空 | 多半没有已勾选课程：`ykt courses` 看「已勾选」；`ykt enable-network` 重新勾选网络课程，或 `ykt course <id> enable`；再 `ykt start` |
| 刚 `ykt sync` 完课程列表不全 | 同步是异步任务，等 30–60 秒再看 `ykt status` / `ykt courses`；网络慢时多等一会 |
| 进度长时间不动 | `ykt logs -n 80` 看是否有风控提示、心跳异常或错误；风控触发时助手会自动降速退避，属正常保护，不要调高 `engine.speed` / `engine.max_parallel_videos`（默认 1.0x / 2 路）；必要时 `ykt refresh` 刷新进度后再判断 |
| 日志出现「连续异常已放弃」/ 某章失败 | `ykt leaves <course_id>` 找到该章与 `leaf_id`：`ykt leaf <leaf_id> retry` 把失败/中止章节重置为待处理并恢复该课（不丢进度）；`skip` 手动跳过；`reset` 把本地进度与已看时长清零后重来（慎用）。非视频章节显示「需手动完成」，属于内容工具范围，用 `retry` 不会让视频引擎处理它 |
| 想调整单课 | `ykt course <id> start\|pause\|enable\|disable\|refresh`（`<id>` 是 `ykt courses` 里的 `#id`） |
| 想立即汇报 | `ykt report` 立即发送进度汇报（飞书/邮件，按已配置的通知渠道） |

## 3. 内容工具（`ykt content` / `ykt_content_*`）

### 3.1 导出

| 现象 | 原因与处置 |
| --- | --- |
| 导出结果里没有某门课 / 某类内容 | 只覆盖**已勾选（enabled）的网络课程**；先 `ykt sync`，再 `ykt course <id> enable`。`--course-id` 取 `ykt courses` 的 `#id`（= 导出里的 `course_pk`），不是平台课程 id |
| 只想看汇总却拿到空数组 | `--summary-only` / `content overview` 只返回 `summary`；带 `--summary-only` 时五个内容数组为空，即使同时加了 `--out` 文件里也只有汇总 |
| 默认导出只打印汇总 | 正常：不带 `--json` / `--out` / `--summary-only` 时只打印汇总并提示加 `--out` 或 `--json` |
| `--types` 报 Unknown | 取值 `homework,discussion,reading,exam`，别名 `hw/作业`、`discuss/讨论`、`read/阅读`、`考试`；写错会返回 400 `未知的内容类型：…` |
| 导出慢 / 超时 | 导出会逐章拉取并解码，并默认逐场探测考试状态：用 `--course-id`、`--types` 缩小范围，或 `--no-probe-exams` 跳过考试探测。注意：当前版本 `--timeout` 只出现在导出报错提示里，**不会**真正改变客户端超时（export 客户端默认 900s，overview 1800s），耗时操作请缩范围或分批 |
| 个别章节没有题面 | 看该条目的 `error` / `decode_error` 与 `summary.errors[]`；重新导出一次，或 `--raw` 保留平台原始字段排障（原始字段未解码，可能仍是乱码） |
| 考试状态全是 `unknown` | 导出时加了 `--no-probe-exams`；需要状态就去掉该参数或跑 `ykt content exam-status` |
| 字体乱码 | 正常完整导出会把作业/考试题面解码为明文；仍乱码时用 `--raw` 对照 `raw.problem_type` / `raw.body_html` 检查，并确认服务端字体缓存可用 |

### 3.2 作业

| 现象 | 原因与处置 |
| --- | --- |
| `错误：…HTTP 400：本地没有作业叶子，请先 sync 课程` | 先 `ykt sync` 并确认课程已 enable |
| `错误：…HTTP 400：answers 不能为空，形如 {"36309475": "A"}` | 答案文件为空或不是 `{problem_id: 答案}` 对象 |
| 逐题 `status: "invalid"` | 看 `error`：选项键不在该题 `options[].key`、题型不支持（仅判断/单选/多选）、答案格式错；修正后重提。`--dry-run` 就会暴露这些问题 |
| 逐题 `status: "missing"` | `problem_id` 不在当前作业里（可能平台作业已更新）。重新 `export`，核对题号后再提交 |
| 逐题 `status: "already"` | 平台 `my_count > 0`，此前已提交。**不要重提**，直接读 `is_right` / `my_score` |
| 逐题 `status: "error"` | `error` 说明原因（限速重试耗尽或平台报错）。稍后只重提这些题；`ok` / `already` 的题不要再放进下一批 |
| 提交很慢 | 作业作答约 18 次/61 秒滚动限速，超限会自动等待；30–40 题一批通常需要几十秒到几分钟，客户端超时 2400s。不要并发或拆小批同时跑 |
| 想知道哪些题已做对 | 提交回执 `results[pid].is_right` / `my_score`，或重新 `export` 看 `homework[].problems[].user`（含 `submitted`、`is_right`、`my_score`） |
| `--dry-run` 回执里 `summary.dry_run` | 演练时 `summary.dry_run` 是校验通过的题数（顶层 `dry_run: true`）；不会调用平台作答接口 |

### 3.3 讨论与阅读

| 现象 | 原因与处置 |
| --- | --- |
| `错误：…HTTP 400：items 不能为空，形如 [{"leaf_pk": 54, "text": "回复内容"}]` | items 文件为空或不是列表（也接受 `{"items": [...]}`） |
| 讨论 `status: "invalid"` | `error` 会说明：`leaf_pk` 不是整数 / 不在讨论叶子列表（用导出里的 `discussions[].leaf_pk`）/ `text` 为空 / `text` 超过 2000 字 |
| 讨论 `status: "already"` | 带 ykt 头的 `student/comment/status` 返回 `data: true`，已回复并计入完成，自动跳过 |
| 讨论评论发出后 `user_comment_num` 仍为 0 | 平台该字段恒为 0，不代表没回复；以 `discussions[].replied`（带 ykt 头 `student/comment/status`）或 `leaf_info.finish` 为准 |
| 评论发出后 `leaf_info.finish` 仍 false、学习进度不计完成 | 评论记到了云身份（`xtbz: cloud`）下。查询与发帖都必须带 `xtbz: ykt` + `classroom-id` 头；cloud 身份的 `student/comment/status` 会假阳返回 true，不能当完成依据 |
| 讨论 `status: "error"` | 平台调用失败，按 `error` 稍后重试；回复成功后有 0.8–1.6s 间隔，不要并发 |
| `reading-mark --leaf-pks` 传的值没反应 | 不在阅读叶子列表里的 `leaf_pk` 会被忽略；用导出里的 `readings[].leaf_pk`。不传 `--leaf-pks` 会逐个检查全部阅读，已完成的返回 `already`（幂等） |

### 3.4 考试

| 现象 | 原因与处置 |
| --- | --- |
| `exams[]` 里 `unpublished` | 未发布（如尚未开放的模拟考），正常，直接跳过 |
| `exam-status --exam-id` 返回 `{"exams": []}` | `exam_id` 不对或不在已勾选课程里；用导出里的 `exams[].exam_id`（= `leaf_type_id`）；先 `ykt sync` |
| `exam-start` 返回 `status: "submitted"` | 已交卷，不会重开；本地无缓存时 `questions: []`。去 `exam-status` 看成绩/结果 |
| `exam-start` 报 `未找到考试 <id>（先 sync 课程，并确认 exam_id 正确）` | 同上：核对 `exam_id` 与课程 enable 状态 |
| `exam-start` 返回 `status: "unpublished"` / `"error"` | `message` 给出原因；`unpublished` 跳过，`error` 稍后重试或 `ykt probe` |
| `exam-submit` 报 `尚未开卷或缺少本地试题缓存：请先调用 exam start` | 还没开卷（或本地状态文件里没有该场考试缓存）且平台也未交卷；先 `exam-start <id>`。注意开卷即计时 |
| `exam-submit` 返回 `status: "invalid"` | 没有提交任何内容。按 `missing`（缺题号）、`invalid`（格式/选项键错）、`unknown`（多余题号）修正；答案键必须与 `questions[].problem_id` 完全一致 |
| `exam-submit` 返回 `status: "already_submitted"` | 提交前 cover 已显示交卷，`submitted_count: 0`；不要重复交，去 `exam-status` 核对 |
| `exam-submit` 返回 `status: "failed"` | 看 `message`（`answer_problem 失败` / `submit_paper 失败` / `submit_paper 已返回，但 cover 未显示已交卷`）。**先 `exam-status` 复核**：已交卷即完成；仍未交卷可重新 `exam-submit`（答案文件需完整）。若本地没有该场题目缓存（例如换了一台机器/状态文件被清理），`exam-submit` 会报「尚未开卷或缺少本地试题缓存」，需先 `exam-start` 重新取卷——该场考试可能仍在计时，先向用户确认再操作 |
| 题目里有图片 | `body` / 选项 `text` 只保留纯文本，图片不进入文本；依赖图片才能作答的题要如实告诉用户，不要猜 |
| `grade` 是 `null` | 成绩未公布（平台未开放 `show_score`）；不是 0 分，不要谎报或猜测。交卷后回查用 `ykt content exam-status --exam-id <id> --json` |
| 想交卷后看逐题对错 | `exam-status` 在本地有该场结果时带 `results_summary` 与 `problem_results`；否则只有状态与平台已公布的字段 |

### 3.5 MCP 专属

| 现象 | 原因与处置 |
| --- | --- |
| 工具返回 `调用失败：…` | 文本里带服务端原因；对照上面各表。先看是不是 401（访问口令/登录）或 400 前置条件 |
| `ykt_content_export` 只返回 `{"saved", "generated_at", "summary", "top_keys"}` | 正常：完整 JSON 已写到 `saved`（默认 `~/.ykt-helper/content-export.json`，可用 `save_path` 指定）。用读文件工具打开它；`summary_only=True` 时才直接返回汇总、不落盘 |
| `ykt_content_homework_submit` 报所有题 `missing` 或奇怪结果 | `answers` 必须是**纯净的** `{problem_id: answer}` JSON 字符串或文件路径；不要把 CLI 风格的 `{"answers": {...}}` 包一层传给 MCP（会被当成题号 `answers`）。`ykt_content_exam_submit` 同时接受两种写法 |
| `ykt_content_reading_mark` 传数组报错 | MCP 的 `leaf_pks` 是逗号分隔字符串（如 `"12,34"`），留空 = 全部 |
| `ykt_cli` 返回被拒绝 / 超时 | 出于安全不允许用 `ykt_cli` 执行 `setup` / `serve` / `login`；单次限 180 秒，耗时的 export / homework 提交请用专用 `ykt_content_*` 工具。MCP 没暴露的操作可退回命令行 `ykt …` |
| 改完技能/文件后不生效 | 客户端技能目录通常是软链或安装时的副本；在仓库改 `skills/ykt-helper/` 后，软链自动生效，副本则重新 `ykt setup --skill-only` |

## 4. 安全提醒（排障时同样适用）

- 不要把 `~/.ykt-helper/config.json`、`data/content_state.json`（含考试会话 Cookie）、`~/.ykt-helper/login-qr.*` 之外的会话信息或 `ykt mcp-print` 输出原样贴给用户或公开渠道；访问口令、Cookie、sessionid 均属敏感信息。
- 不要绕过工具自带限速/幂等去直接请求平台接口；不要为「验证是否提交成功」而重复提交作业或考试。
- 开卷、交卷、提交作业前先确认已得到用户授权；尤其考试，先向用户确认再 `exam-start`。
