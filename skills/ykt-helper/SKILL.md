---
name: ykt-helper
description: 雨课堂（yuketang）网课进度助手与 Agent Autopilot：微信扫码登录后托管视频、看板与实时状态、风控自适应、通知；通过 `ykt content` / `ykt_content_*` 或随技能分发的 `scripts/ykt_autopilot.py` 完成作业、讨论、推荐阅读、考试，并能多子 Agent 分片作答、幂等提交、监控登录过期、扫码恢复与最终平台核验。触发场景：用户说「网课刷到哪了 / 把课刷完 / 所有进度推进到100% / 帮我把网课挂上 / 同步课程 / 只刷网络课 / 暂停 / 进度汇报 / 帮我处理作业讨论考试 / 登录过期了 / 给我新的登录二维码 / 配 MCP 到 codex/claude/workbuddy」。也用于排查「进度不动 / 心跳异常 / 视频失败」。反触发：与雨课堂无关的通用爬虫、其他网课平台（超星、智慧树等）、未获授权的代考或作弊。
metadata:
  requires:
    bins: ["uv", "ykt"]
  cliHelp: "ykt --help"
---

# 雨课堂网课助手（ykt-helper）

`ykt` = 常驻看板服务 + CLI + MCP 服务。视频托管由服务完成；作业、讨论、推荐阅读、考试由你（Agent）通过 `ykt content` 或 `ykt_content_*` 工具完成：服务负责字体解码、限速、幂等去重与回查，你负责读懂题目、给出有依据的答案。

> 先记住两条不可逆：**作业每题只有一次提交机会**；**考试开卷即开始计时**。没准备好不要试探性提交。

## 零、给其他 Agent 的即用入口：Autopilot 脚本

本技能目录自带 `scripts/ykt_autopilot.py`（仅依赖 Python 3 标准库；`ykt setup` 会把整个技能目录软链/复制给客户端，因此别人的 Agent 安装技能后即可直接用）。用 `<skill_dir>` 表示本 `SKILL.md` 所在目录：

```bash
python3 "<skill_dir>/scripts/ykt_autopilot.py" --help
```

它把本技能从“手工命令速查”升级为“全流程可编排”：

| 能力 | 命令（都在 `ykt_autopilot.py` 之后） |
| --- | --- |
| 生成/轮询新登录二维码 | `qr-create --workdir RUN`、`qr-poll --workdir RUN`、`qr-status` |
| 导出并拆分全部内容 | `prepare --workdir RUN` |
| 校验/归一化答案 | `validate --workdir RUN --available` |
| 演练/提交作业（幂等） | `homework --workdir RUN all --dry-run-only`、`homework --workdir RUN all` |
| 提交讨论 | `discussions --workdir RUN` |
| 标记阅读 | `readings --workdir RUN` |
| 开卷取题 / 交卷回查 | `start-exam ID --workdir RUN`、`exam ID --workdir RUN` |
| 视频监控 / 快照 | `watch --workdir RUN`、`snapshot --workdir RUN` |
| 最终平台核验 | `verify --workdir RUN --refresh` |

其他 Agent 的推荐执行顺序：`ykt doctor` → 确认登录（必要时 `qr-create` 把图片给用户、后台 `qr-poll`）→ 启动/确认视频托管 → `prepare` → 把 `tasks/*.json` 分给多个子 Agent 作答 → `validate` → 串行 `homework` / `discussions` / `readings` / `exam` → `watch` → `verify --refresh`，最后一行必须为 `RESULT: ALL_DONE`。

完整编排、子 Agent 提示模板、幂等状态、扫码恢复、节奏调整和故障表见 **[references/autopilot.md](references/autopilot.md)**。如果只是查状态/改一个设置，继续使用下面更轻量的 `ykt` 命令即可。

## 一、先判断服务是否可达

```bash
ykt doctor      # 配置 + 连通性 + 登录/引擎/课程数概览
ykt status      # 登录状态、引擎状态、进度汇总
```

