"""Maintenance test-ride tickets and return-to-service sign-offs.

Business rules (see README):

* One ticket per ``(building_id, elevator_id)``; each ticket lists the
  mandatory boarding/alighting/direction combinations that must be test-ridden
  after maintenance.
* Test rides are not self-declared: they are backfilled from a real guidance
  session using the session id plus a history record number.  A record counts
  only when it is a confirmed elevator ride of the same hall and elevator,
  matches a required combination including its direction, and was confirmed
  after the ticket was opened.
* A successfully reported outage of the hall/elevator invalidates every ride
  confirmed before it — late backfills of such rides are rejected as well —
  and immediately withdraws an active sign-off.  The sign-off snapshot,
  including the rides it used, remains queryable.
* Sign-off is allowed only while every required combination is covered by a
  currently valid ride.

All operations run under :data:`app.service.STORE_LOCK`, so backfills,
sign-offs and outage reports are serialized together with guidance state
transitions.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .models import (
    BackfillRequest,
    RequiredRideOut,
    RideRecordOut,
    SignOffOut,
    TicketCreateRequest,
    TicketOut,
    TicketSummaryOut,
)
from .service import SESSIONS, STORE_LOCK, SessionError
from .state import next_sequence


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class RequiredRide:
    combo_number: int
    board_point: str
    alight_point: str
    direction: str  # up | down

    def key(self) -> tuple[str, str, str]:
        return self.board_point, self.alight_point, self.direction


@dataclass
class RideRecord:
    ride_number: int
    session_id: str
    history_number: int
    edge_uid: str
    segment_id: str
    board_point: str
    alight_point: str
    direction: str
    minutes: int
    confirmed_sequence: int
    backfill_sequence: int


@dataclass
class SignOffRecord:
    sign_off_sequence: int
    signed_off_at: str
    used_ride_numbers: list[int]
    used_session_ids: list[str]


@dataclass
class MaintenanceTicket:
    ticket_id: str
    building_id: str
    elevator_id: str
    created_sequence: int
    created_at: str
    required: list[RequiredRide]
    rides: list[RideRecord] = field(default_factory=list)
    first_outage_sequence: int | None = None
    first_outage_at: str | None = None
    status: str = "open"  # open | signed_off | withdrawn
    sign_off: SignOffRecord | None = None


TICKETS: dict[tuple[str, str], MaintenanceTicket] = {}


# ---------------------------------------------------------------------------
# Validity helpers (call while holding STORE_LOCK)
# ---------------------------------------------------------------------------


def is_ride_valid(ticket: MaintenanceTicket, ride: RideRecord) -> bool:
    """A ride is valid when confirmed after opening and before any outage."""

    if ride.confirmed_sequence <= ticket.created_sequence:
        return False
    if (
        ticket.first_outage_sequence is not None
        and ride.confirmed_sequence < ticket.first_outage_sequence
    ):
        return False
    return True


def ride_invalid_reason(ticket: MaintenanceTicket, ride: RideRecord) -> str | None:
    if ride.confirmed_sequence <= ticket.created_sequence:
        return "RIDE_BEFORE_TICKET"
    if (
        ticket.first_outage_sequence is not None
        and ride.confirmed_sequence < ticket.first_outage_sequence
    ):
        return "INVALIDATED_BY_OUTAGE"
    return None


def _covering_valid_rides(
    ticket: MaintenanceTicket, combo: RequiredRide
) -> list[RideRecord]:
    return [
        ride
        for ride in ticket.rides
        if is_ride_valid(ticket, ride)
        and ride.board_point == combo.board_point
        and ride.alight_point == combo.alight_point
        and ride.direction == combo.direction
    ]


def _required_out(ticket: MaintenanceTicket, combo: RequiredRide) -> RequiredRideOut:
    covers = _covering_valid_rides(ticket, combo)
    return RequiredRideOut(
        combo_number=combo.combo_number,
        board_point=combo.board_point,
        alight_point=combo.alight_point,
        direction=combo.direction,  # type: ignore[arg-type]
        covered=bool(covers),
        covered_by_ride_numbers=[ride.ride_number for ride in covers],
    )


def _missing_combos(ticket: MaintenanceTicket) -> list[RequiredRide]:
    return [
        combo
        for combo in ticket.required
        if not _covering_valid_rides(ticket, combo)
    ]


# ---------------------------------------------------------------------------
# Output mapping
# ---------------------------------------------------------------------------


def ticket_to_output(ticket: MaintenanceTicket) -> TicketOut:
    required_out = [_required_out(ticket, combo) for combo in ticket.required]
    missing_out = [
        RequiredRideOut(
            combo_number=combo.combo_number,
            board_point=combo.board_point,
            alight_point=combo.alight_point,
            direction=combo.direction,  # type: ignore[arg-type]
            covered=False,
            covered_by_ride_numbers=[],
        )
        for combo in _missing_combos(ticket)
    ]
    rides_out = [
        RideRecordOut(
            ride_number=ride.ride_number,
            session_id=ride.session_id,
            history_number=ride.history_number,
            edge_uid=ride.edge_uid,
            segment_id=ride.segment_id,
            board_point=ride.board_point,
            alight_point=ride.alight_point,
            direction=ride.direction,  # type: ignore[arg-type]
            minutes=ride.minutes,
            confirmed_sequence=ride.confirmed_sequence,
            backfill_sequence=ride.backfill_sequence,
            valid=is_ride_valid(ticket, ride),
            invalid_reason=ride_invalid_reason(ticket, ride),
        )
        for ride in ticket.rides
    ]
    valid_count = sum(1 for ride in ticket.rides if is_ride_valid(ticket, ride))
    return TicketOut(
        ticket_id=ticket.ticket_id,
        building_id=ticket.building_id,
        elevator_id=ticket.elevator_id,
        status=ticket.status,  # type: ignore[arg-type]
        created_sequence=ticket.created_sequence,
        created_at=ticket.created_at,
        required_rides=required_out,
        rides=rides_out,
        missing_rides=missing_out,
        total_required=len(ticket.required),
        covered_required=len(ticket.required) - len(missing_out),
        valid_ride_count=valid_count,
        outage_reported=ticket.first_outage_sequence is not None,
        first_outage_sequence=ticket.first_outage_sequence,
        first_outage_at=ticket.first_outage_at,
        sign_off=(
            SignOffOut(
                sign_off_sequence=ticket.sign_off.sign_off_sequence,
                signed_off_at=ticket.sign_off.signed_off_at,
                used_ride_numbers=list(ticket.sign_off.used_ride_numbers),
                used_session_ids=list(ticket.sign_off.used_session_ids),
            )
            if ticket.sign_off
            else None
        ),
    )


def ticket_to_summary(ticket: MaintenanceTicket) -> TicketSummaryOut:
    missing = len(_missing_combos(ticket))
    valid_count = sum(1 for ride in ticket.rides if is_ride_valid(ticket, ride))
    return TicketSummaryOut(
        ticket_id=ticket.ticket_id,
        building_id=ticket.building_id,
        elevator_id=ticket.elevator_id,
        status=ticket.status,  # type: ignore[arg-type]
        total_required=len(ticket.required),
        covered_required=len(ticket.required) - missing,
        valid_ride_count=valid_count,
        outage_reported=ticket.first_outage_sequence is not None,
    )


def _get_ticket(ticket_id: str) -> MaintenanceTicket:
    for ticket in TICKETS.values():
        if ticket.ticket_id == ticket_id:
            return ticket
    raise SessionError(404, "TICKET_NOT_FOUND", "检修试乘单不存在或已因服务重启清空。")


def _find_ticket(building_id: str, elevator_id: str) -> MaintenanceTicket | None:
    return TICKETS.get((building_id, elevator_id))


# ---------------------------------------------------------------------------
# API operations
# ---------------------------------------------------------------------------


def create_ticket(request: TicketCreateRequest) -> TicketOut:
    with STORE_LOCK:
        key = (request.building_id, request.elevator_id)
        existing = TICKETS.get(key)
        if existing is not None:
            raise SessionError(
                409,
                "TICKET_ALREADY_EXISTS",
                f"馆 {request.building_id} 梯 {request.elevator_id} "
                f"已存在状态为 {existing.status} 的试乘单，每馆每梯只开一张。",
                extra={
                    "ticket_id": existing.ticket_id,
                    "status": existing.status,
                },
            )

        ticket = MaintenanceTicket(
            ticket_id=uuid.uuid4().hex,
            building_id=request.building_id,
            elevator_id=request.elevator_id,
            created_sequence=next_sequence(),
            created_at=_now_iso(),
            required=[
                RequiredRide(
                    combo_number=index,
                    board_point=ride.board_point,
                    alight_point=ride.alight_point,
                    direction=ride.direction,
                )
                for index, ride in enumerate(request.required_rides, start=1)
            ],
        )
        TICKETS[key] = ticket
        return ticket_to_output(ticket)


def list_tickets() -> list[TicketSummaryOut]:
    with STORE_LOCK:
        return [
            ticket_to_summary(ticket)
            for ticket in sorted(
                TICKETS.values(), key=lambda item: item.created_sequence
            )
        ]


def read_ticket(ticket_id: str) -> TicketOut:
    with STORE_LOCK:
        return ticket_to_output(_get_ticket(ticket_id))


def read_missing(ticket_id: str) -> TicketOut:
    """Return the ticket with focus on the still-missing combinations."""

    with STORE_LOCK:
        return ticket_to_output(_get_ticket(ticket_id))


def backfill_ride(ticket_id: str, request: BackfillRequest) -> TicketOut:
    with STORE_LOCK:
        ticket = _get_ticket(ticket_id)

        if ticket.status == "signed_off":
            raise SessionError(
                409,
                "TICKET_ALREADY_SIGNED_OFF",
                "该试乘单已完成签认，不能再补录试乘。",
                extra={"status": ticket.status},
            )

        session = SESSIONS.get(request.session_id)
        if session is None:
            raise SessionError(
                404,
                "SESSION_NOT_FOUND",
                f"引路会话 {request.session_id} 不存在或已因服务重启清空。",
            )

        entry = next(
            (
                item
                for item in session.history
                if item.get("number") == request.history_number
            ),
            None,
        )
        if entry is None:
            raise SessionError(
                404,
                "HISTORY_RECORD_NOT_FOUND",
                f"会话中不存在编号为 {request.history_number} 的历史记录。",
                extra={
                    "session_id": request.session_id,
                    "history_number": request.history_number,
                },
            )

        if entry.get("type") != "segment_completed" or not entry.get("elevator_id"):
            raise SessionError(
                409,
                "HISTORY_RECORD_NOT_ELEVATOR_RIDE",
                "该历史记录不是乘梯路段确认记录，不能作为试乘补录。",
                extra={"history_number": request.history_number, "type": entry.get("type")},
            )

        if session.building_id != ticket.building_id:
            raise SessionError(
                409,
                "BUILDING_MISMATCH",
                f"试乘会话馆号为 {session.building_id!r}，与试乘单馆号 "
                f"{ticket.building_id!r} 不一致，只认同馆同梯的乘梯段。",
                extra={
                    "session_building_id": session.building_id,
                    "ticket_building_id": ticket.building_id,
                },
            )

        if entry["elevator_id"] != ticket.elevator_id:
            raise SessionError(
                409,
                "ELEVATOR_MISMATCH",
                f"该记录乘的是 {entry['elevator_id']} 号梯，"
                f"试乘单针对 {ticket.elevator_id} 号梯，只认同馆同梯的乘梯段。",
                extra={
                    "record_elevator_id": entry["elevator_id"],
                    "ticket_elevator_id": ticket.elevator_id,
                },
            )

        confirmed_sequence = entry["sequence"]
        if confirmed_sequence <= ticket.created_sequence:
            raise SessionError(
                409,
                "RIDE_BEFORE_TICKET",
                "该乘梯段在开单之前就已确认，开单前的试乘不予承认。",
                extra={
                    "confirmed_sequence": confirmed_sequence,
                    "ticket_created_sequence": ticket.created_sequence,
                },
            )

        if (
            ticket.first_outage_sequence is not None
            and confirmed_sequence < ticket.first_outage_sequence
        ):
            raise SessionError(
                409,
                "RIDE_INVALIDATED_BY_OUTAGE",
                "该乘梯段确认后该梯已被成功上报停运，报停前确认的试乘全部失效，"
                "事后补录同样无效。",
                extra={
                    "confirmed_sequence": confirmed_sequence,
                    "outage_sequence": ticket.first_outage_sequence,
                },
            )

        duplicate = next(
            (
                ride
                for ride in ticket.rides
                if ride.session_id == request.session_id
                and ride.history_number == request.history_number
            ),
            None,
        )
        if duplicate is not None:
            raise SessionError(
                409,
                "RECORD_ALREADY_BACKFILLED",
                "该会话历史记录已补录到本试乘单，不能重复补录。",
                extra={"ride_number": duplicate.ride_number},
            )

        board_point = entry["from_point"]
        alight_point = entry["to_point"]
        direction = entry["direction"]

        same_points = [
            combo
            for combo in ticket.required
            if combo.board_point == board_point
            and combo.alight_point == alight_point
        ]
        if not same_points:
            raise SessionError(
                409,
                "RIDE_NOT_REQUIRED",
                f"上梯点 {board_point}、下梯点 {alight_point} "
                "不在本试乘单的必测组合中。",
                extra={"board_point": board_point, "alight_point": alight_point},
            )
        if not any(combo.direction == direction for combo in same_points):
            raise SessionError(
                409,
                "RIDE_DIRECTION_MISMATCH",
                f"该乘梯段方向为 {direction}，必测组合要求的方向为 "
                f"{same_points[0].direction}，方向相符才予承认。",
                extra={
                    "record_direction": direction,
                    "required_direction": same_points[0].direction,
                },
            )

        # A ride confirmed after the outage report would itself be valid, but a
        # withdrawn ticket can no longer accept any new record.
        if ticket.status == "withdrawn":
            raise SessionError(
                409,
                "TICKET_WITHDRAWN",
                f"馆 {ticket.building_id} 梯 {ticket.elevator_id} "
                "已因报停撤回复运状态，不能再补录试乘；请重新开单。",
                extra={"status": ticket.status},
            )

        record = RideRecord(
            ride_number=len(ticket.rides) + 1,
            session_id=request.session_id,
            history_number=request.history_number,
            edge_uid=entry["edge_uid"],
            segment_id=entry["segment_id"],
            board_point=board_point,
            alight_point=alight_point,
            direction=direction,
            minutes=entry["minutes_deducted"],
            confirmed_sequence=confirmed_sequence,
            backfill_sequence=next_sequence(),
        )
        ticket.rides.append(record)
        return ticket_to_output(ticket)


def sign_off_ticket(ticket_id: str) -> TicketOut:
    with STORE_LOCK:
        ticket = _get_ticket(ticket_id)

        if ticket.status == "withdrawn":
            raise SessionError(
                409,
                "TICKET_WITHDRAWN",
                "该试乘单已因报停撤回，不能签认；请重新开单并重新试乘。",
                extra={"status": ticket.status},
            )
        if ticket.status == "signed_off":
            raise SessionError(
                409,
                "TICKET_ALREADY_SIGNED_OFF",
                "该试乘单已签认复运，无需重复签认。",
                extra={"status": ticket.status},
            )

        missing = _missing_combos(ticket)
        if missing:
            raise SessionError(
                409,
                "MISSING_REQUIRED_RIDES",
                "仍有必测组合缺少当前有效试乘，测齐才能签认。",
                extra={
                    "missing": [
                        {
                            "combo_number": combo.combo_number,
                            "from": combo.board_point,
                            "to": combo.alight_point,
                            "direction": combo.direction,
                        }
                        for combo in missing
                    ]
                },
            )

        used_numbers: list[int] = []
        used_sessions: list[str] = []
        for combo in ticket.required:
            covers = _covering_valid_rides(ticket, combo)
            chosen = min(covers, key=lambda ride: ride.ride_number)
            used_numbers.append(chosen.ride_number)
            if chosen.session_id not in used_sessions:
                used_sessions.append(chosen.session_id)

        ticket.sign_off = SignOffRecord(
            sign_off_sequence=next_sequence(),
            signed_off_at=_now_iso(),
            used_ride_numbers=sorted(used_numbers),
            used_session_ids=used_sessions,
        )
        ticket.status = "signed_off"
        return ticket_to_output(ticket)


def handle_outage_reported(
    building_id: str,
    elevator_id: str,
    outage_sequence: int,
) -> MaintenanceTicket | None:
    """Invalidate rides and withdraw the sign-off after an outage report.

    Invoked from :func:`app.service.report_outage` while ``STORE_LOCK`` is
    already held (the lock is reentrant).  When no ticket exists for the
    hall/elevator pair the outage only affects guidance, as before.
    """

    ticket = _find_ticket(building_id, elevator_id)
    if ticket is None:
        return None

    if ticket.first_outage_sequence is None:
        ticket.first_outage_sequence = outage_sequence
        ticket.first_outage_at = _now_iso()
    # An outage always removes the return-to-service state; the sign-off
    # snapshot itself stays on the ticket for later inspection.
    ticket.status = "withdrawn"
    return ticket
