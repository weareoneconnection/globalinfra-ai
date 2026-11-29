"""Stitch separate PDF line segments into closed room-outline candidates.

Architectural CAD exports rarely draw a room as one closed path: walls are
loose double lines, columns interrupt them and door openings leave gaps.  This
module rebuilds candidate room outlines deterministically:

1. pick the *wall layer* - the stroke class (width + colour) whose axis-aligned
   lines most consistently come in parallel pairs (double-line walls);
2. close door/window openings between facing wall end-caps, and extend
   dangling wall ends forward to the wall they meet (columns, corners);
3. node every crossing and T-junction, prune dangling edges and walk the
   planar faces;
4. keep only the smallest interior face around each room-name label.

Every bridged or extended segment is an inference, so each outline is emitted
as a ``CANDIDATE_NOT_CONFIRMED`` element that records how many inferred
closures it relies on.  Nothing here is used for quantities until an engineer
confirms the element.
"""
from __future__ import annotations

import bisect
import math
import re
from collections import defaultdict
from dataclasses import dataclass

Point = tuple[float, float]
Segment = tuple[Point, Point]

AXIS_TOL = 0.5            # pt: how far from horizontal/vertical still counts as axis-aligned
SNAP_TOL = 0.75           # pt: endpoint snapping distance
MIN_WALL_LINE = 12.0      # pt: shorter strokes are symbols/arrowheads, not wall lines
WALL_PAIR_GAP = (2.0, 15.0)   # pt: double-line wall thickness range on paper
MIN_WALL_LAYER_LENGTH = 200.0  # pt of paired wall lines before a layer is trusted
MAX_EXTENSION = 96.0      # pt: furthest a dangling wall end may be extended/bridged
MAX_LAYER_SEGMENTS = 20_000
MAX_DANGLING_FOR_CORNERS = 3_000
MAX_FACE_VERTICES = 400
MAX_STITCHED_PER_PAGE = 60
CELL = 24.0

_SPACE_WORDS = re.compile(
    r"\b(ROOM|RM|TOILET|TOILETS|WC|STORE|STOREROOM|OFFICE|CORRIDOR|LOBBY|HALL|FOYER|"
    r"KITCHEN|PANTRY|GUARD|GUARDHOUSE|SURAU|PRAYER|BILIK|TANDAS|STOR|PEJABAT|KORIDOR|"
    r"DAPUR|RUANG|RUANGAN|KAMAR|GUDANG|LAVATORY|SHOWER|LOCKER|CONTROL|SWITCHGEAR|"
    r"BATTERY|PLANT|WORKSHOP|GENERATOR|SUBSTATION)\b",
    re.IGNORECASE,
)
_NUMERIC_ONLY = re.compile(r"^[\d\s.,+\-x×/()]+$")
# Lines stacked under a room name that are annotations, not part of the name:
# finish/tag codes (C04 S00, F03b W01a), levels and dimensioned notes.
_NOT_NAME = re.compile(
    r"^(?:[A-Z]{1,2}\d{2}[a-z]?\s*)+$|\b(?:FFL|SFL|TOS|LEVEL|ARAS)\b|\d\s*mm\b|\((?:H|L|W)\)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class LabelLine:
    text: str
    box: tuple[float, float, float, float]  # paper points

    @property
    def centre(self) -> Point:
        return ((self.box[0] + self.box[2]) / 2, (self.box[1] + self.box[3]) / 2)


def _axis(segment: Segment) -> str | None:
    (x0, y0), (x1, y1) = segment
    if abs(y0 - y1) <= AXIS_TOL and abs(x0 - x1) > AXIS_TOL:
        return "h"
    if abs(x0 - x1) <= AXIS_TOL and abs(y0 - y1) > AXIS_TOL:
        return "v"
    return None


def path_segments(drawings: list[dict]) -> dict[tuple, list[Segment]]:
    """Group straight segments of PyMuPDF paths by stroke class."""
    layers: dict[tuple, list[Segment]] = defaultdict(list)
    for path in drawings:
        if path.get("color") is None:
            continue  # fill-only paths (hatch fills, solid poché) are not wall lines
        key = (
            round(float(path.get("width") or 0.0), 2),
            tuple(round(float(value), 2) for value in path.get("color") or ()),
        )
        for item in path.get("items", []):
            kind = item[0]
            if kind == "l":
                layers[key].append(((float(item[1].x), float(item[1].y)), (float(item[2].x), float(item[2].y))))
            elif kind in {"re", "qu"}:
                shape = item[1]
                corners = (
                    [shape.tl, shape.tr, shape.br, shape.bl] if kind == "re"
                    else [shape.ul, shape.ur, shape.lr, shape.ll]
                )
                points = [(float(point.x), float(point.y)) for point in corners]
                layers[key].extend((points[i], points[(i + 1) % 4]) for i in range(4))
    return layers


def _axis_lines(segments: list[Segment]) -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float]]]:
    horizontal, vertical = [], []
    for segment in segments:
        if math.dist(*segment) < MIN_WALL_LINE:
            continue
        (x0, y0), (x1, y1) = segment
        axis = _axis(segment)
        if axis == "h":
            horizontal.append(((y0 + y1) / 2, min(x0, x1), max(x0, x1)))
        elif axis == "v":
            vertical.append(((x0 + x1) / 2, min(y0, y1), max(y0, y1)))
    return horizontal, vertical