- `ykt doctor` 的「服务连通」显示 `失败：...`（doctor 退出码恒为 0，看输出）：服务没在跑或地址/口令不对。让用户在本机执行 `ykt serve`，或用 `ykt config --url http://<host>:<port> --token <口令>` 指向远程服务。
- 未登录 / 登录过期：执行 `ykt login`，把输出的二维码图片路径（`~/.ykt-helper/login-qr.png` 或 `.jpg`）或看板地址交给用户，**由用户本人微信扫码确认**；确认后 `ykt auth-check` 应显示「登录有效」。`ykt login --no-wait` 只生成二维码不等待；`ykt login --cookie "sessionid=...; ..."` 仅在用户主动提供 Cookie 时使用。需要后台轮询/自动恢复时优先用 `scripts/ykt_autopilot.py qr-create` + `qr-poll`（见第零节与 autopilot 参考），旧码过期后必须重新生成新图。不要短时间内反复调用 `login`。
- 访问口令、Cookie、sessionid 都是敏感信息：不要打印到聊天里，也不要写进仓库或公开渠道。
- 全局参数 `--json`、`--url`、`--token` 可写在 `ykt` 之后，也可写在子命令之后。加 `--json` 得到完整结构化结果。

## 二、工作流

### A. 视频托管（6 步）

```text
① ykt status            看是否已登录、有几门课在跑
② ykt sync              同步课程（异步，约 30–60 秒后看 status；自动只勾选「网络课程」）
③ ykt enable-network    需要时重新套用「只刷网络课」规则
④ ykt start             开始（没有已勾选课程时不会启动，先做 ③）
⑤ ykt live              确认真的在刷：位置在走、进度在涨、有平台响应
⑥ ykt report            需要时立刻推送一份进度汇报
```

- 引擎只处理视频；作业/讨论/考试等非视频章节会在 `ykt leaves <course_id>` 里标成「需手动完成」，走下面的内容流程。
- 用户想只刷某几门：`ykt courses` 拿 `#id` → `ykt course <id> enable` / `disable` → `ykt start`。

### B. 非视频内容（复制即可跑完）

```bash
ykt auth-check
ykt content overview                                # 先看汇总（不返回逐题内容）
ykt content export --out /tmp/ykt-content.json      # 导出题面/讨论/阅读/考试（含字体解码后的明文）
# ↓ 用读文件工具读 /tmp/ykt-content.json，整理作答；答案与回复各写成一个 JSON 文件
ykt content homework-submit --answers /tmp/ykt-hw.json --dry-run
ykt content homework-submit --answers /tmp/ykt-hw.json --json > /tmp/ykt-hw-result.json
ykt content discussion-reply --items /tmp/ykt-discussions.json --json
ykt content reading-mark --json
ykt content exam-status --exam-id <EXAM_ID> --json
# 考试：先向用户确认，再开卷（开卷即计时）；已交卷的不会重开
ykt content exam-start <EXAM_ID> --json > /tmp/ykt-exam.json
ykt content exam-submit <EXAM_ID> --answers /tmp/ykt-exam-answers.json --json
ykt content exam-status --exam-id <EXAM_ID> --json   # 交卷后回查
```

导出后按类型分别处理（见第四节）：`homework[]` 答未交的题、`discussions[]` 回未回复的帖、`readings[]` 标记未完成阅读、`exams[]` 看状态后决定是否开卷。`unpublished` 的考试直接跳过。

## 三、命令速查

