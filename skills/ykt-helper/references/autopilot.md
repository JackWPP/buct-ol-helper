# Agent Autopilot：把一门网课从当前状态推进到 100%

这份参考把 `scripts/ykt_autopilot.py` 的命令组合成一套可复用的 Agent 工作流。脚本只依赖 Python 3.10+ 标准库；通过 `ykt setup` 复制或软链 `skills/ykt-helper/` 后，其他 Agent 可直接调用，不需要本仓库的虚拟环境。

## 1. 组成与约定

```text
<skill_dir>/
├── SKILL.md
├── references/autopilot.md
└── scripts/
    ├── autopilot_core.py   # HTTP、答案归一化、任务拆分、校验
    └── ykt_autopilot.py    # 命令入口
```

调用方式：

```bash
python3 "<skill_dir>/scripts/ykt_autopilot.py" --help
```

服务地址与访问口令沿用 `ykt` CLI 的优先级：`--url/--token` > `YKT_URL/YKT_TOKEN` > `~/.ykt-helper/config.json` > `http://127.0.0.1:8765`。不要把访问口令、Cookie、`sessionid` 或二维码 key 写入对话、仓库或公开日志。

脚本退出码：

| 退出码 | 含义 |
| ---: | --- |
| 0 | 本命令目标完成 |
| 1 | 校验/业务失败，或最终 `verify` 仍有未完成项 |
| 2 | 二维码已过期/错误，或 `watch` 发现登录已过期 |
| 3 | `qr-poll` / `watch` 等待超时 |
| 4 | `ServiceError`：服务不可达、访问口令错误或 HTTP 错误 |

所有运行产物放在独立 `--workdir`（示例 `/tmp/ykt-run` 或项目内已忽略的目录）：

```text
<workdir>/
├── content-export.json          # ykt /api/content/export 原始导出
├── manifest.json                # 作业分片、讨论组、阅读、考试索引
├── tasks/                       # 给答题 Agent 的只读题面
├── answers/{homework,discussions,exams}/
├── notes/                       # 低置信题与依据
├── normalized/                  # 校验并归一化后的答案
├── state/                       # 作业逐分片幂等状态
├── receipts/                    # 平台调用回执
└── snapshots/                   # 进度/内容/考试/最终核验快照
```

**不要把 workdir 或二维码图片提交进仓库**；其中包含课程题面、作答和个人学习记录。

## 2. 推荐的整体编排

监督 Agent 负责：先看现状、启动视频、按类型产出内容任务、校验后慢速提交、持续监控平台异常与登录态、最后刷新并核验。

答题子 Agent 只读自己的 `tasks/*.json`，写 `answers/**.json` 与 `notes/*.md`；不要给子 Agent 平台会话或提交权限。这样可并行解决几百道题，同时由监督 Agent 串行、幂等地写平台。

```text
0. ykt doctor / ykt status / ykt auth-check
1. 视频：确认启用网络课 → start → live 确认在走
2. 内容：autopilot prepare → 子 Agent 分片作答 → validate
3. 提交：homework → discussions → readings → exam（逐类回查）
4. 异步等待：autopilot watch（后台运行，登录过期立即报 2）
5. 结束：autopilot verify --refresh；检查 RESULT: ALL_DONE
```

## 3. 预检与登录恢复

```bash
ykt doctor
ykt status --json
ykt auth-check
```

登录过期时 CLI 可能只显示 401；必须结合 `ykt auth-check` 与 `ykt status` 判断是访问口令错还是平台会话过期。平台会话可能在使用十余小时后过期，实例会自动暂停并保存每个视频位置，重新登录成功后会自动恢复引擎，不需要重新手工续播。

二维码流程（二维码必须由**用户本人微信**扫码确认，Agent 不能代替）：

```bash
# 1) 生成新二维码；返回 qr_path，不打印 key
python3 "<skill_dir>/scripts/ykt_autopilot.py" qr-create --workdir "$RUN"

# 2) 把 qr_path 图片给用户，然后在后台轮询（默认 290 秒）
python3 "<skill_dir>/scripts/ykt_autopilot.py" qr-poll --workdir "$RUN" --timeout 290

# 3) confirmed 后验证；exit 0 才算恢复
ykt auth-check
ykt status --json
```

要点：

- 一次只保留一个最新二维码；旧码过期或轮询超时后先 `qr-create` 再 `qr-poll`，避免多个轮询争抢 `qr-key.txt`。
- `qr-poll` 输出状态变化：`waiting → scanned → confirmed`；用户扫码后还要在手机上点确认，看到 `confirmed` 才结束。
- 每次二维码约 300 秒有效；若没扫，重新生成并在回复里附上新的 `qr_path` 图片，不要把旧图片路径当新码。
- 轮询可放后台；在等待期间继续处理不依赖平台的校验/笔记工作。
- 二维码确认成功后，实例应自动 `engine running=true` 并从保存位置续看。若未自动恢复，先 `ykt status`，确认登录有效后再 `ykt start`。
- 绝不输出 `qr-key.txt`、Cookie、sessionid、数据库会话字段或完整 `content_state.json`。

