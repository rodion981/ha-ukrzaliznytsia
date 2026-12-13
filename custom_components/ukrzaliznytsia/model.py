"""Independent timetable domain objects."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from types import MappingProxyType


@dataclass(frozen=True)
class StopTime:
    station_id: str
    sequence: int
    arrival: datetime | None
    departure: datetime | None
    pickup: bool = True
    dropoff: bool = True
    station_name: str | None = None


@dataclass(frozen=True)
class Trip:
    instance_id: str
    source_trip_id: str
    number: str
    service_date: date
    stops: tuple[StopTime, ...]
    valid_from: date | None = None
    valid_until: date | None = None
    operating_days: str | None = None


@dataclass(frozen=True)
class Profile:
    profile_id: str
    name: str
    origins: tuple[str, ...]
    destinations: tuple[str, ...]
    walk_minutes: int = 0
    buffer_minutes: int = 0
    reverse: bool = True
    station_walk_minutes: Mapping[str, int] = field(default_factory=dict, hash=False)
    board_primary: str = "reachable_first"

    def __post_init__(self):
        if any(
            type(v) is not int or not 0 <= v <= 1440 for v in self.station_walk_minutes.values()
        ):
            raise ValueError("Invalid station walking time")
        object.__setattr__(
            self, "station_walk_minutes", MappingProxyType(dict(self.station_walk_minutes))
        )

    def walking_minutes(self, station, walk_minutes=None, station_walk_minutes=None):
        if station_walk_minutes is not None and station in station_walk_minutes:
            return station_walk_minutes[station]
        if walk_minutes is not None:
            return walk_minutes
        return self.station_walk_minutes.get(station, self.walk_minutes)


@dataclass(frozen=True)
class Journey:
    boarding: StopTime
    arrival: StopTime
    duration_seconds: float
    expected_arrival: datetime | None = None

    def to_dict(self) -> dict:
        return {
            "boarding_station_id": self.boarding.station_id,
            "boarding_sequence": self.boarding.sequence,
            "departure": self.boarding.departure.isoformat(),
            "arrival_station_id": self.arrival.station_id,
            "arrival_sequence": self.arrival.sequence,
            "arrival": self.arrival.arrival.isoformat(),
            "duration_seconds": self.duration_seconds,
        }


@dataclass(frozen=True)
class JourneyGroup:
    trip: Trip
    journeys: tuple[Journey, ...]
    recommended: Journey
    sort: str

    def to_dict(self) -> dict:
        return {
            "instance_id": self.trip.instance_id,
            "source_trip_id": self.trip.source_trip_id,
            "number": self.trip.number,
            "service_date": self.trip.service_date.isoformat(),
            "valid_from": self.trip.valid_from.isoformat() if self.trip.valid_from else None,
            "valid_until": self.trip.valid_until.isoformat() if self.trip.valid_until else None,
            "operating_days": self.trip.operating_days,
            "journeys": [journey.to_dict() for journey in self.journeys],
            "recommended": self.recommended.to_dict(),
            "sort": self.sort,
        }