| 目的 | 命令 |
| --- | --- |
| 总览 / 实时观看 | `ykt status`、`ykt live` |
| 最近日志 | `ykt logs -n 50` |
| 课程列表 / 章节明细 | `ykt courses`、`ykt leaves <course_id>` |
| 同步 / 勾选网络课 / 刷新进度 | `ykt sync`、`ykt enable-network`、`ykt refresh` |
| 全部开始 / 暂停 | `ykt start`、`ykt stop` |
| 单门课 | `ykt course <id> start\|pause\|enable\|disable\|refresh` |
| 单个章节 | `ykt leaf <leaf_id> retry\|skip\|reset` |
| 查看 / 修改参数 | `ykt settings`、`ykt settings --set KEY=VALUE` |
| 立即汇报 | `ykt report` |
| 登录 / 校验登录态 | `ykt login [--cookie ...] [--no-wait]`、`ykt auth-check` |
| 接口诊断 / 自检 | `ykt probe`、`ykt doctor` |
| 配置服务地址与口令 | `ykt config --url http://<host>:<port> --token <口令>` |

内容命令（全部支持 `--json`；`ykt --help` 与 `ykt content <子命令> --help` 可查参数）：

| 目的 | 命令 |
| --- | --- |
| 导出完整内容（默认只打印汇总并提示用 `--out` 或 `--json`） | `ykt content export --out /tmp/content.json` |
| 只要汇总 | `ykt content export --summary-only`、`ykt content overview` |
| 缩小导出范围 | `ykt content export --types homework,discussion,reading,exam --course-id <N> --out ...` |
| 跳过考试状态探测 / 附带平台原始字段 | `ykt content export --no-probe-exams ...`、`ykt content export --raw ...` |
| 作业提交 / 只校验格式 | `ykt content homework-submit --answers <FILE\|JSON\|-> [--dry-run]` |
| 讨论回复 | `ykt content discussion-reply --items <FILE\|JSON\|->` |
| 推荐阅读标记完成（默认全部未完成） | `ykt content reading-mark [--leaf-pks 1,2]` |
| 考试列表与状态 / 单场状态 | `ykt content exam-status [--exam-id <EXAM_ID>]` |
| 开卷取题（已交卷不会重开） | `ykt content exam-start <EXAM_ID>` |
| 交卷（内部作答→交卷→回查） | `ykt content exam-submit <EXAM_ID> --answers <FILE\|JSON\|->` |

字段、状态码与返回样例见 [references/content-api.md](references/content-api.md)；排障细节见 [references/troubleshooting.md](references/troubleshooting.md)。

## 四、非视频内容全流程

内容工具只覆盖**已勾选（enabled）的网络课程**中的非视频章节（作业/讨论/阅读/考试）。导出里没有某门课：先 `ykt sync`，再 `ykt course <id> enable`。

导出 JSON 顶层：`{"generated_at", "summary", "homework", "discussions", "readings", "exams"}`。`summary` 是四类内容的完成度汇总（`homework` 含 `problems/submitted/remaining/leaves/score/max_score/unfinished_leaves`，`discussions` 含 `replied/leaves/unreplied`，`readings` 含 `finished/leaves/unfinished`，`exams` 含 `submitted/leaves/not_submitted/unpublished/error`，另有 `courses[]` 与 `errors[]`）。各项字段见 [references/content-api.md](references/content-api.md)。

### 4.1 作业

- 看 `homework[].problems[]`：`problem_id`、`type`、`body`（已解码明文）、`options[{key,text}]`、`user{submitted,my_count,is_right,my_score}`。只做 `user.submitted == false` 的题（平台 `my_count > 0` 即已提交）。
- 答案文件是 `{problem_id: 答案}`：

| 题型 | 写法 |
| --- | --- |
| 单选题 | `"A"` |
| 多选题 | `["A","B"]`，或 `"AB"` / `"A,B"` |
| 判断题 | `"true"` / `"false"`（也接受 `true`/`false`、`"正确"`/`"错误"`） |

```json
{ "36309475": "A", "36309476": ["A", "B"], "36309477": "正确" }
```