## 4. 视频托管与节奏

先确认网络课程及在播状态：

```bash
ykt sync
ykt enable-network
ykt start
ykt live
```

`sync` 是异步的，通常等 30–60 秒再看 `ykt status`。若平台登录刚过期，`sync`/`refresh` 会失败，先恢复登录。`ykt leaves <course_id>` 可查看每门课的叶子状态；失败章节用 `ykt leaf <leaf_id> retry`，非视频章节不要 retry。

### 节奏调整（只有用户明确要求加速或已授权时）

默认 1.0x、2 路并行最稳。若用户明确要求尽快完成，可在监控下调整，但必须理解下列实测机制：

1. `engine.max_parallel_videos` 只在不同课程之间并行；同一门课一次只播放一个视频。它的有效上限是**未完成课程数**。例如剩 4 门课时从 2 提到 4 能立刻增加吞吐；只剩 1 门时调多大都不会并发该课的视频。
2. `engine.speed` 与 `engine.heartbeat_tick` 必须成对调整。平台会检查相邻心跳位置差 `cp`，差值过大返回 `Partial data anomaly / cp 10 seconds longer`。经验安全关系：`heartbeat_tick × speed ≲ 6`，并让 `heartbeat_tick ≥ 2.0`。例如：
   - 1.5x / 5.0s（已有实例常见基线）
   - 2.0x / 2.5s
   - 2.5x / 2.0s
   - 3.0x / 2.0s（本次实测可运行，但高于 README 推荐的 2.0x，不应作为默认）
3. `settings` 的倍速在**新启用的 worker** 上生效，正在看的视频保持旧速度直到结束；`heartbeat_tick` 在每次 worker 循环启动时读取。因此改完后 `ykt live` 可能短暂仍显示旧速度。
4. 修改命令（CLI 支持重复 `--set`）：

```bash
ykt settings --set engine.speed=2.0 --set engine.heartbeat_tick=2.5 --set engine.max_parallel_videos=4
```

5. 必须观察 `ykt logs` / `ykt live` / `autopilot snapshot`：
   - 只出现 `cp N seconds longer`：通常是位置对齐，不代表风控。未知时长的新视频第一拍经常出现一次，进度接口补全 `video_length` 后自动继续。
   - 出现不含 `cp ... longer` 的 `Partial data anomaly`、其它平台异常提示、`心跳被平台判定异常`：立刻降回保守参数（至少 1.5x + 4–5 秒心跳、必要时 1.0x），观察冷却，不要继续加码。
   - 某视频多次 `cp` 失败会被放弃；可用 `ykt leaf <id> retry`。不要绕过工具直接发心跳或改数据库伪造进度。
6. 全部完成后恢复原参数，避免给下一次使用留下高风险设置：

```bash
ykt settings --set engine.speed=1.5 --set engine.heartbeat_tick=5.0 --set engine.max_parallel_videos=2
```

7. 登录过期或平台维护期间可能数小时没有新请求；重新登录后会自动续跑，已保存的播放位置不丢。`watch` 退出码 2 表示需要重新扫码，不要误判为视频失败。

## 5. 导出内容并拆分任务

```bash
python3 "<skill_dir>/scripts/ykt_autopilot.py" prepare --workdir "$RUN"
```

可选参数：`--max-questions 180`（作业分片最大题数，不拆叶）、`--course-id N`、`--types homework,discussion,reading,exam`、`--no-probe-exams`。

`prepare` 调用 `/api/content/export`（已解码字体反爬），生成：

- `tasks/course-<pk>-hw-<n>.json`：作业分片。结构含 `homework[].problems[]`，每题 `problem_id/type/body/options[{key,text}]`。一个分片的全部题必须由同一个子 Agent 或同组协作完成。
- `tasks/course-<pk>-discussions.json`：该课全部未回复讨论，每条含 `leaf_pk/title/prompt/topic_text`。
- `manifest.json`：所有任务、答案路径、题型分布、未发布/待考考试状态。
- `content-export.json`：完整原始导出，供监督 Agent 复核；已成题（`my_count>0`）的题不会出现在未提交统计里。

注意：`summary.exams.submitted` 的分母包含 `unpublished`。判断考试是否全部处理完看 `not_submitted == []` 且 `error == []`；`unpublished` 是未发布、不计入成绩，直接跳过。

## 6. 子 Agent 作答协议

每份作业任务文件都给出完整题面。让子 Agent **只读写自己的任务/答案/notes 文件**，不读取数据库、会话或令牌，不调用平台提交。

