"""The river of a surveyed height map: its bed from edge to edge, and the level of its water.

Author: Jérôme Le Gousse (JLG-WOCFR-DEV)

A water mask cut at one altitude is wrong twice: a river falls along its course, so one level floods the
lower part and dries the upper part, and it also takes every low meadow. Here the course is found first:

1. from the lowest point of the edge (the outlet), every cell is reached by its lowest pass (priority
   flood, Barnes et al. 2014) on a reduced map that keeps the minimum of each block;
2. the inlet is the lowest dip of the edge that is far enough from the outlet, or the user's point;
3. the level joins the successive lowest points of the course, so it only falls: a bridge, a boulder or
   a hole of the survey (few laser returns on water, filled by a slope between the banks) does not lift it;
4. the bed grows sideways from the course at full resolution, while the ground stays within ``depth_m``;
   where the ground covers the level, the bed takes its usual width and ``carve`` opens it.

The mask is therefore one connected piece that joins two edges, by construction. A survey such as IGN's
LiDAR HD records the surface of the water, not the ground below it: the depth stays unknown.
"""

from __future__ import annotations

import heapq
from collections import deque
from dataclasses import dataclass, field

import numpy as np

from .errors import GaeaError

COARSE = 512  # side of the reduced map that carries the course
MIN_SPAN = 0.25  # the inlet is at least this share of the side away from the outlet
FLAT_M = 0.25  # heights closer than this count as level
NEIGHBOURS = ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (-1, 1), (1, -1), (1, 1))


@dataclass
class River:
    mask: np.ndarray  # bool, full resolution
    level_m: np.ndarray  # float32, water level where mask, NaN elsewhere
    course: list[tuple[int, int]]  # (row, column) at full resolution, inlet to outlet
    profile_m: np.ndarray  # level along the course
    length_m: float
    covered: float = 0.0  # share of the course where the ground lies above the level
    notes: list[str] = field(default_factory=list)

    @property
    def fall_m(self) -> float:
        return float(self.profile_m[0] - self.profile_m[-1])

    def carve(
        self,
        height_m: np.ndarray,
        metre: float,
        below_m: float = 0.0,
        bank_deg: float = 38.0,
        top_m: float = 45.0,
    ) -> np.ndarray:
        """The height map with the bed opened ``below_m`` under the water and sloping banks beside it.

        Banks only cut ground that lies at most ``top_m`` above the water, so a cliff at the edge of the
        river keeps its place; the cut fades over the upper third. Ground is lowered, never raised."""
        out = height_m.astype(np.float32, copy=True)
        out[self.mask] = np.minimum(out[self.mask], self.level_m[self.mask] - below_m)
        rows, cols = out.shape
        rise = float(np.tan(np.radians(bank_deg))) * metre
        seen: set[int] = set()
        heap: list[tuple[float, float, int]] = []  # climbed above the water, water level, cell
        inner = self.mask.copy()
        inner[1:-1, 1:-1] &= (
            self.mask[:-2, 1:-1] & self.mask[2:, 1:-1] & self.mask[1:-1, :-2] & self.mask[1:-1, 2:]
        )
        for r, c in np.argwhere(self.mask & ~inner):
            heap.append((0.0, float(self.level_m[r, c]), int(r) * cols + int(c)))
        heapq.heapify(heap)
        while heap:
            climbed, level, cell = heapq.heappop(heap)
            r, c = divmod(cell, cols)
            for dr, dc in NEIGHBOURS:
                i, j = r + dr, c + dc
                if not (0 <= i < rows and 0 <= j < cols) or self.mask[i, j]:
                    continue
                other = i * cols + j
                if other in seen:
                    continue
                up = climbed + rise * (1.4142 if dr and dc else 1.0)
                over = float(height_m[i, j]) - level
                if up >= over or over > top_m:
                    continue
                seen.add(other)
                fade = min(1.0, max(0.0, (top_m - over) / (top_m / 3)))
                out[i, j] = height_m[i, j] - fade * (over - up)
                heapq.heappush(heap, (up, level, other))
        return out


def _reduce(height: np.ndarray) -> tuple[np.ndarray, np.ndarray, int]:
    """Block minima, the flat index of each minimum inside the full map, and the side of a block."""
    step = max(1, int(np.ceil(max(height.shape) / COARSE)))
    rows, cols = height.shape[0] // step, height.shape[1] // step
    blocks = height[: rows * step, : cols * step].reshape(rows, step, cols, step).swapaxes(1, 2)
    flat = blocks.reshape(rows, cols, step * step)
    at = flat.argmin(axis=2)
    row = np.arange(rows)[:, None] * step + at // step
    col = np.arange(cols)[None, :] * step + at % step
    return flat.min(axis=2), row * height.shape[1] + col, step