def _paired_length(lines: list[tuple[float, float, float]]) -> float:
    lines = sorted(lines)
    coords = [line[0] for line in lines]
    low, high = WALL_PAIR_GAP
    total = 0.0
    for coordinate, start, end in lines:
        first = bisect.bisect_left(coords, coordinate - high)
        last = bisect.bisect_right(coords, coordinate + high)
        for other, other_start, other_end in lines[first:last]:
            overlap = min(end, other_end) - max(start, other_start)
            if low <= abs(other - coordinate) <= high and overlap >= 0.5 * min(end - start, other_end - other_start):
                total += end - start
                break
    return total


def wall_layer(layers: dict[tuple, list[Segment]]) -> tuple[tuple, list[Segment], dict] | None:
    """Choose the stroke class that looks most like double-line walls."""
    best = None
    for key, segments in layers.items():
        if len(segments) > MAX_LAYER_SEGMENTS:
            continue
        horizontal, vertical = _axis_lines(segments)
        axis_total = sum(end - start for _, start, end in horizontal + vertical)
        if axis_total <= 0:
            continue
        paired = _paired_length(horizontal) + _paired_length(vertical)
        score = paired * (paired / axis_total)
        if paired >= MIN_WALL_LAYER_LENGTH and (best is None or score > best[0]):
            best = (score, key, segments, {"paired_length_points": round(paired, 1),
                                            "paired_ratio": round(paired / axis_total, 3)})
    if best is None:
        return None
    return best[1], best[2], best[3]


class _EndIndex:
    def __init__(self, segments: list[Segment]):
        self.segments = segments
        self.grid: dict[tuple[int, int], list[int]] = defaultdict(list)
        for index, (start, end) in enumerate(segments):
            for point in (start, end):
                self.grid[self._key(point)].append(index)

    @staticmethod
    def _key(point: Point) -> tuple[int, int]:
        return round(point[0] / 4), round(point[1] / 4)

    def near(self, point: Point, exclude: int = -1):
        kx, ky = self._key(point)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for index in self.grid.get((kx + dx, ky + dy), ()):
                    if index == exclude:
                        continue
                    start, end = self.segments[index]
                    for here, there in ((start, end), (end, start)):
                        if math.dist(here, point) <= SNAP_TOL:
                            yield index, here, there


