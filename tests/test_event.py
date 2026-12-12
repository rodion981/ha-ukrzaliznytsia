"""Event entity projection keeps journal details out of state attributes."""

import pytest

pytest.importorskip("homeassistant")

from custom_components.ukrzaliznytsia.event import ScheduleChangeEvent


def test_event_projection():
    class Capture:
        def _trigger_event(self, event_type, attributes):
            self.result = event_type, attributes

        def async_write_ha_state(self):
            pass

    target = Capture()
    event = {
        "event_type": "added",
        "change_id": "p:1",
        "previous": None,
        "new": {"number": "42", "departure": "08:00", "options": [{"large": "data"}]},
    }
    ScheduleChangeEvent._change(target, event)
    assert target.result == (
        "added",
        {"change_id": "p:1", "previous": None, "new": {"number": "42", "departure": "08:00"}},
    )
    assert event["new"]["options"] == [{"large": "data"}]