def _flood(low: np.ndarray, outlet: tuple[int, int]) -> np.ndarray:
    """For every cell, the neighbour that leads to ``outlet`` over the lowest pass (flat index)."""
    rows, cols = low.shape
    parent = np.full(rows * cols, -1, dtype=np.int64)
    heights = low.ravel().tolist()
    start = outlet[0] * cols + outlet[1]
    parent[start] = start
    # behind a hump everything below its top is one pool: there the valley floor goes first, or the course
    # would cut across the banks; on level water the shorter way goes first, or it would wander
    heap: list[tuple[float, int, float, int]] = [(heights[start], 0, 0.0, start)]
    while heap:
        level, _, walked, cell = heapq.heappop(heap)
        r, c = divmod(cell, cols)
        for dr, dc in NEIGHBOURS:
            i, j = r + dr, c + dc
            if 0 <= i < rows and 0 <= j < cols:
                other = i * cols + j
                if parent[other] < 0:
                    parent[other] = cell
                    step = 1.4142 if dr and dc else 1.0
                    z = heights[other]
                    heapq.heappush(heap, (max(level, z), int(z / FLAT_M), walked + step, other))
    return parent


def _edge(shape: tuple[int, int]) -> list[tuple[int, int]]:
    rows, cols = shape
    top = [(0, c) for c in range(cols)]
    right = [(r, cols - 1) for r in range(1, rows)]
    bottom = [(rows - 1, c) for c in range(cols - 2, -1, -1)]
    return top + right + bottom + [(r, 0) for r in range(rows - 2, 0, -1)]


