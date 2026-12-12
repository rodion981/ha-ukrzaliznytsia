"""Integration constants."""

DOMAIN = "ukrzaliznytsia"
SOURCE_URL = "https://swrailway.gov.ua/timetable/eltrain/"
DEFAULT_INTERVAL = 360
DEFAULT_HORIZON = 3
MAX_HORIZON = 30
EVENT_TYPES = (
    "added",
    "removed",
    "departure_changed",
    "arrival_changed",
    "stops_changed",
    "calendar_changed",
    "first_changed",
    "last_changed",
    "frequency_changed",
    "gap_changed",
    "window_access_changed",
)
