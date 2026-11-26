# 轮椅访客接驳车引路 API

用 FastAPI 实现的逐步引路服务：提交无障碍通道图、起点、出口接驳点和剩余分钟数后，服务会寻找一条**在至多一台电梯停运时仍保证准时到达**的路线；在所有满足保证的路线中，无停运时的用时最短。

并提供**电梯检修复运签认**流程：值班员在 `/docs` 按馆号和梯号开试乘单，凭引路会话号和历史记录编号补录试乘，测齐必测组合后才能签认；引路中成功报停会立即作废相关试乘并撤回复运状态。

## 启动

### Docker Compose

```bash
docker compose up --build
```

打开：

- Swagger UI：<http://localhost:8000/docs>
- ReDoc：<http://localhost:8000/redoc>
- 健康检查：<http://localhost:8000/health>

### 本地运行

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

运行测试：

```bash
pip install -r requirements-dev.txt
pytest -q

# 打印“最快路线来不及绕行”和“同梯分段搭乘”两个场景
python scripts/demo_scenarios.py

# 检修试乘端到端核对（报停后补录旧试乘、签认与报停并发）
python scripts/verify_maintenance.py
# 也可针对 Compose 启动的真实服务：
python scripts/verify_maintenance.py --base-url http://localhost:8000
```

## 在 `/docs` 中提交图

调用 `POST /api/guidance/plan`。主要字段：

| 字段 | 说明 |
| --- | --- |
| `points` | 点位 ID 列表，可省略；服务会从路段和起终点汇总。去重后最多 40 个点位。 |
| `segments` | 路段列表。 |
| `start_point` | 起点。 |
| `destination_point` | 出口接驳点。 |
| `available_minutes` | 距离发车还剩的分钟数。 |

每个路段：

| 字段 | 说明 |
| --- | --- |
| `segment_id` | 可选路段编号；不填自动生成。 |
| `from_point` / `to_point` | 通行方向的起点和终点；JSON 输出中别名为 `from` / `to`。 |
| `direction` | `one_way`（仅 from→to）或 `two_way`（双向同用时）；也接受 `forward`、`both`、`单向`、`双向` 等常见写法。 |
| `minutes` | 正整数通行/乘梯分钟数。 |
| `elevator_id` | 普通通道留空；乘梯路段填写梯号，如 `"1"`。同一个梯号可出现在多个分段，连接多个楼层。 |

图中最多识别 8 个不同的非空 `elevator_id`。

示例请求见 [`examples/`](examples)。

## 引路操作

规划成功后会返回 `session_id` 和第一步。随后：

1. `POST /api/sessions/{session_id}/confirm`  
   确认走完当前展示的路段，扣除该段分钟数并移动到下一点。请求体可传 `{"edge_uid": "..."}` 防止旧页面重复提交。

2. `POST /api/sessions/{session_id}/outage`  
   仅当下一步是**尚未乘坐过**的电梯、且当前就在该梯口准备搭乘时调用。可以传 `{}`，也可传 `{"elevator_id": "1"}` 或当前 `edge_uid`。

3. `GET /api/sessions/{session_id}`  
   随时查看当前位置、下一段和剩余分钟数。

每一步的 `step` 都包含：

- `current_point`
- `next_segment`
- `remaining_minutes`
- `can_confirm_completion`
- `can_report_outage`
- 中文操作提示

命令行提交示例：

```bash
curl -sS http://localhost:8000/api/guidance/plan \
  -H 'Content-Type: application/json' \
  --data @examples/03-same-elevator-segmented.json
```

引路请求可填可选字段 `building_id`（馆号，兼容 `building`、`hall_id` 等别名）。只有填写馆号的会话，其乘梯确认才能用于该馆同梯的试乘补录；会话中的报停也只联动同馆同梯的试乘单。

## 检修试乘与复运签认

电梯检修后，值班员按馆号、梯号开单并核对各段试乘，测齐才能签认复运。所有接口都在 Swagger（`/docs`）的 `maintenance` 分组下。

### 开单（每馆每梯一张）

`POST /api/maintenance/tickets`，请求体给出馆号、梯号和必测的上梯点/下梯点/方向组合：

```json
{
  "building_id": "A",
  "elevator_id": "1",
  "required_rides": [
    {"from": "l1-lobby", "to": "l2-hall", "direction": "up"},
    {"from": "l2-hall", "to": "l3-hall", "direction": "up"},
    {"from": "l3-hall", "to": "l2-hall", "direction": "down"}
  ]
}
```

方向接受 `up`/`down` 及中文 `上行`/`下行`；同馆同梯重复开单返回 `409 TICKET_ALREADY_EXISTS`。响应包含每个必测组合的覆盖情况和 `missing_rides` 缺测列表。

### 补录试乘

试乘人在引路中照常 `confirm` 走完乘梯段。每条历史记录都有稳定的 `number`（历史记录编号）和全局 `sequence`。值班员凭**会话号 + 历史记录编号**补录：

`POST /api/maintenance/tickets/{ticket_id}/backfill`

```json
{"session_id": "…", "history_number": 2}
```

只在以下条件全部满足时才登记为有效试乘，否则返回 409/404 并带中文错误码：