def bridge_openings(segments: list[Segment]) -> list[Segment]:
    """Close openings between facing wall end-caps (door/window jambs)."""
    index = _EndIndex(segments)
    caps = []
    for number, segment in enumerate(segments):
        axis = _axis(segment)
        if not axis or not WALL_PAIR_GAP[0] <= math.dist(*segment) <= WALL_PAIR_GAP[1]:
            continue
        sides = []
        for point in segment:
            for other, here, there in index.near(point, number):
                other_axis = _axis((here, there))
                if other_axis and other_axis != axis and math.dist(here, there) >= MIN_WALL_LINE:
                    delta = (there[0] - here[0]) if axis == "v" else (there[1] - here[1])
                    sides.append(1 if delta > 0 else -1)
        if len(sides) >= 2 and len(set(sides)) == 1:
            caps.append((segment, axis, -sides[0]))  # the cap faces away from its wall
    candidates = []
    for i, (cap, axis, facing) in enumerate(caps):
        lo = sorted(point[1] if axis == "v" else point[0] for point in cap)
        position = cap[0][0] if axis == "v" else cap[0][1]
        for j in range(i + 1, len(caps)):
            other, other_axis, other_facing = caps[j]
            if other_axis != axis or other_facing != -facing:
                continue
            other_lo = sorted(point[1] if axis == "v" else point[0] for point in other)
            other_position = other[0][0] if axis == "v" else other[0][1]
            gap = (other_position - position) * facing
            if 0 < gap <= MAX_EXTENSION and abs(lo[0] - other_lo[0]) <= 1 and abs(lo[1] - other_lo[1]) <= 1:
                candidates.append((gap, i, j))
    used: set[int] = set()
    bridges: list[Segment] = []
    for _, i, j in sorted(candidates):
        if i in used or j in used:
            continue
        used.update((i, j))
        axis = caps[i][1]
        along = 1 if axis == "v" else 0
        first = sorted(caps[i][0], key=lambda point: point[along])
        second = sorted(caps[j][0], key=lambda point: point[along])
        bridges.extend([(first[0], second[0]), (first[1], second[1])])
    return bridges


def extend_dangling(segments: list[Segment], passes: int = 2) -> list[Segment]:
    """Extend loose wall ends forward to the wall they run into (and close corners)."""
    segments = list(segments)
    added: list[Segment] = []
    for _ in range(passes):
        index = _EndIndex(segments)
        horizontal = sorted(
            ((s[0][1] + s[1][1]) / 2, min(s[0][0], s[1][0]), max(s[0][0], s[1][0]), n)
            for n, s in enumerate(segments) if _axis(s) == "h"
        )
        vertical = sorted(
            ((s[0][0] + s[1][0]) / 2, min(s[0][1], s[1][1]), max(s[0][1], s[1][1]), n)
            for n, s in enumerate(segments) if _axis(s) == "v"
        )
        h_coords = [line[0] for line in horizontal]
        v_coords = [line[0] for line in vertical]

        def first_hit(end: Point, direction: int, axis: str, number: int,
                      horizontal=horizontal, vertical=vertical, h_coords=h_coords, v_coords=v_coords):
            # Moving along x for a horizontal wall: crossing walls are vertical.
            along, across = (0, 1) if axis == "h" else (1, 0)
            crossing, crossing_coords = (vertical, v_coords) if axis == "h" else (horizontal, h_coords)
            parallel, parallel_coords = (horizontal, h_coords) if axis == "h" else (vertical, v_coords)
            best = None
            low, high = sorted((end[along], end[along] + direction * MAX_EXTENSION))
            for coordinate, start, stop, other in crossing[
                bisect.bisect_left(crossing_coords, low):bisect.bisect_right(crossing_coords, high)
            ]:
                distance = (coordinate - end[along]) * direction
                if other != number and SNAP_TOL < distance and start - SNAP_TOL <= end[across] <= stop + SNAP_TOL:
                    if best is None or distance < best[0]:
                        hit = (coordinate, end[1]) if axis == "h" else (end[0], coordinate)
                        best = (distance, hit)
            for coordinate, start, stop, other in parallel[
                bisect.bisect_left(parallel_coords, end[across] - SNAP_TOL):
                bisect.bisect_right(parallel_coords, end[across] + SNAP_TOL)
            ]:
                if other == number:
                    continue
                near_end = start if direction > 0 else stop
                distance = (near_end - end[along]) * direction
                if SNAP_TOL < distance <= MAX_EXTENSION and (best is None or distance < best[0]):
                    hit = (near_end, coordinate) if axis == "h" else (coordinate, near_end)
                    best = (distance, hit)
            return best

        new: list[Segment] = []
        dangling: list[tuple[Point, tuple[int, int]]] = []
        for number, (start, end) in enumerate(segments):
            axis = _axis((start, end))
            if not axis or math.dist(start, end) < MIN_WALL_LINE:
                continue
            for here, there in ((start, end), (end, start)):
                if next(index.near(here, number), None) is not None:
                    continue
                along = 0 if axis == "h" else 1
                direction = 1 if here[along] > there[along] else -1
                hit = first_hit(here, direction, axis, number)
                if hit:
                    new.append((here, hit[1]))
                else:
                    dangling.append((here, (direction, 0) if axis == "h" else (0, direction)))
        if len(dangling) <= MAX_DANGLING_FOR_CORNERS:
            corners = []
            for i, (first, (ux, uy)) in enumerate(dangling):
                for j in range(i + 1, len(dangling)):
                    second, (vx, vy) = dangling[j]
                    if ux * vx + uy * vy != 0:
                        continue
                    corner = (second[0], first[1]) if ux else (first[0], second[1])
                    d1 = (corner[0] - first[0]) * ux + (corner[1] - first[1]) * uy
                    d2 = (corner[0] - second[0]) * vx + (corner[1] - second[1]) * vy
                    if -SNAP_TOL <= d1 <= MAX_EXTENSION and -SNAP_TOL <= d2 <= MAX_EXTENSION and d1 + d2 > SNAP_TOL:
                        corners.append((d1 + d2, i, j, corner))
            closed: set[int] = set()
            for _, i, j, corner in sorted(corners):
                if i in closed or j in closed:
                    continue
                closed.update((i, j))
                for point in (dangling[i][0], dangling[j][0]):
                    if math.dist(point, corner) > SNAP_TOL:
                        new.append((point, corner))
        if not new:
            break
        segments.extend(new)
        added.extend(new)
    return added