- 只支持判断、单选、多选；其他题型返回 `invalid`（见 `error`），无法自动提交。
- 流程：
  1. 读题作答：答案键必须来自 `options[].key`；没把握的题如实标注不确定，不要编造。
  2. 先 `--dry-run`：只校验格式与状态、不提交；通过的新题 `status` 为 `dry_run` 并给出归一化后的 `answer`，其余仍为 `already` / `invalid` / `missing`。先修掉 `invalid` / `missing`。
  3. 正式提交，每批 ≤ 40 题（约 18 次/61 秒的滚动限速，超限会自动等待重试）。不要并发提交。
  4. 用 `--json` 保存回执，逐题看 `results[problem_id].status`：`ok` 的看 `is_right` / `my_score`；`already` 是此前已交，不重复提交；`error` 可稍后只重提这些题；`ok` / `already` 永不重提。不要绕过 `my_count` 直接调平台。

### 4.2 讨论

- 看 `discussions[]` 中 `replied == false` 的条目：`leaf_pk`、`title`、`topic_text`、`prompt`。
- 回复要切题、自然、不灌水；`text` 1–2000 字。文件格式：`[{"leaf_pk": 54, "text": "回复内容"}]`（也接受 `{"items": [...]}`）。
- `ykt content discussion-reply --items /tmp/items.json --json`：已回复的自动返回 `already`；`invalid` 按 `error` 修正；`error` 可重试。完成态以带 `xtbz: ykt` + `classroom-id` 头的平台 `student/comment/status`（导出里的 `replied` / `finished`）为准；话题里的 `user_comment_num` 恒为 0，不能用来判断是否回复过。同一账号有 cloud / ykt 两个身份，不带 ykt 头发出的评论会记到云身份下、不计学习进度（`reply_discussions` 已内置该头）。

### 4.3 推荐阅读

- 看 `readings[]` 中 `finished == false` 的条目（`leaf_pk`、`title`）。
- `ykt content reading-mark` 默认把**全部未完成**阅读标记完成；只处理指定项用 `--leaf-pks 1,2`（`readings[].leaf_pk`）。幂等，已完成的返回 `already`。也可以直接 `ykt content reading-mark --json`。

### 4.4 考试

- 看 `exams[]`：`exam_id`（等于 `leaf_type_id`）、`title`、`status`、`grade` 等。`status` ∈ `submitted`（已交卷）/ `not_submitted`（未交）/ `unpublished`（未发布）/ `error`。
- `unpublished` 是未开放的考试（如未发布的模拟考），**属正常，直接跳过**，不要反复重试。
- `ykt content exam-start <EXAM_ID> --json`：开卷并返回 `questions[]`（`problem_id`、`index`、`type`、`score`、`body`、`options[{key,text}]`），`body` 为解码后的纯文本。题目或选项可能含图片，纯文本里看不到图；依赖图片才能作答的题要如实说明。已交卷不会重开；`in_progress` 时重复调用返回本地缓存的题目。
- 答案格式同作业（`{problem_id: 答案}`）。**必须答全**：缺题、格式错、或带了不属于本卷的 `problem_id` 都会返回 `status: "invalid"`，且不会提交任何内容（`missing` / `invalid` / `unknown` 列出问题）。
- 交卷前先 `ykt content exam-status --exam-id <EXAM_ID> --json` 确认仍是 `not_submitted`，再执行 `ykt content exam-submit <EXAM_ID> --answers ... --json`。内部流程：逐题 `answer_problem`（每批 10 题）→ `submit_paper` → 回查 cover。
- 回执：`status: "submitted"` 成功（带 `submitted_count`、`grade` 等）；`already_submitted` 不重复交；`failed` 时先 `exam-status` 复核——若已交卷即完成，若仍未交卷可重新 `exam-submit`。
- 交卷后 `ykt content exam-status --exam-id <EXAM_ID> --json` 回查。`grade` 只在平台公布成绩（开放 `show_score`）后有值；未公布时为 `null`，**不要谎报成绩**。逐题结果见 `results_summary` / `problem_results`（本地有考试会话/已交卷时）。
- 未开卷直接 `exam-submit` 会报「尚未开卷或缺少本地试题缓存：请先调用 exam start」——先 `exam-start`。

