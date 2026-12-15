# 内容接口数据契约（`ykt content` / `ykt_content_*`）

本文件以源码为准，记录字段、答案格式与返回结构，供读结果、写答案时对照。所有命令都支持 `--json`（原样输出服务端 JSON）；不加 `--json` 时打印人类可读汇总。命令失败时 CLI 把错误写到 stderr 并以退出码 1 结束。

## 1. 导出 JSON（`content export`）

顶层固定为 5 个键：

```json
{ "generated_at": "2026-12-15T08:00:00", "summary": {}, "homework": [], "discussions": [], "readings": [], "exams": [] }
```

每个数组条目都带同一组基础字段：

| 字段 | 含义 |
| --- | --- |
| `course_pk` | 本地课程 `#id`（`ykt courses` 里的 `#id`，也是 `--course-id` 的取值） |
| `course_name` | 课程名 |
| `classroom_id`、`sku_id` | 平台课堂/课程标识 |
| `leaf_pk` | 本地章节 id；讨论回复、阅读标记的 `leaf_pk`/`--leaf-pks` 用它 |
| `leaf_id` | 平台章节 id |
| `title` | 章节标题 |
| `raw_leaf_type` | 平台叶类型码：`"3"` 阅读、`"4"` 讨论、`"5"` 考试、`"6"` 作业 |
| `order_index` | 章节顺序 |

`--summary-only` 时仍会访问平台核对状态，但五个内容数组（`homework`/`discussions`/`readings`/`exams`）都返回**空数组**，只有 `summary` 可用；需要逐题内容必须用完整导出。

### 1.1 `homework[]`

| 字段 | 说明 |
| --- | --- |
| `leaf_type_id` | 平台作业类型 id |
| `score_evaluation` | 平台评分方式（原始值） |
| `show_answer` | 平台是否允许看答案（原始值）；**导出里没有逐题 `answer` 字段** |
| `description` | 作业说明，已解码为纯文本（仅完整导出） |
| `exercise_id`、`problem_count` | 平台作业 id、题目数（仅完整导出） |
| `submitted` | 已提交题数 |
| `remaining` | 未提交题数 |
| `score`、`max_score` | 已提交题 `my_score` 之和 / 全部题 `score` 之和 |
| `problems[]` | 题目列表，见下 |

`problems[]` 每项：

| 字段 | 说明 |
| --- | --- |
| `problem_id` | 字符串题号，答案文件的 key |
| `index` | 题序 |
| `type` | 题型文本，如 `单选题`、`多选题`、`判断题`（其他题型无法自动作答） |
| `score` | 分值 |
| `body` | 已解码的纯文本题面 |
| `options` | `[{"key": "A", "text": "选项文本"}]`；`key` 是答案唯一合法取值 |
| `user` | `{"submitted": bool, "my_count": int, "count": int, "is_right": bool|null, "my_score": number|null}`；`submitted == (my_count > 0)` |

- `--raw` 时每套作业多 `raw: {"data": ...}`，每题多 `raw: {"body_html", "options", "problem_type"}`（字体混淆未解码的原始平台字段，仅排障用）。
- 取题失败：该套作业只有 `error`、`problems: []`、`problem_count: 0`；解码失败：多 `decode_error`。`summary.errors` 记录同类错误。
- 示例（完整导出裁剪）：

```json
{
  "course_pk": 1, "course_name": "示例课", "leaf_pk": 123, "title": "第 1 章作业",
  "submitted": 0, "remaining": 2, "score": 0, "max_score": 15,
  "problems": [
    {"problem_id": "36309475", "index": 1, "type": "单选题", "score": 10,
     "body": "以下说法正确的是？",
     "options": [{"key": "A", "text": "选项一"}, {"key": "B", "text": "选项二"}],
     "user": {"submitted": false, "my_count": 0, "count": 0, "is_right": null, "my_score": null}},
    {"problem_id": "36309476", "index": 2, "type": "判断题", "score": 5,
     "body": "该命题成立。", "options": [],
     "user": {"submitted": false, "my_count": 0, "count": 0, "is_right": null, "my_score": null}}
  ]
}
```