| 条件 | 不满足时的错误码 |
| --- | --- |
| 会话与历史记录存在 | `SESSION_NOT_FOUND` / `HISTORY_RECORD_NOT_FOUND` |
| 该历史记录是乘梯路段确认（非步行、非规划事件） | `HISTORY_RECORD_NOT_ELEVATOR_RIDE` |
| 同馆（会话 `building_id` 与试乘单一致） | `BUILDING_MISMATCH` |
| 同梯（记录的 `elevator_id` 与试乘单一致） | `ELEVATOR_MISMATCH` |
| 方向相符，且上/下梯点属于必测组合 | `RIDE_DIRECTION_MISMATCH` / `RIDE_NOT_REQUIRED` |
| 在开单之后确认 | `RIDE_BEFORE_TICKET` |
| 确认之后该梯没有被成功上报停运 | `RIDE_INVALIDATED_BY_OUTAGE`（事后补录同样无效） |
| 同一条历史记录未重复补录 | `RECORD_ALREADY_BACKFILLED` |

乘梯方向由点位 ID 中的楼层标记推断（如 `l1-lobby → l2-hall` 为 `up`，反向为 `down`）。

### 查缺测、签认、报停撤回

- `GET /api/maintenance/tickets`：全部试乘单摘要；`GET /api/maintenance/tickets/{id}`：明细（每条试乘的 `valid` 与 `invalid_reason`）。
- `GET /api/maintenance/tickets/{id}/missing`：缺测项，即 `missing_rides`。
- `POST /api/maintenance/tickets/{id}/sign-off`：提交签认。服务按**当时的有效试乘**判断，任一必测组合缺少有效试乘即返回 `409 MISSING_REQUIRED_RIDES`（响应中附缺测组合）；测齐则签认，状态变为 `signed_off`，并快照本次所用试乘编号和会话号。
- 引路中对同馆同梯**成功上报停运**后（`POST /api/sessions/{session_id}/outage`，且会话带对应馆号）：
  - 报停前确认的试乘**全部失效**，后来补录也返回 `RIDE_INVALIDATED_BY_OUTAGE`；
  - 复运状态立即撤回，试乘单变为 `withdrawn`，不能再补录或签认（需重新开单、重新试乘）；
  - 当次签认的快照（`sign_off` 字段，含所用试乘）仍可查询。
- 会话未填馆号时，报停只影响引路本身，不联动任何试乘单。

### 并发与一致性

补录、签认、报停与引路状态变更共用同一把进程内锁（可重入），全程串行化。因此“签认”和“报停”并发时只可能出现两种一致结果：签认先落库则随后被报停撤回（快照保留）；报停先落库则签认被拒。不存在“已报停却仍处于复运签认状态”的中间态。

## 停运规则如何落地

- 规划状态为 `(当前点位, 已成功乘坐电梯集合)`。
- 第一次准备搭乘电梯 `E` 时，只有当：

  ```text
  已用分钟 + 从该梯口避开 E 的所有路段到接驳点的最短分钟 <= 可用分钟
  ```

  才允许选择该乘梯段。
- 同一台梯的后续分段会进入“已乘坐”集合；状态全程不变，因此不能再报告该梯停运，也不需要重复预留绕行。
- 报告停运时：
  - 访客留在当前 `from_point`；
  - 不扣除该电梯路段的 `minutes`；
  - 用当前剩余时间重新计算并切换为排除该 `elevator_id` 全部路段的最短路线。
- 一旦报告了一台梯停运，即使用完“一程至多一台梯停运”的条件，后续按其他电梯均可用处理。
- 如果不存在保证方案，接口返回 `guaranteed=false`、中文原因和 `session_id=null`，不会创建引路会话。

复杂度：点位 `V ≤ 40`、电梯 `K ≤ 8`，增强状态最多 `V·2^K = 10240` 个；每台梯预先做一次反向 Dijkstra 求到接驳点的避开距离。

## 已验证场景

自动化测试位于 `tests/test_guidance_api.py`，覆盖：

1. **最快路线来不及绕行**：5 分钟最快路线使用 1 号梯；梯口已用 2 分钟，但避开 1 号梯需 12 分钟。预算 8 分钟时返回 `NO_GUARANTEED_ROUTE` 且不创建会话；预算 10 分钟时改选 9 分钟无电梯安全路线。
2. **同梯分段搭乘**：1 号梯连续两个乘梯分段。第一次乘坐后，第二步的 `can_report_outage=false`；强行调用 outage 返回 `409 ELEVATOR_ALREADY_USED`，位置和剩余分钟不变；随后可继续第二个分段并到达。
3. **首次搭乘前停运**：报告后位置不变、乘梯分钟不扣，剩余 8 分钟全部用于 8 分钟绕行，最终准时到达。
4. 40 点位/8 电梯上限校验、未知会话 404、`/docs` 和 `/health` 可访问。
5. **检修试乘签认**（`tests/test_maintenance.py`）：开单与重复开单、必测组合校验、开单前试乘拒收、异馆/异梯/非乘梯记录拒收、方向不符与非必测组合拒收、重复补录拒收、缺测时签认被拒、测齐后签认并快照所用试乘、报停后旧试乘全部失效且事后补录无效、签认后报停立即撤回但快照可查、无馆号会话不联动试乘单，以及 50 轮签认/报停并发只产生一致终态。

> 说明：会话与试乘单保存在单进程内存中，Compose 默认只启动一个 Uvicorn 进程；服务重启后会话和试乘单需要重新建立。所有状态变更共享进程内全局序号（`app/state.py`）与同一把锁，用于判定开单/确认/报停的先后顺序。