作业答案文件是纯对象 `{problem_id: answer}`：

| 题型 | 答案写法 |
| --- | --- |
| 单选题 | 单个大写选项键，如 `"C"` |
| 多选题 | 升序、无重复的选项键数组，如 `["A","B"]`；脚本也接受 `"AB"` / `"A,B"` |
| 判断题 | 字符串 `"true"` / `"false"`（不要用布尔值或“对/错”，脚本虽兼容但统一输出字符串） |

给答题子 Agent 的提示模板：

```text
你是严谨的课程答题员，正在完成离线课程基准测试。
只读取 <TASK_FILE>，逐题作答并写入 <ANSWER_FILE>；低置信题记录到 <NOTES_FILE>。
不调用平台、不读取会话/令牌、不提交答案、不修改任务文件。
答案必须是纯 JSON 对象 {problem_id: answer}：
- 单选：单个大写选项键（必须是本题 options[].key）
- 多选：升序选项键数组，选全且不多选
- 判断：严格字符串 "true"/"false"
每题只有一次机会：认真推理，不要漏题；不确定也给出最佳答案，并在 notes 里写题号、选项、理由与置信度。
完成后用 Python 校验键集合与任务全部 problem_id 完全一致、数量正确、每个答案合法。
最终只报告路径、数量、题型分布、存疑题号与校验结果。
```

分工建议：

- 按 `course-<pk>-hw-<n>` 分片启动并发子 Agent；每片以 100–190 题为宜。把已存在的答案文件作为完成标志，不要重复委派同片。
- 讨论请单独的写手 Agent：每条 `{"leaf_pk": int, "text": "..."}`，1–2000 字（中文建议 150–450 字，英文 80–250 词）；逐条回应 `prompt`/`topic_text`，自然、具体、不要同一模板；`集中答疑帖` 写一个真实相关的提问，不写成解答。
- 每场考试单独一个子 Agent；它必须答全 `questions[]` 的所有 `problem_id`，读取 `tasks/exam-<id>.json`，写 `answers/exams/exam-<id>.json`。notes 记录低置信题与依据，但不能漏题。
- 子 Agent 数量有限时优先跑考试（有时限）和最长作业分片；讨论写手可最后补位。
- 不要要求子 Agent 搜“原题答案库”或访问平台；允许用通用知识/检索核对事实。

## 7. 校验、幂等提交与回查

监督 Agent 在每次平台写入前执行：

```bash
python3 "<skill_dir>/scripts/ykt_autopilot.py" validate --workdir "$RUN" --available
```

校验通过会写 `normalized/<part>.json`；缺失/多余/非法键立即修正，不要提交带错答案的文件。然后按顺序串行调用：

```bash
# 先验证格式与状态（不写平台）
python3 "<skill_dir>/scripts/ykt_autopilot.py" homework --workdir "$RUN" all --dry-run-only
# 正式提交：每 40 题一批，服务端自带限速；state 记录 ok/already，重跑不会重复提交
python3 "<skill_dir>/scripts/ykt_autopilot.py" homework --workdir "$RUN" all

# 讨论（文件齐全后；自动跳过平台已完成项）
python3 "<skill_dir>/scripts/ykt_autopilot.py" discussions --workdir "$RUN"

# 阅读：幂等标记全部未完成
python3 "<skill_dir>/scripts/ykt_autopilot.py" readings --workdir "$RUN"
```

考试必须满足以下顺序：

1. 只有用户明确确认后才 `start-exam <ID>`（开卷即计时；不要用测试名试探）。
2. 等答题子 Agent 写全答案 → `validate --parts exam-<ID>`。
3. 交卷；脚本会先 `precheck`（`not_submitted` 才继续），内部 `answer_problem → submit_paper → cover`，再 `postcheck` 必须为 `submitted`。

```bash
python3 "<skill_dir>/scripts/ykt_autopilot.py" start-exam 2099795 --workdir "$RUN"
python3 "<skill_dir>/scripts/ykt_autopilot.py" validate --parts exam-2099795 --workdir "$RUN"
python3 "<skill_dir>/scripts/ykt_autopilot.py" exam 2099795 --workdir "$RUN"
```

提交要点：

- 作业、讨论、阅读、考试写接口都在服务端串行化；**不要并发启动多个提交进程**。一个进程报错就停下查看 `detail`/回执，不要盲目重试整批。
- 作业状态保存在 `state/homework-<part>.json`，`ok/already` 永不重提；若某批中途 HTTP 失败，重跑同一命令只会处理尚未记录的题。回执在 `receipts/homework/`。
- 讨论 / 考试接口本身幂等：讨论以平台 `student/comment/status` 为准；考试已交卷不会重开。
- 考试 `grade` 为 `null` 表示成绩尚未公布，不是 0 分；不要编造分数。交卷后状态 `submitted`（平台 code 4）即完成。
- 跳出 `ServiceError HTTP 401`：先 `ykt auth-check`。若登录有效则是访问口令问题；平台过期则走第 3 节 QR 恢复。服务端写锁等待较久时客户端超时，不要立即并发重试，先看回执/状态。

