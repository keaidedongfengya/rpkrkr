"""Pointer velocity as estimated by KRKRZ's VelocityTracker."""

# The least-squares estimator follows KRKRZ utils/VelocityTracker.cpp,
# adapted there from Android (Copyright (C) 2012 The Android Open Source
# Project, licensed under Apache-2.0).

from collections import deque
from math import hypot, sqrt
from struct import Struct


_FLOAT = Struct("=f")


def _float32(value):
    return _FLOAT.unpack(_FLOAT.pack(value))[0]


def _dot(left, right):
    total = 0.0
    for a, b in zip(left, right):
        total = _float32(total + _float32(a * b))
    return total


class PointerVelocity:
    def __init__(self):
        self.samples = deque(maxlen=20)

    def clear(self):
        self.samples.clear()

    def add(self, tick, x, y):
        self.samples.append((tick & 0xffffffff, _float32(x), _float32(y)))

    def estimate(self):
        if len(self.samples) < 2:
            return None
        newest = self.samples[-1][0]
        time, xs, ys = [], [], []
        for tick, x, y in reversed(self.samples):
            age = newest - tick
            if not 0 <= age <= 100:
                break
            time.append(_float32(-age * _float32(0.001)))
            xs.append(x)
            ys.append(y)
        if len(time) < 2:
            return None

        # QR decomposition of [1, time, time²], with a linear fit for two points.
        columns = [[1.0] * len(time), time]
        if len(time) >= 3:
            columns.append([_float32(t * t) for t in time])
        basis = []
        for column in columns:
            q = column[:]
            for unit in basis:
                projection = _dot(q, unit)
                q = [_float32(a - _float32(projection * b)) for a, b in zip(q, unit)]
            norm = _float32(sqrt(_dot(q, q)))
            if norm < 0.000001:
                return None
            inverse = _float32(1.0 / norm)
            basis.append([_float32(value * inverse) for value in q])

        diagonal = _dot(basis[1], time)
        slopes = []
        for positions in (xs, ys):
            slope = _dot(basis[1], positions)
            if len(basis) == 3:
                squared = columns[2]
                curvature = _float32(_dot(basis[2], positions) / _dot(basis[2], squared))
                slope = _float32(slope - _float32(_dot(basis[1], squared) * curvature))
            slopes.append(_float32(slope / diagonal))
        vx, vy = slopes
        return vx, vy, _float32(hypot(vx, vy))