### 1.2 `discussions[]`

| 字段 | 说明 |
| --- | --- |
| `topic_id`、`topic_user_id` | 平台话题 id / 发帖人 id |
| `user_comment_num` | 平台 `unit/discussion` 返回的字段，**实测恒为 0**，不能用来判断是否已回复 |
| `commented` | 平台原始标记 |
| `finished`、`replied` | 归一化布尔：带 `xtbz: ykt` + `classroom-id` 头请求 `GET /v/discussion/v2/student/comment/status/`（前端 `get_forum_finish_status` 同款）返回 `data === true` 即已计入完成 |
| `prompt` | 话题引导语，纯文本 |
| `topic_text` | 帖子正文，纯文本 |

失败时有 `error`；`--raw` 时多 `raw: {"leaf_info", "discussion"}`。

### 1.3 `readings[]`

| 字段 | 说明 |
| --- | --- |
| `finish` | 平台原始值（1 = 已完成） |
| `finished` | 归一化布尔 |
| `prompt` | 章节说明，纯文本 |

失败时有 `error`；`--raw` 时多 `raw: {"leaf_info"}`。

### 1.4 `exams[]`

| 字段 | 说明 |
| --- | --- |
| `leaf_type_id`、`exam_id` | 考试 id；**`exam_id == leaf_type_id`**，用于 `exam-start` / `exam-submit` / `exam-status` |
| `status` | `submitted` / `not_submitted` / `unpublished` / `error`；`--no-probe-exams` 时完整导出中为 `"unknown"` |
| `status_code` | 平台原始状态码（4 = 已交卷） |
| `grade` | 成绩；仅平台公布后（`show_score` 开放）有数值，否则 `null` |
| `score_finish`、`result` | 平台原始成绩标记与结果字典 |
| `submitted_at`、`deadline`、`limit` | 交卷时间、截止、时长（原始值） |
| `total_score`、`problem_count` | 总分、题目数 |
| `message` | 状态说明（如未发布原因、错误原因） |
| `results_summary`、`problem_results` | 仅本地持有该场考试结果时出现 |

`--no-probe-exams` 只跳过考试状态探测：`exams[]` 只有基础字段 + `leaf_type_id` + `exam_id` + `status: "unknown"`，考试明细不参与汇总计数（`summary.exams.leaves` 仍会统计到）。`summary.exams.not_submitted` 等列表仅在探测后填充。

## 2. `summary` 结构

```json
{
  "homework": {"leaves": 3, "problems": 20, "submitted": 5, "remaining": 15, "score": 20, "max_score": 100,
               "completed_leaves": 0, "unfinished_leaves": [{"leaf_pk": 123, "leaf_id": "456", "title": "第 1 章作业", "course_name": "示例课", "remaining": 15}]},
  "discussions": {"leaves": 2, "replied": 0, "unreplied": [{"leaf_pk": 54, "leaf_id": "78", "title": "讨论", "course_name": "示例课"}]},
  "readings": {"leaves": 2, "finished": 1, "unfinished": [{"leaf_pk": 12, "leaf_id": "34", "title": "拓展阅读", "course_name": "示例课"}]},
  "exams": {"leaves": 3, "submitted": 1,
            "not_submitted": [{"exam_id": "9001", "leaf_pk": 77, "title": "期中考试", "status": "not_submitted"}],
            "unpublished": [{"exam_id": "9002", "leaf_pk": 78, "title": "模拟考", "message": "..."}],
            "error": []},
  "courses": [{"course_pk": 1, "course_name": "示例课",
               "homework": {"leaves": 3, "problems": 20, "submitted": 5, "remaining": 15},
               "discussions": {"leaves": 2, "replied": 0},
               "readings": {"leaves": 2, "finished": 1},
               "exams": {"leaves": 3, "submitted": 1}}],
  "errors": [{"type": "homework", "course_pk": 1, "course_name": "示例课", "leaf_pk": 123, "leaf_id": "456", "title": "第 1 章作业", "error": "..."}],
  "score": 20,
  "max_score": 100,
  "total_leaves": {"homework": 3, "discussions": 2, "readings": 2, "exams": 3}
}
```

