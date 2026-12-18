# SPDX-License-Identifier: GPL-2.0-or-later
"""
Geometry helpers for GeoQC: sizes in metres, overlaps and gaps, and connected road networks.

The geometry always stays in the CRS of its layer. Converting it to a metric CRS first would bend long straight
edges, which then look like small overlaps and gaps between neighbours. Only the measured sizes are converted.
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Collection, Iterator
from typing import Any

from .compat import is_run_cancelled, qt_enum

NOISE_WIDTH = 1e-6  # metres; thinner strips are rounding noise of the coordinates, not an overlap or a gap
NODE_SIZE = 1e-4  # metres; road points closer together than this are the same junction

XY = tuple[float, float]


class MetreScale:
    """Metres per map unit. In degrees this depends on the latitude, so it is taken where something is measured."""

    def __init__(self, degrees: bool = False, factor: float = 1.0) -> None:
        self.degrees = degrees
        self.factor = factor

    @classmethod
    def of_layer(cls, layer: Any) -> MetreScale:
        from qgis.core import Qgis, QgsUnitTypes

        crs, extent = layer.crs(), layer.extent()
        if crs.isValid():
            if crs.isGeographic():
                return cls(degrees=True)
            units = getattr(Qgis, "DistanceUnit", None)  # QGIS 3.30 and later
            metre = units.Meters if units is not None else qt_enum(QgsUnitTypes, "DistanceMeters")
            return cls(factor=QgsUnitTypes.fromUnitToUnitFactor(crs.mapUnits(), metre))
        # without CRS: coordinates that fit longitude and latitude are read as degrees, so that a limit of
        # 1 metre never turns into 1 degree
        return cls(degrees=not extent.isNull() and extent.xMinimum() >= -180 and extent.xMaximum() <= 180
                   and extent.yMinimum() >= -90 and extent.yMaximum() <= 90)

    def at(self, y: float) -> XY:
        """Metres per map unit in x and y direction."""
        if not self.degrees:
            return self.factor, self.factor
        lat = math.radians(max(-89.9, min(89.9, y)))
        return (
            111412.84 * math.cos(lat) - 93.5 * math.cos(3 * lat) + 0.118 * math.cos(5 * lat),
            111132.954 - 559.822 * math.cos(2 * lat) + 1.175 * math.cos(4 * lat),
        )

    def of(self, shape: Any) -> XY:
        return self.at(shape.boundingBox().center().y()) if self.degrees else (self.factor, self.factor)

    def copy(self, shape: Any, scale: XY) -> Any:
        """The geometry with its coordinates in metres (the same object when they already are)."""
        if scale == (1.0, 1.0):
            return shape
        from qgis.core import QgsGeometry
        from qgis.PyQt.QtGui import QTransform

        out = QgsGeometry(shape)
        out.transform(QTransform.fromScale(*scale))
        return out

    def distance(self, a: XY, b: XY) -> float:
        sx, sy = self.at(a[1])
        return math.hypot((a[0] - b[0]) * sx, (a[1] - b[1]) * sy)

    def box(self, xy: XY, reach: float) -> Any:
        """Search rectangle with `reach` metres on every side of a point."""
        from qgis.core import QgsRectangle

        dx, dy = (reach / s for s in self.at(xy[1]))
        return QgsRectangle(xy[0] - dx, xy[1] - dy, xy[0] + dx, xy[1] + dy)

    def nearest(self, line: Any, xy: XY) -> tuple[float, XY]:
        """(distance in metres, nearest point on the line) for a point."""
        from qgis.core import QgsPointXY

        scale = sx, sy = self.at(xy[1])
        square, point, _, _ = self.copy(line, scale).closestSegmentWithContext(QgsPointXY(xy[0] * sx, xy[1] * sy), 0.0)
        return (math.sqrt(square), (point.x() / sx, point.y() / sy)) if square >= 0 else (math.inf, xy)


def solid_area(shape: Any, scale: XY, min_width: float = NOISE_WIDTH) -> float:
    """Area in m² of an overlap or gap, without strips that are thinner than `min_width` metres."""
    total = 0.0
    for part in shape.constParts():
        area = part.area() * scale[0] * scale[1]
        if 2 * area > min_width * part.perimeter() * max(scale):
            total += area
    return total


def polygons_in(shape: Any, scale: XY = (1.0, 1.0), min_area: float = 0.0) -> Any:
    """The polygon parts of at least `min_area` m²: the same object when that is everything, null when there are none."""
    from qgis.core import QgsGeometry

    parts = list(shape.constParts())
    kept = [p for p in parts if p.dimension() == 2 and p.area() * scale[0] * scale[1] >= min_area]
    if kept and len(kept) == len(parts):
        return shape
    return QgsGeometry.collectGeometry([QgsGeometry(p.clone()) for p in kept])


def holes_in(merged: Any) -> Iterator[Any]:
    """The gaps enclosed by merged polygons, as polygons. A polygon that lies inside a gap is not part of it."""
    from qgis.core import QgsGeometry, QgsSpatialIndex

    polygons = merged.asMultiPolygon() if merged.isMultipart() else [merged.asPolygon()]
    outlines, index = [QgsGeometry.fromPolygonXY(rings[:1]) for rings in polygons], QgsSpatialIndex()
    for n, outline in enumerate(outlines):
        index.addFeature(n, outline.boundingBox())
    for n, rings in enumerate(polygons):
        for ring in rings[1:]:
            hole = QgsGeometry.fromPolygonXY([ring])
            box = hole.boundingBox()
            inside = [outlines[k] for k in index.intersects(box) if k != n and box.contains(outlines[k].boundingBox())]
            yield hole.difference(QgsGeometry.unaryUnion(inside)) if inside else hole


def with_gap(shape: Any, gap: Any, scale: XY) -> Any | None:
    """A polygon with a gap next to it added, or None when the two do not merge into one."""
    expected = shape.area() + gap.area()
    for a, b in ((shape, gap), _same_corners(shape, gap, (NOISE_WIDTH / max(scale)) ** 2)):
        merged = polygons_in(a.combine(b))
        if merged.isNull() or merged.constGet().partCount() > shape.constGet().partCount():
            continue
        if abs(merged.area() - expected) * max(scale) <= NOISE_WIDTH * (shape.length() + gap.length()):
            return merged
    return None


def _same_corners(shape: Any, gap: Any, square_reach: float) -> tuple[Any, Any]:
    """
    Copies with the same corners along the common edge. A corner that was computed on an edge is often off that edge
    by the last decimal, and then the two only touch at points.
    """
    from qgis.core import QgsGeometry, QgsPointXY

    shape, gap = QgsGeometry(shape), QgsGeometry(gap)
    for n, xy in enumerate([QgsPointXY(p) for p in gap.vertices()]):
        corner, _, _, _, square = shape.closestVertex(xy)
        if square <= square_reach:
            gap.moveVertex(corner.x(), corner.y(), n)
            continue
        square, _, after, _ = shape.closestSegmentWithContext(xy, 0.0)  # the default rounds 0.0001 map units to zero
        if 0 <= square <= square_reach:
            shape.insertVertex(xy.x(), xy.y(), after)
    return shape, gap


def neighbour_pairs(shapes: list[Any]) -> Iterator[tuple[int, int]]:
    """Every pair of geometries whose bounding boxes meet, once."""
    from qgis.core import QgsSpatialIndex

    index = QgsSpatialIndex()
    for i, shape in enumerate(shapes):
        index.addFeature(i, shape.boundingBox())
    for i, shape in enumerate(shapes):
        for j in sorted(index.intersects(shape.boundingBox())):
            if j > i:
                yield i, j


def meeting_points(shared: Any) -> list[XY]:
    """Where two lines meet: the points of their intersection, and both ends of every section they share."""
    from qgis.core import QgsGeometry

    points, sections = [], []
    for part in shared.constParts():
        if part.dimension() == 0:
            points.append((part.x(), part.y()))
        else:
            sections.append(QgsGeometry(part.clone()))
    if sections:
        merged = QgsGeometry.collectGeometry(sections).mergeLines()  # parts are only valid as long as this exists
        for section in merged.constParts():
            first, last = section.startPoint(), section.endPoint()
            if not section.isClosed():
                points += [(first.x(), first.y()), (last.x(), last.y())]
    return points


# ---------------------------------------------------------------- roads


def _line_ends(line: Any) -> tuple[XY, XY]:
    curve = line.constGet()
    first, last = curve.startPoint(), curve.endPoint()
    return (first.x(), first.y()), (last.x(), last.y())


def _positions(points: list[XY], nodes: Collection[XY], size: float) -> list[tuple[float, XY]]:
    """Where a line passes through nodes, in line order: (vertex number + share of the segment after it, node)."""
    ordered = sorted(nodes)
    xs = [n[0] for n in ordered]
    hits: dict[float, XY] = {}
    for k, ((ax, ay), (bx, by)) in enumerate(zip(points, points[1:])):
        dx, dy = bx - ax, by - ay
        square = dx * dx + dy * dy
        if not square:
            continue
        for node in ordered[bisect_left(xs, min(ax, bx) - size):bisect_right(xs, max(ax, bx) + size)]:
            x, y = node
            if not min(ay, by) - size <= y <= max(ay, by) + size:
                continue
            share = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / square))
            if math.hypot(ax + share * dx - x, ay + share * dy - y) <= size:
                if math.hypot(ax - x, ay - y) <= size:
                    share = 0
                elif math.hypot(bx - x, by - y) <= size:
                    share = 1
                hits[k + share] = node
    found: list[tuple[float, XY]] = []
    for position in sorted(hits):
        if not (found and found[-1][1] == hits[position] and position - found[-1][0] <= 1):  # a repeated vertex
            found.append((position, hits[position]))
    return found


def _cut(line: Any, cuts: list[tuple[float, XY]], first: XY, last: XY) -> list[Any]:
    """The pieces of a line. Every cut and both ends get the exact coordinates of their node; Z and M are interpolated."""
    from qgis.core import QgsGeometry, QgsLineString

    points = list(line.constGet().points())

    def at(position: float, xy: XY) -> Any:
        k = int(position)
        share = position - k
        point = points[k].clone()
        if share and point.is3D():
            point.setZ(point.z() + share * (points[k + 1].z() - point.z()))
        if share and point.isMeasure():
            point.setM(point.m() + share * (points[k + 1].m() - point.m()))
        point.setX(xy[0])
        point.setY(xy[1])
        return point

    stops = [(0, first), *cuts, (len(points) - 1, last)]
    return [QgsGeometry(QgsLineString([at(a, start), *points[int(a) + 1:math.ceil(b)], at(b, end)]))
            for (a, start), (b, end) in zip(stops, stops[1:])]


class RoadNetwork:
    """
    Connects roads: every road is cut where others meet it, and loose ends are joined to the next road.

    The roads are cut first. After that nothing is attached to the middle of a piece any more, so moving its loose
    end cannot pull another junction apart.
    """

    def __init__(self, metres: MetreScale) -> None:
        from qgis.core import QgsSpatialIndex

        self.metres = metres
        self.failed = 0  # pairs of roads that could not be compared
        self.changed: dict[int, float] = {}  # for every changed feature: how far its ends moved, in metres
        self._lines: list[tuple[int, list[int]]] = []  # (feature, its pieces in line order)
        self._shapes: list[Any] = []  # of every piece: one LineString, or None when it was cut off
        self._ends: list[tuple[XY, XY]] = []  # of every piece: the nodes at its start and end
        self._line_of: list[int] = []
        self._index = QgsSpatialIndex()  # a piece that moved is in it more than once
        self._nodes: dict[tuple[int, int], XY] = {}
        self._size = NODE_SIZE / metres.at(0.0)[1]  # in map units
        self._through: dict[XY, list[int]] = {}  # node: lines that run through it

    def add(self, feature: int, shape: Any) -> None:
        from qgis.core import QgsGeometry

        for part in shape.constParts():
            line = QgsGeometry(part.curveToLine())
            if line.length() > 0 and line.boundingBox().isFinite():
                self._lines.append((feature, []))
                first, last = self._new_piece(line, len(self._lines) - 1)
                if first == last:
                    self._through.setdefault(first, []).append(len(self._lines) - 1)

    def connect(self, tolerance: float, limit: float) -> list[tuple[int, XY, float]]:
        """
        Cuts the roads and joins loose ends that are at most `tolerance` metres away from another road: to another
        road end if there is one, otherwise to the nearest point. Short stubs behind a junction are cut off. Ends
        that would have to move more than `limit` metres are left alone and returned as (feature, position, distance).
        """
        self._cut_at_nodes(range(len(self._shapes)))
        reach = min(tolerance, limit)
        loose = self._loose_ends()
        for _ in range(4 if reach > 0 else 0):  # joining one road can bring the end of another one within reach
            self._cut_off_stubs(reach)
            loose = self._loose_ends()
            moved = self._join_ends(loose, reach)
            moved |= self._join_to_roads(loose, reach)
            if not moved or is_run_cancelled():
                break
            self._cut_at_nodes(sorted(moved))
        too_far = []
        for xy, (piece, _) in loose.items() if tolerance > limit else ():
            distance, _, _ = self._nearest_piece(piece, xy, tolerance)
            if distance <= tolerance:
                too_far.append((self._feature(piece), xy, distance))
        return too_far

    def result(self) -> dict[int, tuple[int, list[Any]]]:
        """For every changed feature: (number of lines it had, its pieces)."""
        out: dict[int, tuple[int, list[Any]]] = {}
        for feature, pieces in self._lines:
            if feature in self.changed:
                count, shapes = out.get(feature, (0, []))
                out[feature] = count + 1, shapes + [self._shapes[p] for p in pieces]
        return out

    def crossings(self) -> list[tuple[XY, list[int]]]:
        """Nodes where roads run through each other: (position, features)."""
        return [(xy, sorted({self._lines[n][0] for n in lines})) for xy, lines in self._through.items() if len(lines) > 1]

    # ---- pieces and nodes

    def _feature(self, piece: int) -> int:
        return self._lines[self._line_of[piece]][0]

    def _change(self, piece: int, shift: float) -> None:
        feature = self._feature(piece)
        self.changed[feature] = max(shift, self.changed.get(feature, 0.0))

    def _length(self, piece: int) -> float:
        shape = self._shapes[piece]
        return self.metres.copy(shape, self.metres.of(shape)).length()

    def _node(self, xy: XY) -> XY:
        """The node at this place; a new one when there is none yet."""
        col, row = math.floor(xy[0] / self._size), math.floor(xy[1] / self._size)
        if (col, row) in self._nodes:
            return self._nodes[col, row]
        for c in (col - 1, col, col + 1):
            for r in (row - 1, row, row + 1):
                known = self._nodes.get((c, r))
                if known is not None and math.dist(known, xy) <= self._size:
                    return known
        self._nodes[col, row] = xy
        return xy

    def _new_piece(self, shape: Any, line: int, after: int | None = None) -> tuple[XY, XY]:
        pieces = self._lines[line][1]
        pieces.insert(len(pieces) if after is None else pieces.index(after) + 1, len(self._shapes))
        self._index.addFeature(len(self._shapes), shape.boundingBox())
        self._line_of.append(line)
        self._shapes.append(shape)
        self._ends.append(tuple(self._node(xy) for xy in _line_ends(shape)))
        return self._ends[-1]

    def _cut_piece(self, piece: int, cuts: list[tuple[float, XY]]) -> None:
        for _, xy in cuts:
            self._through.setdefault(xy, []).append(self._line_of[piece])
        shapes = _cut(self._shapes[piece], cuts, *self._ends[piece])
        self._shapes[piece] = shapes[0]
        self._ends[piece] = self._ends[piece][0], (cuts[0][1] if cuts else self._ends[piece][1])
        self._change(piece, 0.0)
        for shape in shapes[1:]:
            self._new_piece(shape, self._line_of[piece], after=piece)
            piece = len(self._shapes) - 1

    def _move(self, piece: int, side: int, xy: XY) -> None:
        old = self._ends[piece]
        self._shapes[piece].moveVertex(*xy, 0 if side == 0 else self._shapes[piece].constGet().numPoints() - 1)
        self._ends[piece] = (xy, old[1]) if side == 0 else (old[0], xy)
        self._index.addFeature(piece, self._shapes[piece].boundingBox())
        self._change(piece, self.metres.distance(old[side], xy))

    def _pieces_near(self, box: Any) -> list[int]:
        return sorted(p for p in set(self._index.intersects(box)) if self._shapes[p] is not None)

    def _nearest_piece(self, own: int, xy: XY, reach: float) -> tuple[float, XY, int]:
        """(distance, nearest point, piece) of the road nearest to the end of a piece."""
        found = [(*self.metres.nearest(self._shapes[p], xy), p) for p in self._pieces_near(self.metres.box(xy, reach)) if p != own]
        return min(found, default=(math.inf, xy, -1))

    # ---- steps

    def _cut_at_nodes(self, pieces: Collection[int]) -> None:
        """Cuts these pieces and everything they meet at crossings, at junctions and at the ends of shared sections."""
        from qgis.core import QgsGeometry

        chosen = set(pieces)
        nodes: set[XY] = set()
        for step, p in enumerate(pieces):
            if not step % 64 and is_run_cancelled():
                return
            shape = self._shapes[p]
            for q in self._pieces_near(shape.boundingBox()):  # this includes the piece itself
                nodes.update(self._ends[q])
                if q != p and not (q in chosen and q < p) and shape.intersects(self._shapes[q]):
                    shared = shape.intersection(self._shapes[q])
                    self.failed += shared.isNull()
                    nodes |= {self._node(xy) for xy in meeting_points(shared)}
            if not shape.isSimple():
                noded = QgsGeometry.unaryUnion([shape])
                nodes |= {self._node(xy) for part in noded.constParts() for xy in _line_ends(QgsGeometry(part.clone()))}

        places: dict[int, set[XY]] = {p: set() for p in pieces}
        for xy in nodes:  # by distance: a node on a road is often off that line by the last decimal
            for p in self._pieces_near(self.metres.box(xy, 2 * NODE_SIZE)):
                if self.metres.nearest(self._shapes[p], xy)[0] <= 2 * NODE_SIZE:
                    places.setdefault(p, set()).add(xy)
        for p in sorted(places):
            first, last = self._ends[p]
            shape = self._shapes[p]
            inside = places[p] - {first, last} if shape.isSimple() else places[p]
            cuts = self._cuts(p, inside) if inside else []
            if cuts or (first, last) != _line_ends(shape):
                self._cut_piece(p, cuts)

    def _cuts(self, piece: int, nodes: Collection[XY]) -> list[tuple[float, XY]]:
        """Positions of nodes on a piece, without those at its ends."""
        points = [(p.x(), p.y()) for p in self._shapes[piece].asPolyline()]
        end = len(points) - 1
        first, last = self._ends[piece]
        found = [(position, xy) for position, xy in _positions(points, nodes, 2 * self._size) if 0 < position < end]
        if found and found[0][1] == first and found[0][0] <= 1:  # a repeated vertex
            found.pop(0)
        if found and found[-1][1] == last and end - found[-1][0] <= 1:
            found.pop()
        return found

    def _degrees(self) -> Counter[XY]:
        """How many piece ends meet at every node."""
        return Counter(xy for p, shape in enumerate(self._shapes) if shape is not None for xy in self._ends[p])

    def _cut_off_stubs(self, reach: float) -> None:
        """Removes the last bit of a road that runs up to `reach` metres past a junction and ends there."""
        degree = self._degrees()
        for line, (_, pieces) in enumerate(self._lines):
            for at, side in ((-1, 1), (0, 0)):
                stub = pieces[at]
                length = self._length(stub)
                if len(pieces) > 1 and degree[self._ends[stub][side]] == 1 and length <= reach:
                    self._change(stub, length)
                    self._through[self._ends[stub][1 - side]].remove(line)
                    self._shapes[stub] = None
                    pieces.pop(at)

    def _loose_ends(self) -> dict[XY, tuple[int, int]]:
        """Node: (piece, 0 for its start or 1 for its end), for every end where no other road starts."""
        degree = self._degrees()
        return {self._ends[p][side]: (p, side) for p, shape in enumerate(self._shapes) if shape is not None
                for side in (0, 1) if degree[self._ends[p][side]] == 1}

    def _join_ends(self, loose: dict[XY, tuple[int, int]], reach: float) -> set[int]:
        """Moves loose ends to the nearest junction, or to a loose end that comes before them."""
        from qgis.core import QgsRectangle, QgsSpatialIndex

        spots, index = list(self._degrees()), QgsSpatialIndex()
        for n, (x, y) in enumerate(spots):
            index.addFeature(n, QgsRectangle(x, y, x, y))
        waiting, moved = set(loose), set()
        for xy, (piece, side) in list(loose.items()):
            waiting.discard(xy)
            if self._length(piece) <= 2 * reach:  # it would collapse
                waiting.add(xy)
                continue
            near = [(self.metres.distance(xy, spots[n]), spots[n]) for n in index.intersects(self.metres.box(xy, reach))
                    if spots[n] != xy and spots[n] not in waiting]
            distance, spot = min(near, default=(math.inf, xy))
            if distance <= reach:
                self._move(piece, side, spot)
                moved.add(piece)
                waiting.add(xy)  # nothing is here any more
                del loose[xy]
                loose.pop(spot, None)
        return moved

    def _join_to_roads(self, loose: dict[XY, tuple[int, int]], reach: float) -> set[int]:
        """Moves the remaining loose ends to the nearest point of another road, and cuts that road there."""
        moved, known = set(), len(self._shapes)
        for xy in list(loose):
            piece, side = loose.get(xy, (-1, 0))
            if piece < 0 or self._length(piece) <= 2 * reach:  # joined by another road meanwhile, or too short
                continue
            distance, point, target = self._nearest_piece(piece, xy, reach)
            if distance > reach:
                continue
            point = self._node(point)
            if point not in self._ends[target]:
                end = self._ends[target][1]
                self._cut_piece(target, self._cuts(target, [point]))
                if end in loose:
                    loose[end] = len(self._shapes) - 1, 1
            self._move(piece, side, point)
            moved.add(piece)
            del loose[xy]
            loose.pop(point, None)
        return moved | set(range(known, len(self._shapes)))  # a road that moved can be among those that were cut
