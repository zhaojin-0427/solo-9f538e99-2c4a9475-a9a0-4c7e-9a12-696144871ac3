"""End-to-end checks for maintenance sign-off, runnable against a live server.

Two scenarios requested for delivery verification:

1. 报停后补录旧试乘 — a ride confirmed before an outage report is invalidated,
   and backfilling it afterwards is rejected.
2. 签认与报停并发 — sign-off and an outage report are fired concurrently;
   the final state must be one of the two consistent orderings, never a
   signed-off-and-still-active ticket.

Usage:

    # In-process (uses FastAPI's TestClient, no server needed):
    python scripts/verify_maintenance.py

    # Against the Docker Compose server:
    python scripts/verify_maintenance.py --base-url http://localhost:8000
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def guidance_payload(building_id: str = "A") -> dict[str, Any]:
    return {
        "points": [
            "l1-lobby",
            "l2-hall",
            "l3-hall",
            "l3-exit",
            "ramp-2",
            "ramp-3",
        ],
        "building_id": building_id,
        "start_point": "l1-lobby",
        "destination_point": "l3-exit",
        "available_minutes": 30,
        "segments": [
            {
                "segment_id": "e1-l1-l2",
                "from_point": "l1-lobby",
                "to_point": "l2-hall",
                "minutes": 2,
                "direction": "two_way",
                "elevator_id": "1",
            },
            {
                "segment_id": "e1-l2-l3",
                "from_point": "l2-hall",
                "to_point": "l3-hall",
                "minutes": 2,
                "direction": "two_way",
                "elevator_id": "1",
            },
            {
                "segment_id": "walk-l3",
                "from_point": "l3-hall",
                "to_point": "l3-exit",
                "minutes": 1,
                "direction": "one_way",
            },
            {
                "segment_id": "fallback-1",
                "from_point": "l1-lobby",
                "to_point": "ramp-2",
                "minutes": 4,
                "direction": "one_way",
            },
            {
                "segment_id": "fallback-2",
                "from_point": "ramp-2",
                "to_point": "ramp-3",
                "minutes": 4,
                "direction": "one_way",
            },
            {
                "segment_id": "fallback-3",
                "from_point": "ramp-3",
                "to_point": "l3-exit",
                "minutes": 3,
                "direction": "one_way",
            },
        ],
    }


REQUIRED = [
    {"from": "l1-lobby", "to": "l2-hall", "direction": "up"},
    {"from": "l2-hall", "to": "l3-hall", "direction": "up"},
]


class CheckFailed(RuntimeError):
    pass


def expect(condition: bool, message: str, payload: Any = None) -> None:
    if not condition:
        detail = f"\n    {json.dumps(payload, ensure_ascii=False)}" if payload else ""
        raise CheckFailed(message + detail)
    print(f"  ✓ {message}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=None, help="Live server base URL.")
    parser.add_argument("--rounds", type=int, default=20, help="Concurrency rounds.")
    args = parser.parse_args()

    if args.base_url:
        import httpx

        client = httpx.Client(base_url=args.base_url, timeout=10)

        def call(method: str, path: str, json_body: Any = None) -> Any:
            response = client.request(method, path, json=json_body)
            if response.headers.get("content-type", "").startswith("application/json"):
                return response.status_code, response.json()
            return response.status_code, response.text
    else:
        from fastapi.testclient import TestClient

        from app.main import app
        from app.maintenance import TICKETS
        from app.service import SESSIONS

        SESSIONS.clear()
        TICKETS.clear()
        test_client = TestClient(app)

        def call(method: str, path: str, json_body: Any = None) -> Any:
            response = test_client.request(method, path, json=json_body)
            return response.status_code, response.json()

    def post(path: str, body: Any = None) -> Any:
        return call("POST", path, body or {})

    def get(path: str) -> Any:
        return call("GET", path)

    print("== 场景一：报停后补录旧试乘（旧试乘失效，补录被拒） ==")
    status, ticket = post(
        "/api/maintenance/tickets",
        {
            "building_id": "A",
            "elevator_id": "1",
            "required_rides": REQUIRED,
        },
    )
    expect(status == 201, "开单成功（馆 A / 梯 1，两张必测组合）", ticket)
    ticket_id = ticket["ticket_id"]

    status, plan = post("/api/guidance/plan", guidance_payload("A"))
    expect(status == 200 and plan["guaranteed"], "引路规划成功", plan)
    ride_sid = plan["session_id"]
    post(f"/api/sessions/{ride_sid}/confirm")  # l1 -> l2 up
    status, state = get(f"/api/sessions/{ride_sid}")
    first_ride = next(
        item
        for item in state["history"]
        if item["type"] == "segment_completed" and item.get("elevator_id")
    )
    expect(first_ride["direction"] == "up", "历史记录带方向（up）与馆号", first_ride)

    status, body = post(
        f"/api/maintenance/tickets/{ticket_id}/backfill",
        {"session_id": ride_sid, "history_number": first_ride["number"]},
    )
    expect(status == 200 and body["rides"][0]["valid"], "报停前补录的试乘有效", body)

    status, outage_plan = post("/api/guidance/plan", guidance_payload("A"))
    outage_sid = outage_plan["session_id"]
    status, outage = post(f"/api/sessions/{outage_sid}/outage")
    expect(status == 200, "另一个引路会话成功上报 1 号梯停运", outage)

    status, body = get(f"/api/maintenance/tickets/{ticket_id}")
    expect(
        body["status"] == "withdrawn"
        and body["outage_reported"]
        and not body["rides"][0]["valid"],
        "报停后试乘单立即撤回（withdrawn）且报停前试乘全部失效",
        body,
    )
    expect(
        body["rides"][0]["invalid_reason"] == "INVALIDATED_BY_OUTAGE",
        "失效原因为 INVALIDATED_BY_OUTAGE",
        body["rides"][0],
    )

    status, late = post(
        f"/api/maintenance/tickets/{ticket_id}/backfill",
        {"session_id": ride_sid, "history_number": first_ride["number"]},
    )
    expect(
        status == 409 and late["detail"]["code"] == "RIDE_INVALIDATED_BY_OUTAGE",
        "事后补录同一条旧试乘被拒（RIDE_INVALIDATED_BY_OUTAGE）",
        late,
    )

    status, sign = post(f"/api/maintenance/tickets/{ticket_id}/sign-off")
    expect(
        status == 409 and sign["detail"]["code"] == "TICKET_WITHDRAWN",
        "缺有效试乘且已撤回，签认被拒",
        sign,
    )

    print("\n== 场景二：签认与报停并发（状态只能是两种一致结果之一） ==")
    outcomes: dict[str, int] = {}
    for round_index in range(1, args.rounds + 1):
        status, ticket2 = post(
            "/api/maintenance/tickets",
            {
                "building_id": "A",
                "elevator_id": str(round_index + 1),
                "required_rides": REQUIRED[:1],
            },
        )
        expect(status == 201, f"第 {round_index} 轮开单", ticket2)
        tid = ticket2["ticket_id"]

        # Patch the graph payload so the session's elevator matches this ticket.
        payload = guidance_payload("A")
        for segment in payload["segments"]:
            if segment.get("elevator_id"):
                segment["elevator_id"] = str(round_index + 1)
        status, plan2 = post("/api/guidance/plan", payload)
        expect(status == 200 and plan2["guaranteed"], "并发轮次规划成功", plan2)
        rsid = plan2["session_id"]
        post(f"/api/sessions/{rsid}/confirm")
        status, state2 = get(f"/api/sessions/{rsid}")
        ride = next(
            item
            for item in state2["history"]
            if item["type"] == "segment_completed" and item.get("elevator_id")
        )
        status, _ = post(
            f"/api/maintenance/tickets/{tid}/backfill",
            {"session_id": rsid, "history_number": ride["number"]},
        )
        expect(status == 200, "并发前补录有效试乘")

        status, outage_plan2 = post("/api/guidance/plan", payload)
        osid = outage_plan2["session_id"]

        barrier = threading.Barrier(2)
        results: dict[str, Any] = {}

        def do_sign_off() -> None:
            barrier.wait()
            results["sign_off"] = post(f"/api/maintenance/tickets/{tid}/sign-off")

        def do_outage() -> None:
            barrier.wait()
            results["outage"] = post(f"/api/sessions/{osid}/outage")

        threads = [threading.Thread(target=do_sign_off), threading.Thread(target=do_outage)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        expect(results["outage"][0] == 200, "报停请求成功", results["outage"])
        status, final = get(f"/api/maintenance/tickets/{tid}")
        expect(final["status"] == "withdrawn", "最终试乘单一定是 withdrawn", final)
        expect(
            not any(item["valid"] for item in final["rides"]),
            "报停后没有任何有效试乘残留",
            final,
        )
        sign_status, sign_body = results["sign_off"]
        if sign_status == 200:
            outcomes["签认先提交、报停后撤回复运"] = (
                outcomes.get("签认先提交、报停后撤回复运", 0) + 1
            )
            expect(
                final["sign_off"] is not None
                and final["sign_off"]["used_ride_numbers"],
                "签认快照仍可查询且保留所用试乘编号",
                final,
            )
        else:
            expect(
                sign_body["detail"]["code"]
                in {"MISSING_REQUIRED_RIDES", "TICKET_WITHDRAWN"},
                "报停先提交时签认被拒",
                sign_body,
            )
            outcomes["报停先提交、签认被拒"] = (
                outcomes.get("报停先提交、签认被拒", 0) + 1
            )

    print(f"\n并发 {args.rounds} 轮结果分布：{outcomes}")
    print("\n全部检查通过。")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except CheckFailed as error:
        print(f"\n检查失败: {error}", file=sys.stderr)
        raise SystemExit(1)