## 五、纪律与边界

1. **登录必须用户本人**：二维码由用户用微信扫；不打印、不提交 token / Cookie / 访问口令 / sessionid，不向公开渠道发 sessionid。
2. **视频倍速与并发不擅自调高**：默认 `1.0x` + `2` 路并行是保守值；用户没有明确要求就不要改 `engine.speed` / `engine.max_parallel_videos`，调高会显著增加风控和失败。用户明确要求加速时，`engine.speed` 必须与 `engine.heartbeat_tick` 成对调整（见 references/autopilot.md 第 4 节），持续观察非 `cp` 异常，完成后恢复原值。
3. **改动前先看状态**：任何 start / stop / 参数调整前先 `ykt status` 说明现状与影响；只通过 CLI / MCP 操作，不修改线上部署（除非用户明确要求）。
4. **作业每题一次机会**：提交前自查答案；不确定的题如实标注不确定，不编造；先 `--dry-run`、分批 ≤ 40 题；提交后用 `--json` 留档并按 `is_right` / `my_score` 核对；`error` 可重试，`already` / `ok` 不重复提交，不要绕过 `my_count` 直调平台。
5. **考试**：开卷即计时，**开考前先向用户确认**；尤其用户本人要亲自考时不要代考——本技能仅用于用户授权下的学习辅助/能力测试；`exam-start` 后答案必须答全；交卷前用 `exam-status` 确认未交卷；成绩未公布不谎报；`unpublished` 跳过。
6. **讨论与阅读**：讨论回复切题、自然、不灌水；推荐阅读可直接 `reading-mark`。
7. **限速**：内容接口约 20 次/分钟（作业 18 次/61 秒）；重试交给工具自带的等待逻辑，不要并发狂刷。
8. **401 / 登录失效**：CLI 把所有 401 都显示成「访问口令不正确或未提供」，别只看字面。`ykt login` 重新扫码，等用户确认后 `ykt auth-check`；若 `ykt status` 本身也报 401 则是访问口令问题（`ykt config --token <口令>` 或 `--token`）。
9. **`ykt content` 失败先看状态**：先 `ykt status` / `ykt auth-check`，再看 400 / 5xx 错误里的 `detail`（参数或前置条件、平台调用失败原因）；平台疑似改版用 `ykt probe` 诊断。

## 六、常见问题排障

| 现象 | 判断与处置 |
| --- | --- |
| `ykt doctor` 的「服务连通」显示 `失败：...` | 看冒号后的原因：连不上→用户本机 `ykt serve`；地址或口令错→`ykt config --url ... --token ...` |
| `ykt status` 显示未登录 / `ykt auth-check` 显示「登录已失效，请重新扫码」 | 让用户本人扫码：`ykt login`，把二维码图片路径或看板地址发给用户；确认后 `ykt auth-check`。不要反复 `login` |
| `live` 长期为空但引擎在跑 | 可能没有已勾选课程：`ykt courses` 看「已勾选」，必要时 `ykt enable-network` 后 `ykt start` |
| 进度长时间不动 / 日志有「风控自适应」 | 助手已自动降速退避，属正常；频繁出现可把 `engine.speed` 调回 1.0 |
| 日志「连续异常已放弃」/ 视频失败 | `ykt leaves <id>` 看章节类型；`ykt leaf <leaf_id> retry`（必要时 `skip` / `reset`），或 `ykt refresh` 回填进度后再判断 |
| `ykt content` 报 401 | 先 `ykt status`：它也报 401→访问口令问题（`--token` 或 `ykt config --token <口令>`）；status 正常→`ykt auth-check`，显示失效就 `ykt login` 重新扫码 |
| `ykt content` 报 400 / 5xx | 读错误里的 `detail`：400 多为参数或前置条件（未开卷、answers 为空、题型不支持）；5xx 是平台调用失败，可稍后重试并用 `ykt probe` 诊断 |
| 导出慢或超时 | 导出会逐章探测（含考试状态）：用 `--course-id` / `--types` 缩小范围，或 `--no-probe-exams` 跳过考试探测；`--timeout` 当前只是保留参数、不会真正放宽客户端等待（详见 references/troubleshooting.md） |
| 考试 `unpublished` | 未发布，正常，跳过 |
| 成绩 `grade` 为 `null` | 成绩未公布，等教师开放 `show_score` |
| 作业 `invalid` / `missing` | `invalid` 看 `error`（选项键或题型不支持）；`missing` 表示 `problem_id` 不在当前作业中，重新 export 核对 |
| 作业 `error` 或提示限速 | 稍后只重提 `error` 的题；工具会自动等待重试，不要并发 |

