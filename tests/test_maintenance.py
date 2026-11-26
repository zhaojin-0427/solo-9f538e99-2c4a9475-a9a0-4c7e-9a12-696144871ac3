"""Tests for maintenance test-ride tickets and return-to-service sign-offs."""

from __future__ import annotations

import threading
import unittest

from fastapi.testclient import TestClient

from app.main import app
from app.maintenance import TICKETS
from app.service import SESSIONS

client = TestClient(app)


def guidance_payload(building_id: str = "A", budget: int = 30) -> dict:
    # Floors are encoded in point IDs so up/down direction is inferable.
    return {
        "points": [
            "l1-lobby",
            "l2-hall",
            "l3-hall",
            "l1-exit",
            "l3-exit",
            "ramp-2",
            "ramp-3",
        ],
        "building_id": building_id,
        "start_point": "l1-lobby",
        "destination_point": "l3-exit",
        "available_minutes": budget,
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
            # Outage fallback paths (no elevator), needed for the guarantee.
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


def required_rides() -> list[dict]:
    return [
        {"from": "l1-lobby", "to": "l2-hall", "direction": "up"},
        {"from": "l2-hall", "to": "l3-hall", "direction": "up"},
        {"from": "l3-hall", "to": "l2-hall", "direction": "down"},
    ]


def open_ticket(building_id: str = "A", elevator_id: str = "1") -> dict:
    response = client.post(
        "/api/maintenance/tickets",
        json={
            "building_id": building_id,
            "elevator_id": elevator_id,
            "required_rides": required_rides(),
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def plan_session(building_id: str = "A", budget: int = 30) -> str:
    response = client.post("/api/guidance/plan", json=guidance_payload(building_id, budget))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["guaranteed"], body
    assert body["building_id"] == building_id
    return body["session_id"]


def confirm(session_id: str) -> dict:
    response = client.post(f"/api/sessions/{session_id}/confirm", json={})
    assert response.status_code == 200, response.text
    return response.json()


def elevator_history_entries(session_id: str) -> list[dict]:
    body = client.get(f"/api/sessions/{session_id}").json()
    return [
        entry
        for entry in body["history"]
        if entry["type"] == "segment_completed" and entry.get("elevator_id")
    ]


class MaintenanceTicketTests(unittest.TestCase):
    def setUp(self) -> None:
        SESSIONS.clear()
        TICKETS.clear()

    def test_ticket_lists_required_combinations_and_starts_open(self) -> None:
        ticket = open_ticket()
        self.assertEqual(ticket["status"], "open")
        self.assertEqual(ticket["building_id"], "A")
        self.assertEqual(ticket["elevator_id"], "1")
        self.assertEqual(ticket["total_required"], 3)
        self.assertEqual(ticket["covered_required"], 0)
        self.assertEqual(len(ticket["missing_rides"]), 3)
        self.assertFalse(ticket["outage_reported"])
        self.assertIsNone(ticket["sign_off"])
        first = ticket["required_rides"][0]
        self.assertEqual(first["from"], "l1-lobby")
        self.assertEqual(first["to"], "l2-hall")
        self.assertEqual(first["direction"], "up")
        self.assertFalse(first["covered"])

        listing = client.get("/api/maintenance/tickets").json()
        self.assertEqual(len(listing), 1)
        self.assertEqual(listing[0]["ticket_id"], ticket["ticket_id"])

    def test_duplicate_ticket_for_same_hall_and_elevator_rejected(self) -> None:
        open_ticket()
        response = client.post(
            "/api/maintenance/tickets",
            json={
                "building_id": "A",
                "elevator_id": "1",
                "required_rides": required_rides()[:1],
            },
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "TICKET_ALREADY_EXISTS")

        # A different hall may still open its own ticket.
        other = open_ticket(building_id="B")
        self.assertEqual(other["building_id"], "B")

    def test_invalid_ticket_payloads_are_422(self) -> None:
        base = {
            "building_id": "A",
            "elevator_id": "1",
            "required_rides": required_rides(),
        }
        no_rides = dict(base, required_rides=[])
        self.assertEqual(
            client.post("/api/maintenance/tickets", json=no_rides).status_code, 422
        )
        duplicate = dict(
            base,
            required_rides=[
                {"from": "l1-lobby", "to": "l2-hall", "direction": "up"},
                {"from": "l1-lobby", "to": "l2-hall", "direction": "up"},
            ],
        )
        self.assertEqual(
            client.post("/api/maintenance/tickets", json=duplicate).status_code, 422
        )
        same_point = dict(
            base,
            required_rides=[
                {"from": "l1-lobby", "to": "l1-lobby", "direction": "up"}
            ],
        )
        self.assertEqual(
            client.post("/api/maintenance/tickets", json=same_point).status_code, 422
        )

    def test_unknown_ticket_is_404(self) -> None:
        response = client.get("/api/maintenance/tickets/nope")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"]["code"], "TICKET_NOT_FOUND")


class BackfillAndSignOffTests(unittest.TestCase):
    def setUp(self) -> None:
        SESSIONS.clear()
        TICKETS.clear()

    def test_happy_path_backfill_covers_combos_and_sign_off_snapshots_rides(self) -> None:
        ticket = open_ticket()
        ticket_id = ticket["ticket_id"]
        session_id = plan_session()

        # Confirm walk-free route: e1 l1->l2 (history #2), e1 l2->l3 (#3), walk (#4).
        confirm(session_id)
        confirm(session_id)
        entries = elevator_history_entries(session_id)
        first_ride, second_ride = entries[0], entries[1]
        self.assertEqual(first_ride["direction"], "up")
        self.assertEqual(first_ride["number"], 2)
        self.assertEqual(second_ride["number"], 3)

        backfill = client.post(
            f"/api/maintenance/tickets/{ticket_id}/backfill",
            json={"session_id": session_id, "history_number": first_ride["number"]},
        )
        self.assertEqual(backfill.status_code, 200, backfill.text)
        body = backfill.json()
        self.assertEqual(body["covered_required"], 1)
        self.assertEqual(len(body["missing_rides"]), 2)
        self.assertTrue(body["rides"][0]["valid"])
        self.assertIsNone(body["rides"][0]["invalid_reason"])
        combo_one = body["required_rides"][0]
        self.assertTrue(combo_one["covered"])
        self.assertEqual(combo_one["covered_by_ride_numbers"], [1])

        client.post(
            f"/api/maintenance/tickets/{ticket_id}/backfill",
            json={"session_id": session_id, "history_number": second_ride["number"]},
        )
        still_missing = client.get(
            f"/api/maintenance/tickets/{ticket_id}/missing"
        ).json()
        self.assertEqual(len(still_missing["missing_rides"]), 1)
        self.assertEqual(
            still_missing["missing_rides"][0]["from"], "l3-hall"
        )

        # Sign-off must fail while a combination is missing.
        rejected = client.post(
            f"/api/maintenance/tickets/{ticket_id}/sign-off"
        )
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(rejected.json()["detail"]["code"], "MISSING_REQUIRED_RIDES")
        self.assertEqual(
            rejected.json()["detail"]["missing"][0]["to"], "l2-hall"
        )

        # Complete the down ride in a second guidance session.
        down_session = plan_session()
        confirm(down_session)  # l1 -> l2 up
        confirm(down_session)  # l2 -> l3 up
        confirm(down_session)  # walk to exit
        # New session whose first ride is the reverse (down) traversal.
        down_payload = guidance_payload("A")
        down_payload["start_point"] = "l3-hall"
        down_payload["destination_point"] = "l1-exit"
        down_payload["segments"] = [
            segment
            for segment in down_payload["segments"]
            if segment["segment_id"] not in {"walk-l3", "fallback-1", "fallback-2", "fallback-3"}
        ] + [
            {
                "segment_id": "walk-l1",
                "from_point": "l1-lobby",
                "to_point": "l1-exit",
                "minutes": 1,
                "direction": "one_way",
            },
            {
                "segment_id": "down-fallback-1",
                "from_point": "l3-hall",
                "to_point": "ramp-3",
                "minutes": 4,
                "direction": "one_way",
            },
            {
                "segment_id": "down-fallback-2",
                "from_point": "ramp-3",
                "to_point": "ramp-2",
                "minutes": 4,
                "direction": "one_way",
            },
            {
                "segment_id": "down-fallback-3",
                "from_point": "ramp-2",
                "to_point": "l1-exit",
                "minutes": 3,
                "direction": "one_way",
            },
        ]
        plan = client.post("/api/guidance/plan", json=down_payload).json()
        self.assertTrue(plan["guaranteed"], plan)
        down_sid = plan["session_id"]
        confirm(down_sid)  # l3 -> l2 down (reverse traversal of e1-l2-l3)
        down_entries = elevator_history_entries(down_sid)
        self.assertEqual(down_entries[0]["direction"], "down")
        self.assertEqual(down_entries[0]["from_point"], "l3-hall")
        self.assertEqual(down_entries[0]["segment_id"], "e1-l2-l3")

        backfill_down = client.post(
            f"/api/maintenance/tickets/{ticket_id}/backfill",
            json={
                "session_id": down_sid,
                "history_number": down_entries[0]["number"],
            },
        )
        self.assertEqual(backfill_down.status_code, 200, backfill_down.text)
        self.assertEqual(backfill_down.json()["covered_required"], 3)
        self.assertEqual(backfill_down.json()["missing_rides"], [])

        signed = client.post(
            f"/api/maintenance/tickets/{ticket_id}/sign-off"
        )
        self.assertEqual(signed.status_code, 200, signed.text)
        final = signed.json()
        self.assertEqual(final["status"], "signed_off")
        self.assertIsNotNone(final["sign_off"])
        self.assertEqual(sorted(final["sign_off"]["used_ride_numbers"]), [1, 2, 3])
        self.assertIn(session_id, final["sign_off"]["used_session_ids"])
        self.assertIn(down_sid, final["sign_off"]["used_session_ids"])

        # No further backfill or repeated sign-off after sign-off.
        repeat = client.post(
            f"/api/maintenance/tickets/{ticket_id}/sign-off"
        )
        self.assertEqual(repeat.status_code, 409)
        self.assertEqual(repeat.json()["detail"]["code"], "TICKET_ALREADY_SIGNED_OFF")

    def test_ride_before_ticket_is_rejected(self) -> None:
        session_id = plan_session()
        confirm(session_id)
        entry = elevator_history_entries(session_id)[0]

        ticket = open_ticket()  # opened AFTER the ride
        response = client.post(
            f"/api/maintenance/tickets/{ticket['ticket_id']}/backfill",
            json={"session_id": session_id, "history_number": entry["number"]},
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "RIDE_BEFORE_TICKET")
        self.assertEqual(client.get(
            f"/api/maintenance/tickets/{ticket['ticket_id']}"
        ).json()["rides"], [])

    def test_wrong_hall_wrong_elevator_wrong_record_are_rejected(self) -> None:
        ticket = open_ticket("A", "1")

        # Session from another hall.
        other_sid = plan_session("B")
        confirm(other_sid)
        entry = elevator_history_entries(other_sid)[0]
        response = client.post(
            f"/api/maintenance/tickets/{ticket['ticket_id']}/backfill",
            json={"session_id": other_sid, "history_number": entry["number"]},
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "BUILDING_MISMATCH")

        # Unknown session.
        response = client.post(
            f"/api/maintenance/tickets/{ticket['ticket_id']}/backfill",
            json={"session_id": "missing", "history_number": 1},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"]["code"], "SESSION_NOT_FOUND")

        # Unknown history number.
        sid = plan_session("A")
        response = client.post(
            f"/api/maintenance/tickets/{ticket['ticket_id']}/backfill",
            json={"session_id": sid, "history_number": 99},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"]["code"], "HISTORY_RECORD_NOT_FOUND")

        # A non-elevator history record (plan_created is #1).
        response = client.post(
            f"/api/maintenance/tickets/{ticket['ticket_id']}/backfill",
            json={"session_id": sid, "history_number": 1},
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()["detail"]["code"], "HISTORY_RECORD_NOT_ELEVATOR_RIDE"
        )

        # Wrong elevator: ticket for elevator 2 vs ride on elevator 1.
        ticket2 = open_ticket(
            "A", "2"
        )
        confirm(sid)
        ride_entry = elevator_history_entries(sid)[0]
        response = client.post(
            f"/api/maintenance/tickets/{ticket2['ticket_id']}/backfill",
            json={"session_id": sid, "history_number": ride_entry["number"]},
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "ELEVATOR_MISMATCH")

    def test_direction_mismatch_is_rejected(self) -> None:
        # Ticket requires a down ride; confirmed ride goes up.
        response = client.post(
            "/api/maintenance/tickets",
            json={
                "building_id": "A",
                "elevator_id": "1",
                "required_rides": [
                    {"from": "l1-lobby", "to": "l2-hall", "direction": "down"}
                ],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        ticket = response.json()
        sid = plan_session()
        confirm(sid)
        entry = elevator_history_entries(sid)[0]
        response = client.post(
            f"/api/maintenance/tickets/{ticket['ticket_id']}/backfill",
            json={"session_id": sid, "history_number": entry["number"]},
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "RIDE_DIRECTION_MISMATCH")

    def test_combination_not_required_is_rejected(self) -> None:
        response = client.post(
            "/api/maintenance/tickets",
            json={
                "building_id": "A",
                "elevator_id": "1",
                "required_rides": [
                    {"from": "l2-hall", "to": "l3-hall", "direction": "up"}
                ],
            },
        )
        ticket = response.json()
        sid = plan_session()
        confirm(sid)
        entry = elevator_history_entries(sid)[0]  # l1 -> l2, not required
        response = client.post(
            f"/api/maintenance/tickets/{ticket['ticket_id']}/backfill",
            json={"session_id": sid, "history_number": entry["number"]},
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "RIDE_NOT_REQUIRED")

    def test_duplicate_backfill_is_rejected(self) -> None:
        ticket = open_ticket()
        sid = plan_session()
        confirm(sid)
        entry = elevator_history_entries(sid)[0]
        payload = {"session_id": sid, "history_number": entry["number"]}
        first = client.post(
            f"/api/maintenance/tickets/{ticket['ticket_id']}/backfill", json=payload
        )
        self.assertEqual(first.status_code, 200)
        second = client.post(
            f"/api/maintenance/tickets/{ticket['ticket_id']}/backfill", json=payload
        )
        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.json()["detail"]["code"], "RECORD_ALREADY_BACKFILLED")


class OutageInvalidationTests(unittest.TestCase):
    def setUp(self) -> None:
        SESSIONS.clear()
        TICKETS.clear()

    def _ticket_and_ride(self) -> tuple[str, str, dict]:
        ticket = open_ticket()
        sid = plan_session()
        confirm(sid)  # walk? no — first edge is the elevator l1->l2
        entry = elevator_history_entries(sid)[0]
        backfill = client.post(
            f"/api/maintenance/tickets/{ticket['ticket_id']}/backfill",
            json={"session_id": sid, "history_number": entry["number"]},
        )
        self.assertEqual(backfill.status_code, 200, backfill.text)
        self.assertTrue(backfill.json()["rides"][0]["valid"])
        return ticket["ticket_id"], sid, entry

    def test_outage_invalidates_prior_rides_and_rejects_late_backfill(self) -> None:
        ticket_id, sid, entry = self._ticket_and_ride()

        # In a fresh session, reach the elevator entrance then report outage.
        outage_sid = plan_session()
        outage = client.post(f"/api/sessions/{outage_sid}/outage", json={})
        self.assertEqual(outage.status_code, 200, outage.text)
        self.assertEqual(outage.json()["reported_outage_elevator_id"], "1")

        ticket = client.get(f"/api/maintenance/tickets/{ticket_id}").json()
        self.assertTrue(ticket["outage_reported"])
        self.assertIsNotNone(ticket["first_outage_sequence"])
        self.assertFalse(ticket["rides"][0]["valid"])
        self.assertEqual(
            ticket["rides"][0]["invalid_reason"], "INVALIDATED_BY_OUTAGE"
        )
        self.assertEqual(ticket["covered_required"], 0)
        self.assertEqual(len(ticket["missing_rides"]), 3)

        # Late backfill of a pre-outage ride is invalid as well.
        late = client.post(
            f"/api/maintenance/tickets/{ticket_id}/backfill",
            json={"session_id": sid, "history_number": entry["number"]},
        )
        self.assertEqual(late.status_code, 409)
        self.assertEqual(late.json()["detail"]["code"], "RIDE_INVALIDATED_BY_OUTAGE")

        # Sign-off must be refused after the outage (ticket withdrawn).
        sign_off = client.post(f"/api/maintenance/tickets/{ticket_id}/sign-off")
        self.assertEqual(sign_off.status_code, 409)
        self.assertEqual(sign_off.json()["detail"]["code"], "TICKET_WITHDRAWN")

        # Backfill is blocked once withdrawn.
        another = plan_session()
        # No rides confirmed yet; confirm one (post-outage) and try backfilling.
        confirm(another)
        post_entry = elevator_history_entries(another)[0]
        blocked = client.post(
            f"/api/maintenance/tickets/{ticket_id}/backfill",
            json={"session_id": another, "history_number": post_entry["number"]},
        )
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json()["detail"]["code"], "TICKET_WITHDRAWN")

    def test_outage_after_sign_off_withdraws_but_keeps_snapshot(self) -> None:
        # Build a ticket whose single required combo is coverable in one ride.
        response = client.post(
            "/api/maintenance/tickets",
            json={
                "building_id": "A",
                "elevator_id": "1",
                "required_rides": [
                    {"from": "l1-lobby", "to": "l2-hall", "direction": "up"}
                ],
            },
        )
        ticket_id = response.json()["ticket_id"]
        sid = plan_session()
        confirm(sid)
        entry = elevator_history_entries(sid)[0]
        client.post(
            f"/api/maintenance/tickets/{ticket_id}/backfill",
            json={"session_id": sid, "history_number": entry["number"]},
        )
        signed = client.post(f"/api/maintenance/tickets/{ticket_id}/sign-off")
        self.assertEqual(signed.status_code, 200)
        self.assertEqual(signed.json()["status"], "signed_off")
        snapshot = signed.json()["sign_off"]

        outage_sid = plan_session()
        outage = client.post(f"/api/sessions/{outage_sid}/outage", json={})
        self.assertEqual(outage.status_code, 200)

        after = client.get(f"/api/maintenance/tickets/{ticket_id}").json()
        self.assertEqual(after["status"], "withdrawn")
        self.assertTrue(after["outage_reported"])
        # Snapshot of the sign-off and its rides remains available.
        self.assertIsNotNone(after["sign_off"])
        self.assertEqual(
            after["sign_off"]["used_ride_numbers"],
            snapshot["used_ride_numbers"],
        )
        self.assertEqual(
            after["sign_off"]["sign_off_sequence"],
            snapshot["sign_off_sequence"],
        )
        self.assertFalse(after["rides"][0]["valid"])

    def test_outage_without_matching_ticket_only_affects_guidance(self) -> None:
        # A session without building_id cannot link to any ticket.
        payload = guidance_payload()
        payload["building_id"] = None
        plan = client.post("/api/guidance/plan", json=payload).json()
        sid = plan["session_id"]
        outage = client.post(f"/api/sessions/{sid}/outage", json={})
        self.assertEqual(outage.status_code, 200)

        ticket = open_ticket("A", "1")
        self.assertEqual(ticket["status"], "open")
        self.assertFalse(ticket["outage_reported"])


class ConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        SESSIONS.clear()
        TICKETS.clear()

    def test_concurrent_sign_off_and_outage_ends_in_one_consistent_state(self) -> None:
        for round_index in range(50):
            TICKETS.clear()
            SESSIONS.clear()

            response = client.post(
                "/api/maintenance/tickets",
                json={
                    "building_id": "A",
                    "elevator_id": "1",
                    "required_rides": [
                        {"from": "l1-lobby", "to": "l2-hall", "direction": "up"}
                    ],
                },
            )
            ticket_id = response.json()["ticket_id"]
            ride_sid = plan_session()
            confirm(ride_sid)
            entry = elevator_history_entries(ride_sid)[0]
            client.post(
                f"/api/maintenance/tickets/{ticket_id}/backfill",
                json={"session_id": ride_sid, "history_number": entry["number"]},
            )
            outage_sid = plan_session()

            barrier = threading.Barrier(2)
            results: dict[str, object] = {}

            def do_sign_off() -> None:
                barrier.wait()
                response = client.post(
                    f"/api/maintenance/tickets/{ticket_id}/sign-off"
                )
                results["sign_off"] = (response.status_code, response.json())

            def do_outage() -> None:
                barrier.wait()
                response = client.post(
                    f"/api/sessions/{outage_sid}/outage", json={}
                )
                results["outage"] = (response.status_code, response.json())

            threads = [
                threading.Thread(target=do_sign_off),
                threading.Thread(target=do_outage),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            self.assertEqual(results["outage"][0], 200, results["outage"])
            ticket = client.get(f"/api/maintenance/tickets/{ticket_id}").json()

            if results["sign_off"][0] == 200:
                # Sign-off committed first: outage must still withdraw it.
                self.assertEqual(ticket["status"], "withdrawn")
                self.assertTrue(ticket["outage_reported"])
                self.assertIsNotNone(ticket["sign_off"])
            else:
                # Outage committed first: sign-off had to be rejected (or, if
                # the ticket was withdrawn, rejected as TICKET_WITHDRAWN).
                self.assertEqual(results["sign_off"][0], 409)
                code = results["sign_off"][1]["detail"]["code"]
                self.assertIn(code, {"MISSING_REQUIRED_RIDES", "TICKET_WITHDRAWN"})
                self.assertEqual(ticket["status"], "withdrawn")
                self.assertTrue(ticket["outage_reported"])

            # No valid rides may survive an outage report.
            self.assertFalse(any(ride["valid"] for ride in ticket["rides"]))


if __name__ == "__main__":
    unittest.main()
