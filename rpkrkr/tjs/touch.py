"""Touch contacts and two-finger gesture state for one Window."""

from dataclasses import dataclass
from math import atan2, hypot

from .pointer_velocity import PointerVelocity


TOUCH_EVENTS = {
    "onTouchDown": ("x", "y", "cx", "cy", "id"),
    "onTouchMove": ("x", "y", "cx", "cy", "id"),
    "onTouchUp": ("x", "y", "cx", "cy", "id"),
    "onTouchScaling": ("startdistance", "currentdistance", "cx", "cy", "flag"),
    "onTouchRotate": ("startangle", "currentangle", "distance", "cx", "cy", "flag"),
    "onMultiTouch": (),
}


@dataclass
class TouchPoint:
    source: tuple
    id: int
    start_x: float
    start_y: float
    x: float
    y: float
    scaling: bool = False
    rotating: bool = False


class TouchState:
    def __init__(self):
        self.enabled = False
        self.available = False
        self.scale_threshold = 5.0
        self.rotate_threshold = 5.0
        self.slots = []
        self.velocities = {}
        self.captures = {}
        self.next_id = 1

    def clear(self):
        self.slots.clear()
        self.velocities.clear()
        self.captures.clear()

    def active_points(self):
        return [point for point in self.slots if point is not None]

    def _start_point(self, source, x, y, active):
        point = TouchPoint(source, self.next_id, x, y, x, y)
        self.next_id = self.next_id % 0x7fffffff + 1
        try:
            slot = self.slots.index(None)
        except ValueError:
            self.slots.append(point)
        else:
            self.slots[slot] = point
        # Keep recent releases queryable while reserving slots for new fingers.
        if len(self.velocities) >= 10:
            active_ids = {other.id for other in active}
            expired = next((key for key in self.velocities if key not in active_ids), None)
            if expired is not None:
                del self.velocities[expired]
        if len(self.velocities) < 10:
            self.velocities[point.id] = PointerVelocity()
        return point

    def update(self, event, source, x, y, tick):
        active = self.active_points()
        point = next((point for point in active if point.source == source), None)
        if event == "onTouchDown":
            if point is not None:
                return []
            point = self._start_point(source, x, y, active)
            active.append(point)
        elif point is None:
            return []

        tracker = self.velocities.get(point.id)
        if tracker is not None:
            tracker.add(tick, x, y)

        # SDL finger events don't carry the dimensions of the contact area.
        events = [(event, [x, y, 0.0, 0.0, point.id])]
        if event == "onTouchMove" and len(active) == 2:
            other = active[1] if active[0] is point else active[0]
            events.extend(self._gestures(point, other, x, y))
        point.x, point.y = x, y
        if len(active) >= 2:
            events.append(("onMultiTouch", []))
        if event == "onTouchUp":
            self.slots[self.slots.index(point)] = None
        return events

    def _gestures(self, point, other, x, y):
        start_dx, start_dy = other.start_x - point.start_x, other.start_y - point.start_y
        dx, dy = other.x - x, other.y - y
        start_distance, distance = hypot(start_dx, start_dy), hypot(dx, dy)
        cx, cy = (other.x + x) / 2, (other.y + y) / 2

        # Each gesture stays owned by the finger that first crossed its threshold.
        if not other.scaling and (point.scaling or abs(distance - start_distance) > self.scale_threshold):
            yield "onTouchScaling", [start_distance, distance, cx, cy, int(not point.scaling)]
            point.scaling = True
        travel = hypot(point.start_x - x, point.start_y - y)
        travel += hypot(other.start_x - other.x, other.start_y - other.y)
        if not other.rotating and (point.rotating or travel > self.rotate_threshold):
            yield "onTouchRotate", [atan2(start_dy, start_dx), atan2(dy, dx), distance, cx, cy,
                                    int(not point.rotating)]
            point.rotating = True