def planar_faces(segments: list[Segment]) -> list[list[Point]]:
    """Interior faces of the noded planar graph formed by ``segments``."""
    points: list[Point] = []
    snap: dict[tuple[int, int], int] = {}

    def vertex(point: Point) -> int:
        kx, ky = round(point[0] / SNAP_TOL), round(point[1] / SNAP_TOL)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                found = snap.get((kx + dx, ky + dy))
                if found is not None and math.dist(points[found], point) <= SNAP_TOL:
                    return found
        snap[(kx, ky)] = len(points)
        points.append(point)
        return len(points) - 1

    edges = []
    for start, end in segments:
        u, v = vertex(start), vertex(end)
        if u != v:
            edges.append((u, v))
    # Node proper crossings (X-junctions).
    buckets: dict[tuple[int, int], list[int]] = defaultdict(list)
    for number, (u, v) in enumerate(edges):
        (ax, ay), (bx, by) = points[u], points[v]
        for cx in range(int(min(ax, bx) // CELL), int(max(ax, bx) // CELL) + 1):
            for cy in range(int(min(ay, by) // CELL), int(max(ay, by) // CELL) + 1):
                buckets[(cx, cy)].append(number)
    seen: set[tuple[int, int]] = set()
    for members in buckets.values():
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                pair = (members[i], members[j])
                if pair in seen:
                    continue
                seen.add(pair)
                a, b = points[edges[pair[0]][0]], points[edges[pair[0]][1]]
                c, d = points[edges[pair[1]][0]], points[edges[pair[1]][1]]
                rx, ry, qx, qy = b[0] - a[0], b[1] - a[1], d[0] - c[0], d[1] - c[1]
                denominator = rx * qy - ry * qx
                if abs(denominator) < 1e-9:
                    continue
                t = ((c[0] - a[0]) * qy - (c[1] - a[1]) * qx) / denominator
                w = ((c[0] - a[0]) * ry - (c[1] - a[1]) * rx) / denominator
                if 0 < t < 1 and 0 < w < 1:
                    vertex((a[0] + t * rx, a[1] + t * ry))
    # Split edges at every vertex lying on their interior (T-junctions and crossings).
    grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    for number, point in enumerate(points):
        grid[(int(point[0] // CELL), int(point[1] // CELL))].append(number)
    graph: set[tuple[int, int]] = set()
    for u, v in edges:
        (ax, ay), (bx, by) = points[u], points[v]
        length2 = (bx - ax) ** 2 + (by - ay) ** 2
        on_edge = []
        for cx in range(int((min(ax, bx) - SNAP_TOL) // CELL), int((max(ax, bx) + SNAP_TOL) // CELL) + 1):
            for cy in range(int((min(ay, by) - SNAP_TOL) // CELL), int((max(ay, by) + SNAP_TOL) // CELL) + 1):
                for other in grid.get((cx, cy), ()):
                    if other in (u, v):
                        continue
                    px, py = points[other]
                    t = ((px - ax) * (bx - ax) + (py - ay) * (by - ay)) / length2
                    if 0 < t < 1 and math.dist((px, py), (ax + t * (bx - ax), ay + t * (by - ay))) <= SNAP_TOL:
                        on_edge.append((t, other))
        chain = [u] + [other for _, other in sorted(on_edge)] + [v]
        graph.update(tuple(sorted(pair)) for pair in zip(chain, chain[1:]) if pair[0] != pair[1])
    adjacency: dict[int, set[int]] = defaultdict(set)
    for u, v in graph:
        adjacency[u].add(v)
        adjacency[v].add(u)
    stack = [node for node, neighbours in adjacency.items() if len(neighbours) == 1]
    while stack:  # prune dangling edges
        node = stack.pop()
        for neighbour in list(adjacency[node]):
            adjacency[neighbour].discard(node)
            if len(adjacency[neighbour]) == 1:
                stack.append(neighbour)
        adjacency[node].clear()
    order = {
        node: sorted(neighbours, key=lambda other: math.atan2(points[other][1] - points[node][1],
                                                              points[other][0] - points[node][0]))
        for node, neighbours in adjacency.items() if neighbours
    }
    used: set[tuple[int, int]] = set()
    faces: list[list[Point]] = []
    for start in order:
        for following in order[start]:
            if (start, following) in used:
                continue
            face = [start]
            a, b = start, following
            closed = False
            for _ in range(MAX_FACE_VERTICES + 1):
                used.add((a, b))
                neighbours = order[b]
                c = neighbours[(neighbours.index(a) - 1) % len(neighbours)]
                a, b = b, c
                if (a, b) == (start, following):
                    closed = True
                    break
                face.append(a)
            polygon = [points[node] for node in face]
            if closed and len(polygon) >= 3 and polygon_area(polygon) > 0:  # y-down: interior faces are positive
                faces.append(polygon)
    return faces


def polygon_area(polygon: list[Point]) -> float:
    return sum(p[0] * q[1] - q[0] * p[1] for p, q in zip(polygon, polygon[1:] + polygon[:1])) / 2


def simplify(polygon: list[Point]) -> list[Point]:
    """Drop vertices that sit on a straight run (T-junction splits)."""
    result = list(polygon)
    changed = True
    while changed and len(result) > 3:
        changed = False
        for i in range(len(result)):
            a, b, c = result[i - 1], result[i], result[(i + 1) % len(result)]
            cross = (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])
            if abs(cross) <= SNAP_TOL * max(math.dist(a, b), math.dist(b, c), 1.0) or math.dist(a, b) < 1e-6:
                del result[i]
                changed = True
                break
    return result


def contains(polygon: list[Point], point: Point) -> bool:
    x, y = point
    inside = False
    for (x0, y0), (x1, y1) in zip(polygon, polygon[1:] + polygon[:1]):
        if (y0 > y) != (y1 > y) and x < x0 + (y - y0) * (x1 - x0) / (y1 - y0):
            inside = not inside
    return inside


def _on_any(point: Point, segments: list[Segment]) -> bool:
    for (ax, ay), (bx, by) in segments:
        length2 = (bx - ax) ** 2 + (by - ay) ** 2
        if length2 <= 0:
            continue
        t = ((point[0] - ax) * (bx - ax) + (point[1] - ay) * (by - ay)) / length2
        if -1e-6 <= t <= 1 + 1e-6 and math.dist(point, (ax + t * (bx - ax), ay + t * (by - ay))) <= SNAP_TOL:
            return True
    return False


def space_label_lines(lines: list[tuple[str, tuple[float, float, float, float]]]) -> tuple[list[LabelLine], list[LabelLine]]:
    """(seed labels naming a space, every non-numeric text line for label stacks)."""
    all_text = [LabelLine(text, box) for text, box in lines if text and not _NUMERIC_ONLY.match(text)]
    seeds = [line for line in all_text if _SPACE_WORDS.search(line.text)]
    return seeds, all_text


def _label_stack(seed: LabelLine, others: list[LabelLine], polygon: list[Point]) -> list[LabelLine]:
    """The seed plus text lines stacked directly above/below it inside the outline."""
    stack = [seed]
    height = max(seed.box[3] - seed.box[1], 1.0)
    for direction in (-1, 1):
        current = seed
        while True:
            nearest = None
            for line in others:
                if line in stack or _NOT_NAME.search(line.text) or not contains(polygon, line.centre):
                    continue
                gap = (current.box[1] - line.box[3]) if direction < 0 else (line.box[1] - current.box[3])
                overlap = min(current.box[2], line.box[2]) - max(current.box[0], line.box[0])
                if -0.25 * height <= gap <= 0.8 * height and overlap > 0.3 * min(line.box[2] - line.box[0], current.box[2] - current.box[0]) and (nearest is None or gap < nearest[0]):
                    nearest = (gap, line)
            if nearest is None or len(stack) >= 4:
                break
            current = nearest[1]
            stack.append(current)
    return sorted(stack, key=lambda line: line.box[1])


def stitched_outlines(drawings: list[dict], text_lines: list[tuple[str, tuple[float, float, float, float]]],
                      page_width: float, page_height: float) -> list[dict]:
    """Room-outline candidates (paper points) anchored on room-name labels."""
    seeds, all_text = space_label_lines(text_lines)
    if not seeds:
        return []
    chosen = wall_layer(path_segments(drawings))
    if chosen is None:
        return []
    key, segments, layer_stats = chosen
    bridges = bridge_openings(segments)
    extensions = extend_dangling(segments + bridges)
    inferred = bridges + extensions
    faces = planar_faces(segments + inferred)
    page_area = max(page_width * page_height, 1.0)
    by_face: dict[int, list[LabelLine]] = defaultdict(list)
    for seed in seeds:
        containing = [
            (polygon_area(face), number) for number, face in enumerate(faces)
            if contains(face, seed.centre)
        ]
        if containing:
            by_face[min(containing)[1]].append(seed)
    outlines = []
    for number, face_seeds in by_face.items():
        face = faces[number]
        area = polygon_area(face)
        xs, ys = [point[0] for point in face], [point[1] for point in face]
        box = (min(xs), min(ys), max(xs), max(ys))
        label_area = max((s.box[2] - s.box[0]) * (s.box[3] - s.box[1]) for s in face_seeds)
        if (
            min(box[2] - box[0], box[3] - box[1]) < 20
            or area / page_area > 0.2
            or area < 4 * label_area
            or area / max((box[2] - box[0]) * (box[3] - box[1]), 1.0) < 0.15
        ):
            continue
        stacks: list[list[LabelLine]] = []
        for seed in sorted(face_seeds, key=lambda line: (line.box[1], line.box[0])):
            if any(seed in stack for stack in stacks):
                continue
            stacks.append(_label_stack(seed, all_text, face))
        outline = simplify(face)
        inferred_edges = sum(
            1 for a, b in zip(face, face[1:] + face[:1])
            if _on_any(((a[0] + b[0]) / 2, (a[1] + b[1]) / 2), inferred)
        )
        warnings = []
        if len(stacks) > 1:
            warnings.append("MULTIPLE_SPACE_LABELS_MAY_MERGE_SPACES")
        if inferred_edges:
            warnings.append("OUTLINE_USES_INFERRED_CLOSURES")
        outlines.append({
            "points": outline,
            "area_points2": abs(polygon_area(outline)),
            "box": box,
            "labels": [" ".join(line.text for line in stack) for stack in stacks],
            "label_boxes": [stack[0].box for stack in stacks],
            "wall_layer": {"stroke_width": key[0], "stroke_color": list(key[1]), **layer_stats},
            "boundary_edges": len(face),
            "inferred_boundary_edges": inferred_edges,
            "warnings": warnings,
        })
    outlines.sort(key=lambda item: (item["box"][1], item["box"][0]))
    return outlines[:MAX_STITCHED_PER_PAGE]