## 8. 监控视频与处理登录过期

```bash
# 后台运行；退出码 0=全部视频完成，2=需扫码，3=超时
python3 "<skill_dir>/scripts/ykt_autopilot.py" watch --workdir "$RUN" --interval 60 --timeout 21600

# 随时查看简洁快照（会保存 overview/live/logs 到 snapshots/）
python3 "<skill_dir>/scripts/ykt_autopilot.py" snapshot --workdir "$RUN"
```

`watch` 每轮读取 `/api/system/overview`。如果未登录且还有未完成视频，会立即打印 `LOGIN_EXPIRED` 并退出 2；立刻生成/展示新二维码并轮询，扫码成功后重新启动 `watch` 或让原后台重新运行。

其他异常：

- 登录有效但 `engine.running=false`：查看日志。若只是启动前的空闲状态且仍有待办，执行 `ykt start`；若是刚重登，稍等几秒确认是否自动恢复。
- 某叶子失败：用 `ykt leaves <course_id>` 定位，`ykt leaf <leaf_id> retry`；`retry` 对非视频无效。持续失败先降速，而不是继续加并发。
- 只看到未知时长视频 `unknown_duration>0`：不是失败，平台会在首批心跳后回传 `video_length`；不要 reset 或跳过。
- 剩余课程变化时记得吞吐上限会下降；例如只剩 1 门课时，2 路并行也只能用 1 路。

## 9. 最终核验与交付

```bash
python3 "<skill_dir>/scripts/ykt_autopilot.py" verify --workdir "$RUN" --refresh
```

`verify --refresh` 会：

1. 触发服务端刷新平台视频进度并等待任务结束；
2. 读取 `/api/system/overview`：每门启用课程应为 `status=done`、`progress=100.0%`、`time_progress=100.0%`、未完成 0、剩余 0 秒；
3. 读取 `/api/content/overview`：作业 `remaining=0`、讨论 `unreplied=[]`、阅读 `unfinished=[]`、考试 `not_submitted=[]` 且 `error=[]`、`summary.errors=[]`；
4. 读取 `/api/content/exam/status` 并列出每场状态；
5. 保存 `snapshots/overview-*.json`、`content-overview-*.json`、`exam-status-*.json`，最后一行 `RESULT: ALL_DONE` 才可宣称完成。

交付给用户时报告：

- 平台回查时间、启用的网络课程数、视频 `done/total` 与总小时数、每门课 100.0%；
- 作业提交题数/份数及平台得分、讨论、阅读、考试已完成与 `unpublished` 数量；
- 平台未公布成绩时如实写“成绩未公布”，不把 `grade=null` 写成 0 分；
- 如需调参，说明改动与恢复情况；保留 `snapshots/` 和 `receipts/` 作为证据。

如果仍在等待登录或视频未跑完，明确报告当前 `done/total` 与阻塞原因（需要用户扫码），保持任务未完成状态，不要提前宣称 100%。

## 10. 最小排障表（Autopilot）

| 现象 | 原因与处理 |
| --- | --- |
| `错误：HTTP 404 {"error":"not found"}` | `--url` 指向的不是 ykt 服务或旧地址；用 `ykt doctor` 确认地址，或改 `--url`/`YKT_URL` |
| `错误：HTTP 401…` | 访问口令错或平台会话过期；`ykt auth-check` 区分 |
| `qr-poll` 一直 `waiting` 后 `expired` | 用户未扫码/未确认；`qr-create` 生成新图并展示新路径，再 `qr-poll` |
| `qr-poll` 打印 `poll_error` 后自动重试 | 网络抖动；若连续超时看服务连通与代理环境，不要打印 key |
| `validate` 报 `extra` | 答案带入了其他分片的 `problem_id`，按任务文件修正 |
| `homework` 报 `dry-run 问题 invalid` | 选项键/题型/格式问题；修正答案后重跑，已记录 `already` 不会重提 |
| `homework` 报 `error` | 限速或平台瞬时错误；稍后重跑同一分片，只处理未记录题 |
| `discussions` 报 `text 超过 2000 字` | 压缩回复；`leaf_pk` 必须来自当前任务文件 |
| `exam` 报“非预期状态” | 先 `ykt content exam-status --exam-id ID --json` 复核；`submitted` 就跳过，不要重开 |
| `verify` 报 `INCOMPLETE` | 按最后一行列出原因处理：视频未完成→继续 watch；内容未完成→查看 manifest/receipts；登录失效→QR |