- `homework.completed_leaves = leaves - len(unfinished_leaves)`；`score`/`max_score` 同时出现在 `summary` 与 `summary.homework`，口径为已提交题的 `my_score` 之和 / 全部作业题分值之和。
- `unfinished_leaves`、`unreplied`、`unfinished` 的条目都带 `leaf_pk`、`leaf_id`、`title`、`course_name`（作业未完成项额外带 `remaining`）；它们不是题目，题目只在 `homework[].problems[]`。
- `summary.exams.error` 条目为 `{exam_id, leaf_pk, title, message}`；缺 `exam_id` 等导出阶段错误会进 `errors[]`，条目的原因字段是 `error`。`errors[]` 的具体错误同时汇总在各类的 `error`/`decode_error` 字段。
- `ykt content overview` 返回 `{"generated_at", "summary"}`；`content export --summary-only` 返回同结构。

## 3. 答案格式与归一化

作业与考试使用同一套归一化规则：

| 题型 | 接受写法 | 归一化结果 |
| --- | --- | --- |
| 单选题 | `"A"`、`["A"]`（大小写不敏感） | `["A"]`；键必须存在于该题 `options[].key` |
| 多选题 | `["A","B"]`；字符串 `"AB"`、`"A,B"`、`"A B"`（分隔符 `, ， 空白 | ; ；`） | 去重升序的选项键列表，如 `["A","B"]` |
| 判断题 | `true`/`false`、`"true"`/`"false"`、`"t"`/`"f"`、`"对"`/`"错"`、`"正确"`/`"错误"`、`"是"`/`"否"`、`"√"`/`"×"`、`"✓"`/`"✗"`，或单元素列表 | `["true"]` / `["false"]` |

- 仅支持判断、单选、多选；其他题型返回 `invalid`，`error` 形如「暂不支持的题型：…（当前仅支持 判断/单选/多选题）」。
- 作业答案文件：`{problem_id: 答案}`；也接受 `{"answers": {...}}`。`--answers -` 从标准输入读。
- 考试答案同样 `{problem_id: 答案}`，`{"answers": {...}}` 也接受；键集合必须与试卷 `questions[].problem_id` 完全一致。

## 4. 写操作返回结构

### 4.1 `homework-submit`

```json
{
  "summary": {"requested": 2, "ok": 1, "already": 1, "invalid": 0, "missing": 0, "error": 0, "pending": 0},
  "dry_run": false,
  "results": {
    "36309475": {"problem_id": "36309475", "leaf_pk": 123, "leaf_type_id": "10001", "type": "单选题", "status": "ok", "is_right": true, "my_score": 10, "my_count": 1},
    "36309476": {"problem_id": "36309476", "leaf_pk": 123, "leaf_type_id": "10001", "type": "判断题", "status": "already", "is_right": false, "my_score": 0, "my_count": 2}
  }
}
```

| 逐题 `status` | 含义 | 你要做什么 |
| --- | --- | --- |
| `ok` | 本次作答后平台返回 `my_count` | 记录 `is_right`/`my_score`，永不重提 |
| `already` | 作答前平台 `my_count > 0`（已提交过） | 不重提 |
| `invalid` | 答案格式错、选项键不存在或题型不支持（`error` 说明原因） | 修正后重提 |
| `missing` | `problem_id` 不在任何当前作业里（可能数据过期，`error` 有提示） | 重新 `export` 核对题号 |
| `error` | 本次调用失败（限速重试耗尽、平台报错；`error` / `response` 说明） | 稍后只重提这些题 |
| `dry_run` | `--dry-run` 时给出校验通过且未提交的题，带归一化后的 `answer` 列表 | — |