更多排障见 [references/troubleshooting.md](references/troubleshooting.md)。

## 七、MCP 工具与安装

MCP 服务（stdio）与 CLI 能力等价，工具名都以 `ykt_` 开头：

- 状态与视频：`ykt_status`、`ykt_live`、`ykt_list_courses`、`ykt_list_leaves`、`ykt_get_logs`、`ykt_sync_courses`、`ykt_enable_network_courses`、`ykt_start`、`ykt_stop`、`ykt_course_action`、`ykt_leaf_action`、`ykt_refresh_progress`、`ykt_progress_report`、`ykt_get_settings`、`ykt_update_settings`、`ykt_login_status`、`ykt_login_qr`、`ykt_login_with_cookie`。
- 内容：`ykt_content_overview()`、`ykt_content_export(summary_only=False, course_id=None, types="", raw=False, save_path="")`、`ykt_content_homework_submit(answers, dry_run=False)`、`ykt_content_discussion_reply(items)`、`ykt_content_reading_mark(leaf_pks="")`、`ykt_content_exam_status(exam_id="")`、`ykt_content_exam_start(exam_id)`、`ykt_content_exam_submit(exam_id, answers)`。
- 兜底：`ykt_cli(command)` 执行 `ykt` 子命令（出于安全不执行 `setup` / `serve` / `login`；单次 180 秒超时，耗时操作请用专用内容工具）。

MCP 使用要点：

- `ykt_content_export` 默认把完整结果保存到 `~/.ykt-helper/content-export.json`（或 `save_path`），返回 `{"saved", "generated_at", "summary", "top_keys"}`；用读文件工具读 `saved`。`summary_only=True` 直接返回汇总 JSON、不落盘。
- `answers` / `items` 是 JSON 字符串或 JSON 文件路径；`ykt_content_homework_submit` 的 `answers` 请传纯净的 `{problem_id: answer}`（CLI 额外接受 `{"answers": {...}}`，MCP 作业工具不拆包）；`ykt_content_reading_mark` 的 `leaf_pks` 是逗号分隔字符串（空 = 全部）。
- 工具返回 JSON 文本（作业提交前面多一行人类摘要）；错误以 `调用失败：...` 文本返回。MCP 工具不可用时直接用 `ykt` 命令行。

一键把 MCP 与技能装到本机 Agent：

```bash
ykt setup --client all --url http://<host>:<port> --token <口令>
# 或指定客户端：--client codex claude workbuddy；可选 --mcp-only / --skill-only / --skip-config
```

安装会把 `skills/ykt-helper/`（含本文件、`references/` 与 `scripts/`）软链或复制到客户端的技能目录，因此其他 Agent 无需本仓库的虚拟环境也能直接运行 Autopilot 脚本。验证：`codex mcp list` 应看到 `ykt`；`ykt doctor` 应显示服务连通；`python3 ~/.codex/skills/ykt-helper/scripts/ykt_autopilot.py --help` 应正常显示子命令（Claude/WorkBuddy 路径相应替换）。