def _near_edge(point: tuple[float, float], shape: tuple[int, int], low: np.ndarray) -> tuple[int, int]:
    """The lowest edge cell close to a point given as shares of the width and height."""
    x, y = point
    if not (0 <= x <= 1 and 0 <= y <= 1):
        raise GaeaError("bad_point", f"{point} is outside the picture", "give x and y between 0 and 1")
    r, c = y * (shape[0] - 1), x * (shape[1] - 1)
    ring = sorted(_edge(shape), key=lambda p: (p[0] - r) ** 2 + (p[1] - c) ** 2)[: max(5, shape[0] // 20)]
    return min(ring, key=lambda p: low[p])


def _refine(height: np.ndarray, cells: np.ndarray, index: np.ndarray, step: int, cols: int) -> list[int]:
    """The coarse course at full resolution: the lowest way inside a corridor of three blocks."""
    width = height.shape[1]
    near = np.zeros(index.shape, dtype=bool)
    r, c = np.divmod(cells, cols)
    for dr in (-1, 0, 1):
        for dc in (-1, 0, 1):
            near[np.clip(r + dr, 0, near.shape[0] - 1), np.clip(c + dc, 0, near.shape[1] - 1)] = True
    start, goal = int(index.ravel()[cells[-1]]), int(index.ravel()[cells[0]])
    flat = height.ravel()
    parent = {start: start}
    heap = [(float(flat[start]), 0, 0.0, start)]
    while heap:
        level, _, walked, cell = heapq.heappop(heap)
        if cell == goal:
            break
        i0, j0 = divmod(cell, width)
        for dr, dc in NEIGHBOURS:
            i, j = i0 + dr, j0 + dc
            bi, bj = i // step, j // step
            if i < 0 or j < 0 or bi >= near.shape[0] or bj >= near.shape[1] or not near[bi, bj]:
                continue
            other = i * width + j
            if other not in parent:
                parent[other] = cell
                far = walked + (1.4142 if dr and dc else 1.0)
                z = float(flat[other])
                heapq.heappush(heap, (max(level, z), int(z / FLAT_M), far, other))
    way = [goal]
    while way[-1] != start:
        way.append(parent[way[-1]])
    return way


def find_river(
    height_m: np.ndarray,
    width_m: float,
    depth_m: float = 0.6,
    max_width_m: float = 80.0,
    inlet: tuple[float, float] | None = None,
    outlet: tuple[float, float] | None = None,
) -> River:
    """The river of a height map in metres. ``inlet`` / ``outlet``: (x, y) from 0 to 1, y down."""
    if height_m.ndim != 2 or min(height_m.shape) < 16:
        raise GaeaError("bad_height", "A river needs a height map of 16 px or more", "pass a height output")
    if not (0 < depth_m <= 50 and 0 < max_width_m <= width_m):
        raise GaeaError("bad_arguments", "depth_m or max_width_m is out of range", "e.g. depth_m=0.6")
    height = height_m.astype(np.float32, copy=False)
    low, index, step = _reduce(height)
    edge = _edge(low.shape)
    out = _near_edge(outlet, low.shape, low) if outlet else min(edge, key=lambda p: low[p])
    far = MIN_SPAN * max(low.shape)
    if inlet:
        start = _near_edge(inlet, low.shape, low)
    else:
        around = np.array([low[p] for p in edge])
        reach = max(2, len(edge) // 100)
        padded = np.concatenate([around[-reach:], around, around[:reach]])
        dips = [
            p
            for k, p in enumerate(edge)
            if around[k] <= padded[k : k + 2 * reach + 1].min()
            and np.hypot(p[0] - out[0], p[1] - out[1]) >= far
        ]
        if not dips:
            raise GaeaError("no_river", "No second low point on the edge", "pass river_from=[x,y]")
        start = min(dips, key=lambda p: low[p])
    if start == out:
        raise GaeaError("no_river", "The river starts and ends at one point", "move river_from or river_to")

    parent = _flood(low, out)
    cell, cells = start[0] * low.shape[1] + start[1], []
    goal = out[0] * low.shape[1] + out[1]
    while True:
        cells.append(cell)
        if cell == goal:
            break
        cell = int(parent[cell])
    course = [divmod(k, height.shape[1]) for k in _refine(height, np.array(cells), index, step, low.shape[1])]
    raw = np.array([height[p] for p in course], dtype=np.float32)
    lowest = np.minimum.accumulate(raw)
    # straight between two record lows; the last part, if it never gets lower, stays level
    records = np.flatnonzero(np.r_[True, lowest[1:] < lowest[:-1]])
    levels = np.interp(np.arange(len(course)), records, lowest[records]).astype(np.float32)

    # sideways, at full resolution
    metre = width_m / height.shape[1]
    reach_px = max(1.0, max_width_m / 2 / metre)
    level = np.full(height.shape, np.nan, dtype=np.float32)
    todo: deque[tuple[int, int, int, int]] = deque()
    for (r, c), value in zip(course, levels, strict=True):
        if np.isnan(level[r, c]):
            level[r, c] = value
            todo.append((r, c, r, c))
    rows, cols = height.shape
    while todo:
        r, c, r0, c0 = todo.popleft()
        value = level[r, c]
        for dr, dc in NEIGHBOURS[:4]:
            i, j = r + dr, c + dc
            if (
                0 <= i < rows
                and 0 <= j < cols
                and np.isnan(level[i, j])
                and height[i, j] <= value + depth_m
                and (i - r0) ** 2 + (j - c0) ** 2 <= reach_px * reach_px
            ):
                level[i, j] = value
                todo.append((i, j, r0, c0))
    # every eighth step: a staircase of pixels is longer than the river
    walk = np.diff(np.array([*course[:-1:8], course[-1]], dtype=np.float64), axis=0)
    length = float(np.hypot(walk[:, 0], walk[:, 1]).sum()) * metre
    lifted = raw - levels
    hidden = lifted > depth_m
    share = float(hidden.mean())
    notes = []
    if 0 < share < 1:
        # usual half width, measured where the bed is in the open; then the same strip where it is covered
        clear = max(1, int((~hidden).sum()))
        half = float(np.clip((~np.isnan(level)).sum() / clear / 2, 1, reach_px))
        span = int(np.ceil(half))
        dy, dx = np.mgrid[-span : span + 1, -span : span + 1]
        disc = np.argwhere(dy * dy + dx * dx <= half * half) - span
        for k in np.flatnonzero(hidden):
            i, j = disc[:, 0] + course[k][0], disc[:, 1] + course[k][1]
            inside = (i >= 0) & (i < rows) & (j >= 0) & (j < cols)
            i, j = i[inside], j[inside]
            free = np.isnan(level[i, j]) & (height[i, j] <= raw[k] + 2 * depth_m)
            level[i[free], j[free]] = levels[k]
    if float(lifted.max()) > 3 * depth_m:
        notes.append(
            f"the ground lies up to {lifted.max():.1f} m above the water on {100 * share:.0f}% of the course "
            "(survey holes, bridge, rocks, or a wrong inlet): the bed must be opened there"
        )
    mask = ~np.isnan(level)
    return River(mask, level, course, levels, length, share, notes)