- `--dry-run` 同样做 `already` / `invalid` / `missing` 判断，但绝不调用作答接口。`invalid`/`missing` 条目在演练与正式提交里结构一致。
- `summary` 字段固定为 `requested/ok/already/invalid/missing/error/pending`（`pending` 为初始化占位，正常结束恒为 0）；`--dry-run` 时 `summary` 额外带 `"dry_run": <校验通过的题数>`，顶层 `dry_run` 为布尔。判断是否演练看顶层 `dry_run` 字段（人类可读输出会加「（演练）」）或逐题 `status == "dry_run"`。
- 平台对已提交题的 `problem_apply` 可能返回 `my_count` 但 `is_right` 为空——以 `already` 记录为准，不要反复探测。
- 限速：作业答案滚动窗口 **18 次 / 61 秒**；每次作答前 0.25–0.55 秒随机间隔；平台提示限速（`in N seconds` 等）时等待 `N+1.5` 秒或 20 秒后重试，单题最多 8 次，耗尽返回 `error`。服务对内容写操作加串行锁。

### 4.2 `discussion-reply`

```json
{"summary": {"requested": 1, "ok": 1, "already": 0, "invalid": 0, "error": 0},
 "results": {"54": {"leaf_pk": 54, "leaf_id": "78", "title": "讨论", "status": "ok", "comment_id": 9001}}}
```

逐项 `status`：`ok`（带 `comment_id` 与 `finished: true`；提交后已复核 `student/comment/status` 为已完成）、`already`（带 `finished: true`；该接口已为已完成，自动跳过，不会重复发帖）、`invalid`（`item` 非对象、`leaf_pk` 不是整数、`leaf_pk` 不在讨论叶子列表、`text` 为空或超过 2000 字，`error` 说明）、`error`（平台调用失败，可重试；或评论已发出但完成状态仍为未完成，带 `comment_id` 与说明）。评论发出后若复核接口异常，返回 `status: "ok"`、`finished: false` 并带 `warning`。成功回复后间隔 0.8–1.6 秒。

**完成态口径**：平台的 `user_comment_num` 在 `unit/discussion` 里恒为 0，评论发出后也不会变；是否已回复/已完成一律以**带 `xtbz: ykt` + `classroom-id` 头**的 `GET /v/discussion/v2/student/comment/status/`（参数 `classroom_id`、`sku_id`、`leaf_id`）的 `data === true` 为准（无效 `leaf_id` 返回 `false`），它与 `leaf_info.finish`（学习进度）口径一致。**必须注意双身份**：同一个账号默认 `xtbz: cloud` 头是云身份，`xtbz: ykt` 头是 mooc 身份；不带 ykt 头发出的评论虽然让 cloud 下的 status 返回 true，但 `leaf_info.finish` 仍为 false、学习进度不计完成。所以 `reply_discussions` 的查询和发帖都会带 ykt 头；自己写探针时也要带。云端身份的 `student/comment/status` 会对云身份评论假阳返回 true，不能作为完成依据。

### 4.3 `reading-mark`

```json
{"summary": {"requested": 2, "ok": 1, "already": 1, "error": 0},
 "results": {"12": {"leaf_pk": 12, "leaf_id": "34", "title": "拓展阅读", "status": "ok", "finish": 1}}}
```

`ok` 本次标记完成，`already` 此前已完成（带 `finish`），`error` 平台失败带 `error`。`--leaf-pks` 只处理给定 `readings[].leaf_pk`（不在阅读列表中的值被忽略）；不传则逐个检查全部阅读，未完成的才真正标记。整个操作幂等。

### 4.4 `exam-status`

```json
{"exams": [
  {"exam_id": "9001", "leaf_pk": 77, "leaf_type_id": "9001", "title": "期中考试", "course_name": "示例课",
   "status": "not_submitted", "status_code": 1, "grade": null, "score_finish": false,
   "result": {}, "submitted_at": null, "deadline": 0, "limit": 3600, "total_score": 100, "problem_count": 10, "message": ""},
  {"exam_id": "9002", "leaf_pk": 78, "title": "模拟考", "status": "unpublished", "message": "考试未发布 ..."},
  {"exam_id": "9003", "leaf_pk": 79, "title": "期末考试", "status": "submitted", "grade": null, "score_finish": false,
   "results_summary": {"grade": null, "correct_count": 0, "finished_count": 0, "problem_count": 10, "submit_time": 0}}
]}
```

- `unpublished`：平台返回未发布（如模拟考未开放），**正常，跳过**；`error`：`message` 为原因；`not_submitted`：可以准备开卷。
- 已交卷的条目若本地存有考试结果（本次或此前在同一份状态文件里交过卷），会附带 `results_summary` 与逐题 `problem_results[]`；没有则为常规字段。`grade` 仍受平台 `show_score` 控制，未公布时为 `null`。
- 单场查询 `--exam-id` 在找不到时返回 `{"exams": []}`（用导出里的 `exams[].exam_id` 核对）；某场 `leaf_info` 失败时列表里会出现 `exam_id: ""`、`status: "error"`、带 `message` 的条目。批量时不传 `--exam-id`。

### 4.5 `exam-start`

```json
{"exam_id": "9001", "title": "期中考试", "course_name": "示例课", "classroom_id": 123, "leaf_pk": 77,
 "status": "in_progress", "status_code": 1, "limit": 3600, "deadline": 0, "total_score": 100, "problem_count": 2,
 "questions": [
   {"problem_id": "36309501", "index": 1, "type": "单选题", "score": 10, "body": "题干文本（已解码纯文本）",
    "options": [{"key": "A", "text": "选项一"}, {"key": "B", "text": "选项二"}]},
   {"problem_id": "36309502", "index": 2, "type": "判断题", "score": 5, "body": "题干", "options": []}
 ],
 "grade": null, "score_finish": false, "result": {}, "submitted_at": null, "message": ""}
```

| `status` | 含义 |
| --- | --- |
| `in_progress` | 已开卷，`questions[]` 为本卷题目；本地有缓存时重复调用直接返回缓存，不会重新计时 |
| `submitted` | 此前已交卷，不会重开；本地有缓存时仍带缓存题目，否则 `questions: []` |
| `unpublished` | 考试未发布，带 `message` |
| `error` | 开卷失败或平台异常，带 `message` |

- **开卷即计时**：只有本地没有该场考试缓存题目时才会调用平台开始考试；开卷前必须得到用户确认。
- `body` 是去除 HTML 标签后的纯文本，`<img>` 图片不会进入文本；只有图片能判断的题不要猜。

### 4.6 `exam-submit`

成功（`status: "submitted"`，与 `exam-status` 单场条目同构并附加 `submitted_count`、`answers`）：

```json
{"exam_id": "9001", "title": "期中考试", "status": "submitted", "status_code": 4, "submitted_count": 2,
 "grade": null, "score_finish": false, "result": {}, "deadline": 0, "limit": 3600,
 "answers": {"36309501": ["A"], "36309502": ["true"]},
 "message": ""}
```

| `status` | 含义 | 处理 |
| --- | --- | --- |
| `submitted` | 逐题作答 + `submit_paper` 成功，且 cover 回查已交卷，带 `submitted_count`（本次作答的题数） | 完成；核对 `grade`（可能为 `null`） |
| `already_submitted` | 提交前 cover 已显示交卷（或本地无会话但平台已交卷），`submitted_count: 0` | 不重复提交 |
| `invalid` | 校验未通过：`missing`（缺题号）、`invalid`（`[{problem_id, error}]`）、`unknown`（多余题号）非空，带 `message` 与已归一化的 `answers`；**没有提交任何内容** | 补齐/修正后重新 `exam-submit` |
| `failed` | 作答或交卷失败：带 `message`、`errcode`/`errmsg`（如有）、`submitted_count`、`answers` | 先 `exam-status` 复核：已交卷即完成；仍未交卷可重新 `exam-submit`（若本地题目缓存丢失，需先 `exam-start` 重新取卷；平台计时仍在走，先向用户确认剩余时间） |

- 常见 `failed.message`：`answer_problem 失败: ...`、`submit_paper 失败: ...`、`submit_paper 已返回，但 cover 未显示已交卷；请调用 exam status 复核，如仍未交卷可重新 submit`。
- 未开卷或题目缓存缺失且平台未交卷时报错「尚未开卷或缺少本地试题缓存：请先调用 exam start」。
- 交卷后平台 `show_paper` 可能拒绝（正常），以 cover 的 `status_code == 4` 为准。

## 5. 错误与超时

| HTTP | CLI 表现 | 来源 |
| --- | --- | --- |
| 401 | `错误：访问口令不正确或未提供：请用 --token 指定，或 ykt config --token <口令>` | 客户端把所有 401 统一成该文案：可能是访问口令错/缺（服务中间件 `detail: 未授权：请输入访问口令`），也可能是平台登录失效（`detail` 为「尚未登录或登录已过期，请先扫码登录」/「登录已过期，请重新扫码登录」）。先跑 `ykt status`：它也报 401 就是口令问题；否则用 `ykt auth-check` 判断登录态 |
| 400 | `错误：服务返回错误 HTTP 400：<ContentError>` | 参数或前置条件错误（未开卷、answers 为空、未知类型、text 过长等） |
| 5xx（502） | `错误：服务返回错误 HTTP 502：<失败动作>：<异常类型>: <原因>` | 平台调用失败（网络、平台改版、风控） |
| 连接失败 | `错误：无法连接服务 ...` | 服务未启动 / `--url` 错 |
| 超时 | `错误：服务响应超时（...）` | 客户端超时或出口超时；缩小导出范围后重试 |

客户端默认超时：`export` 900s、`overview` 1800s、`homework-submit` 2400s、`discussion-reply` 900s、`reading-mark` 300s、`exam-status` 300s、`exam-start` 300s、`exam-submit` 600s。`--timeout` 仅作为 CLI 参数保留（当前版本只用于导出报错提示文案，不会改变客户端超时）；耗时操作请缩小范围或分批。

本地 HTTP 路由（排障参考）：`GET /api/content/export`、`GET /api/content/overview`、`GET /api/content/exam/status`、`POST /api/content/homework/submit`、`POST /api/content/discussion/reply`、`POST /api/content/reading/mark`、`POST /api/content/exam/start`、`POST /api/content/exam/submit`。正常流程通过 CLI 或 MCP 调用即可。

## 6. 限速一览

| 操作 | 窗口/间隔 | 失败重试 |
| --- | --- | --- |
| 作业作答 | 滚动 18 次 / 61 秒 + 每次 0.25–0.55s | 平台提示限速时等待 `N+1.5`s 或 20s，单题最多 8 次 |
| 讨论回复 | 成功后 0.8–1.6s | 平台错误记 `error`，可稍后重提 |
| 阅读标记 | 成功后 0.4s | 平台错误记 `error`，可稍后重试 |
| 考试作答 | 每批 10 题 + 0.6s；交卷后 1.5s 回查 | 由 `exam-submit` 返回 `failed`，按第 4.6 节处理 |

内容写操作由服务端单调限速并串行执行，不要并发调用或绕过工具直接打平台。
