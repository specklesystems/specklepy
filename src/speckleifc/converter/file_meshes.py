"""Takes the triangles of a mesh from the file and not from IfcOpenShell.

IfcOpenShell builds a solid of every mesh, only to split it into triangles again. That
was nearly all of the time and memory of an import. Here a small stand-in takes the
place of each mesh while IfcOpenShell runs, so it still settles which products and
contexts are read, and the place and material of each item. The place of the stand-in
is then given to the triangles of the file.
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from dataclasses import dataclass
from itertools import permutations
from typing import Any

import numpy as np
from ifcopenshell import file
from ifcopenshell.entity_instance import entity_instance
from ifcopenshell.ifcopenshell_wrapper import Triangulation

from speckleifc.converter.geometry import Solid, flat_solid, read_solid

logger = logging.getLogger(__name__)

# A shape without any symmetry, so each corner can be told from the others wherever
# IfcOpenShell puts it, mirrored or not, and in whatever order it returns them.
_CORNERS = np.array(
    [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 1), (0, 0, 1), (1, 0, 1), (1, 1, 1)],
    dtype=float,
)
_FACES = ((0, 1, 2), (0, 2, 3), (0, 3, 4), (3, 4, 5), (3, 5, 6))
_IN_ORDER = tuple(corner for face in _FACES for corner in face)
_MESHES = ("IfcTriangulatedFaceSet", "IfcPolygonalFaceSet", "IfcFacetedBrep")
# Where a user holds its items. A mesh that anything else refers to, such as a boolean
# or a color map, is left to IfcOpenShell.
_HELD_IN = {
    "IfcRepresentation": "Items",
    "IfcStyledItem": "Item",
    "IfcPresentationLayerAssignment": "AssignedItems",
}
# IfcOpenShell is as quick with a mesh of fewer faces as with the stand-in.
_FEWEST_FACES = 20
_LARGEST_COORDINATE = 1e12
# What splitting outlines that turn both ways may take, for one and for a file. It is
# counted in looks at which way three corners turn, some four million in a second.
_MOST_CORNERS = 128
_MOST_TURNS = 12_000_000
_TURNS_TO_START = 100
# In metres. IfcOpenShell decides whether something this small is shown.
_SMALLEST_MESH = 1e-5


class StandInLostError(Exception):
    """IfcOpenShell has to shape the mesh after all: it did not return the stand-in
    whole, or next to nothing is left of the mesh."""


@dataclass
class _Mesh:
    points: np.ndarray
    triangles: np.ndarray
    size: float
    """The stand-in is this large, as a small one far from a mesh places it badly."""


class FileMeshes:
    """Holds the stand-ins in the file from its enter to its exit."""

    def __init__(self, ifc_file: file) -> None:
        self._file = ifc_file
        self._meshes: dict[int, _Mesh] = {}
        """id of the stand-in → the mesh that it stands for"""
        self._changed: list[tuple[entity_instance, str, Any]] = []
        self._added: list[entity_instance] = []
        self._shapes: dict[float, entity_instance] = {}
        self._orders = [(_IN_ORDER, _solver(_IN_ORDER))]

    def __enter__(self) -> FileMeshes:
        try:
            self._put_stand_ins()
        except Exception:
            logger.warning("IfcOpenShell shapes every mesh of the file", exc_info=True)
            self._restore()
        return self

    def __exit__(self, failed: object, *_: object) -> None:
        # After a failure the threads of the iterator may still read the file.
        if not failed:
            self._restore()

    def _restore(self) -> None:
        self._meshes = {}
        for user, name, value in self._changed:
            setattr(user, name, value)
        for entity in reversed(self._added):
            self._file.remove(entity)
        self._changed, self._added = [], []

    def solid(self, geometry: Triangulation) -> Solid:
        """What IfcOpenShell made, with the triangles of the file for the stand-ins."""
        solid = read_solid(geometry)
        if not self._meshes or not solid.material_ids.size:
            return solid
        items = np.frombuffer(geometry.item_ids_buffer, dtype=np.int32)
        starts = np.flatnonzero(np.diff(items, prepend=items[0] - 1))
        parts = []
        for start, end in zip(starts, [*starts[1:], items.size], strict=True):
            mesh = self._meshes.get(int(items[start]))
            if mesh is None:
                parts.append(solid.part(start, end))
                continue
            # A representation that uses one map twice gives its stand-in twice.
            if (end - start) % len(_FACES):
                raise StandInLostError
            for first in range(start, end, len(_FACES)):
                stand_in = solid.part(first, first + len(_FACES))
                parts.append(self._placed(mesh, stand_in))
        return solid.joined(parts)

    def _placed(self, mesh: _Mesh, stand_in: Solid) -> Solid:
        if np.ptp(stand_in.material_ids):
            raise StandInLostError
        corners = stand_in.vertices[stand_in.triangles.reshape(-1)]
        place = self._place(corners)
        if place is None:
            order = _corner_order(corners)
            if any(order == known for known, _ in self._orders):
                raise StandInLostError
            self._orders.append((order, _solver(order)))
            place = self._place(corners)
            if place is None:
                raise StandInLostError
        points = mesh.points @ (place[:3] / mesh.size) + place[3]
        # To the nanometre: the place is exact but for the last digits of a double.
        corners = (np.round(points, 9) + 0.0)[mesh.triangles]
        if np.linalg.det(place[:3]) < 0:
            corners = corners[:, ::-1]
        shown = flat_solid(stand_in, corners)
        if (
            not shown.vertices.size
            or np.ptp(shown.vertices, axis=0).max() < _SMALLEST_MESH
        ):
            raise StandInLostError
        return shown

    def _place(self, corners: np.ndarray) -> np.ndarray | None:
        """A row for each axis of the stand-in and one for its origin, or None when
        its corners come in an order that was not met before."""
        size = np.ptp(corners, axis=0).max()
        for order, solve in self._orders:
            place = solve @ corners
            known = _CORNERS[list(order)] @ place[:3] + place[3]
            if np.abs(known - corners).max() <= 1e-6 * size:
                return place
        return None

    # ── changes to the file ──────────────────────────────────────────────────

    def _put_stand_ins(self) -> None:
        cut = _cut_items(self._file)
        reader = _Reader()
        stand_ins: dict[int, entity_instance] = {}
        users: dict[int, tuple[entity_instance, set[int]]] = {}
        for name in _MESHES:
            for item in _by_type(self._file, name):
                if item.id() in cut or item.is_a() != name:
                    continue
                # In the order of the file: the first of two styles is the one shown.
                used_by = self._file.get_inverse(item, allow_duplicate=True)
                for user in used_by:
                    if user.id() not in users:
                        users[user.id()] = (user, _held_items(user))
                if not used_by or not all(
                    item.id() in users[user.id()][1] for user in used_by
                ):
                    continue
                mesh = reader.read(item)
                if mesh is not None:
                    stand_ins[item.id()] = self._new_stand_in(mesh.size)
                    self._meshes[stand_ins[item.id()].id()] = mesh
        for user, held in users.values():
            if any(item in stand_ins for item in held):
                self._replace(user, stand_ins)

    def _new_stand_in(self, size: float) -> entity_instance:
        """Stand-ins of one size share their shape, so that they cost nearly nothing."""
        two_x_three = self._file.schema == "IFC2X3"
        shape = self._shapes.get(size)
        if shape is None:
            corners = (_CORNERS * size).tolist()
            if two_x_three:
                points = [self._add("IfcCartesianPoint", c) for c in corners]
                faces = []
                for face in _FACES:
                    loop = self._add("IfcPolyLoop", [points[c] for c in face])
                    bound = self._add("IfcFaceOuterBound", loop, True)
                    faces.append(self._add("IfcFace", [bound]))
                shape = self._add("IfcClosedShell", faces)
            else:
                shape = self._add("IfcCartesianPointList3D", corners)
            self._shapes[size] = shape
        if two_x_three:
            return self._add("IfcFacetedBrep", shape)
        return self._add(
            "IfcTriangulatedFaceSet",
            Coordinates=shape,
            CoordIndex=[[corner + 1 for corner in face] for face in _FACES],
        )

    def _replace(
        self, user: entity_instance, stand_ins: dict[int, entity_instance]
    ) -> None:
        name = _held_in(user)
        value = getattr(user, name)
        if name == "Item":
            new = stand_ins[value.id()]
        else:
            new = [stand_ins.get(item.id(), item) for item in value]
        self._changed.append((user, name, value))
        setattr(user, name, new)

    def _add(self, name: str, *values: Any, **named: Any) -> entity_instance:
        entity = self._file.create_entity(name, *values, **named)
        self._added.append(entity)
        return entity


def _by_type(ifc_file: file, name: str) -> list[entity_instance]:
    try:
        return ifc_file.by_type(name)
    except RuntimeError:
        return []  # not a class of this schema


def _held_in(user: entity_instance) -> str | None:
    return next((name for kind, name in _HELD_IN.items() if user.is_a(kind)), None)


def _held_items(user: entity_instance) -> set[int]:
    """The items that can be swapped in ``user``, none in one that is damaged"""
    name = _held_in(user)
    value = getattr(user, name, None) if name else None
    if isinstance(value, tuple) == (name == "Item"):
        return set()
    values = value if isinstance(value, tuple) else (value,)
    if all(isinstance(v, entity_instance) for v in values):
        return {v.id() for v in values}
    return set()


def _cut_items(ifc_file: file) -> set[int]:
    """Items that an opening cuts or is made of: only IfcOpenShell can cut a solid."""
    products: list[entity_instance] = []
    for name in ("IfcRelVoidsElement", "IfcRelProjectsElement"):
        for relation in ifc_file.by_type(name):
            # both the element and the opening, whose shape is what cuts
            products += [p for p in relation if isinstance(p, entity_instance)]
    found: set[int] = set()
    seen: set[int] = set()
    while products:
        product = products.pop()
        if product.id() in seen:
            continue
        seen.add(product.id())
        # The opening of an assembly cuts its parts.
        for relation in _entities(product, "IsDecomposedBy"):
            products += _entities(relation, "RelatedObjects")
        shapes = _entities(product, "Representation")
        shapes = [r for shape in shapes for r in _entities(shape, "Representations")]
        while shapes:
            shape = shapes.pop()
            if shape.id() in seen:
                continue
            seen.add(shape.id())
            for item in _entities(shape, "Items"):
                found.add(item.id())
                for source in _entities(item, "MappingSource"):
                    shapes += _entities(source, "MappedRepresentation")
    return found


def _entities(entity: entity_instance, name: str) -> list[entity_instance]:
    """What an attribute refers to. A damaged file can have anything there."""
    value = getattr(entity, name, None)
    values = value if isinstance(value, tuple) else (value,)
    return [v for v in values if isinstance(v, entity_instance)]


# ── reading ──────────────────────────────────────────────────────────────────


class _Reader:
    def __init__(self) -> None:
        self._points: dict[int, np.ndarray] = {}
        """id of a point list → its points, as many meshes can share one"""
        self._turns = 0

    def read(self, item: entity_instance) -> _Mesh | None:
        """None for a mesh that is better left to IfcOpenShell"""
        try:
            return self._read(item)
        except Exception:
            return None  # malformed, and IfcOpenShell takes from it what it can

    def _read(self, item: entity_instance) -> _Mesh | None:
        if item.is_a("IfcFacetedBrep"):
            faces = _value(item, "Outer").get_argument(0)
            if len(faces) < _FEWEST_FACES:
                return None
            outlines, points = _brep_outlines(faces)
        elif item.PnIndex:
            return None
        else:
            triangulated = item.is_a("IfcTriangulatedFaceSet")
            faces = _value(item, "CoordIndex" if triangulated else "Faces")
            if len(faces) < _FEWEST_FACES:
                return None
            outlines = _triangles(faces) if triangulated else _polygons(faces)
            points = self._points_of(item.Coordinates)
        if outlines is None or points.ndim != 2 or points.shape[1] != 3:
            return None
        points, groups = _joined_points(points, _by_length(outlines))
        largest = np.abs(points).max()
        if not 0 < largest < _LARGEST_COORDINATE:  # nor NaN
            return None
        triangles = self._split(points, groups)
        if triangles is None or not triangles.size:
            return None
        size = 2.0 ** math.ceil(math.log2(largest))
        return _Mesh(points, _without_repeats(triangles), size)

    def _points_of(self, coordinates: entity_instance) -> np.ndarray:
        points = self._points.get(coordinates.id())
        if points is None:
            points = np.array(_value(coordinates, "CoordList"), dtype=float)
            self._points[coordinates.id()] = points
        return points

    def _split(self, points: np.ndarray, groups: list[np.ndarray]) -> np.ndarray | None:
        """The triangles, or None when the outline of a face crosses itself."""
        triangles = [np.empty((0, 3), dtype=int)]
        for corners in groups:
            length = corners.shape[1]
            if length > 3:
                # Two of one face could be split along different diagonals.
                corners = _without_repeats(corners)
                convex = _are_convex(points[corners])
                for outline in corners[~convex]:
                    if self._turns > _MOST_TURNS:
                        return None
                    ears, turns = _clip_ears(points[outline])
                    self._turns += turns
                    if ears is None:
                        return None
                    triangles.append(outline[ears])
                corners = corners[convex]
            # A convex face can be split from any corner.
            for second in range(1, length - 1):
                triangles.append(corners[:, [0, second, second + 1]])
        return np.concatenate(triangles)


def _by_length(outlines: Any) -> list[np.ndarray]:
    if isinstance(outlines, np.ndarray):
        return [outlines]
    groups: dict[int, list[Any]] = defaultdict(list)
    for outline in outlines:
        groups[len(outline)].append(outline)
    return [np.array(group) for length, group in groups.items() if length > 2]


def _joined_points(
    points: np.ndarray, groups: list[np.ndarray]
) -> tuple[np.ndarray, list[np.ndarray]]:
    """Only the points that are used, and one for all that are in the same place"""
    corners = np.concatenate([group.reshape(-1) for group in groups])
    if corners.min() < 0:
        raise ValueError("A face has a corner before the first point")
    used, numbers = np.unique(corners, return_inverse=True)
    points = points[used]
    order = np.lexsort(points.T)
    points = points[order]
    first = np.append(True, (points[1:] != points[:-1]).any(axis=1))
    joined = np.empty(len(order), dtype=np.int32)
    joined[order] = np.cumsum(first) - 1
    ends = np.cumsum([group.size for group in groups])[:-1]
    parts = np.split(joined[numbers], ends)
    return points[first], [
        part.reshape(group.shape) for part, group in zip(parts, groups, strict=True)
    ]


def _value(entity: entity_instance, name: str) -> Any:
    """The value without a Python object around each entity in it, which is what most
    of the time to read a large mesh would go to."""
    data = entity.wrapped_data
    return data.get_argument(data.get_argument_index(name))


def _triangles(faces: Any) -> np.ndarray:
    triangles = np.array(faces) - 1
    if triangles.ndim != 2 or triangles.shape[1] != 3:
        raise ValueError("A triangle does not have three corners")
    return triangles


def _polygons(faces: Any) -> list[list[int]] | None:
    """The outline of each face, or None when one has a hole"""
    outlines = []
    for face in faces:
        if len(face) > 1:
            return None
        outlines.append([i - 1 for i in face.get_argument(0)])
    return outlines


def _brep_outlines(faces: Any) -> tuple[list[list[int]] | None, np.ndarray]:
    rows: dict[int, int] = {}
    points: list[Any] = []
    outlines: list[list[int]] = []
    for face in faces:
        bounds = face.get_argument(0)
        loop = bounds[0].get_argument(0)
        if len(bounds) > 1 or face.is_a() != "IfcFace" or loop.is_a() != "IfcPolyLoop":
            return None, np.empty((0, 3))
        outline = []
        for point in loop.get_argument(0):
            row = rows.setdefault(point.id(), len(points))
            if row == len(points):
                points.append(point.get_argument(0))
            outline.append(row)
        outlines.append(outline if bounds[0].get_argument(1) else outline[::-1])
    return outlines, np.array(points, dtype=float)


def _are_convex(corners: np.ndarray) -> np.ndarray:
    """For outlines of one length, whether each goes round once and turns one way."""
    edges = np.roll(corners, -1, axis=1) - corners
    after = np.roll(edges, -1, axis=1)
    from_first = corners - corners[:, :1]
    normals = np.cross(from_first[:, 1:-1], from_first[:, 2:]).sum(axis=1)
    size = np.linalg.norm(normals, axis=1, keepdims=True)
    normals = np.divide(normals, size, out=np.zeros_like(normals), where=size > 0)
    turns = np.einsum("ijk,ik->ij", np.cross(edges, after), normals)
    ahead = np.einsum("ijk,ijk->ij", edges, after)
    scale = np.linalg.norm(edges, axis=2) * np.linalg.norm(after, axis=2)
    angles = np.arctan2(turns, ahead)
    return (
        (scale > 0).all(axis=1)
        & (turns >= -1e-9 * scale).all(axis=1)
        # a corner that turns back on itself
        & (np.abs(angles) < math.pi - 1e-6).all(axis=1)
        & (angles.sum(axis=1) < 3 * math.pi)
    )


def _clip_ears(corners: np.ndarray) -> tuple[np.ndarray | None, int]:
    """Splits an outline that turns both ways, by cutting off one corner at a time that
    has no other corner in it. IfcOpenShell drops such a face when it is a bit bent.
    Returns the work it took too."""
    turns = _TURNS_TO_START
    count = len(corners)
    from_first = corners - corners[0]
    normal = np.cross(from_first[1:-1], from_first[2:]).sum(axis=0)
    axis = int(np.abs(normal).argmax())
    if _on_one_line(from_first):
        return np.empty((0, 3), dtype=int), turns
    if count > _MOST_CORNERS or normal[axis] == 0:
        return None, turns
    seen_from = [(axis + 1) % 3, (axis + 2) % 3]
    flat = from_first[:, seen_from if normal[axis] > 0 else seen_from[::-1]]
    xy = flat.tolist()

    def turn(a: int, b: int, c: int) -> float:
        nonlocal turns
        turns += 1
        (ax, ay), (bx, by), (cx, cy) = xy[a], xy[b], xy[c]
        return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)

    straight = 1e-12 * float(np.ptp(flat, axis=0).max()) ** 2
    ring = list(range(count))
    ears = []
    while len(ring) > 3:
        for i, tip in enumerate(ring):
            before, after = ring[i - 1], ring[(i + 1) % len(ring)]
            size = turn(before, tip, after)
            if size < -straight:
                continue
            if size <= straight or not any(
                turn(before, tip, other) >= 0
                and turn(tip, after, other) >= 0
                and turn(after, before, other) >= 0
                for other in ring
                if other not in (before, tip, after)
            ):
                ears.append((before, tip, after))
                del ring[i]
                break
        else:
            break
    if len(ring) == 3 and turn(*ring) >= -straight:
        return np.array([*ears, ring]), turns
    # It crosses itself.
    return (_split_twisted(corners) if count == 4 else None), turns


def _on_one_line(points: np.ndarray) -> bool:
    """Of points relative to one of them. Such a face shows nothing."""
    lengths = np.linalg.norm(points, axis=1)
    beside = np.cross(points, points[lengths.argmax()])
    return bool(np.abs(beside).max() <= 1e-12 * lengths.max() ** 2)


def _split_twisted(corners: np.ndarray) -> np.ndarray | None:
    """Four corners so twisted that they cross as seen from the front. Any split keeps
    the four edges, where the face meets the faces next to it. None for a flat face,
    as it is not known what one that crosses itself should look like."""
    sides = corners[1:] - corners[0]
    if abs(np.linalg.det(sides)) <= 1e-6 * np.abs(sides).max() ** 3:
        return None
    first, second = np.linalg.norm(corners[:2] - corners[2:], axis=1)
    if first <= second:
        return np.array([(0, 1, 2), (0, 2, 3)])
    return np.array([(1, 2, 3), (1, 3, 0)])


def _without_repeats(faces: np.ndarray) -> np.ndarray:
    """IfcOpenShell also shows a face once that the file holds twice."""
    length = faces.shape[1]
    first = faces.argmin(axis=1)[:, None]
    turned = np.take_along_axis(faces, (first + np.arange(length)) % length, axis=1)
    order = np.lexsort(turned.T)
    turned = turned[order]
    new = np.append(True, (turned[1:] != turned[:-1]).any(axis=1))
    return faces[np.sort(order[new])]


# ── the place of a stand-in ──────────────────────────────────────────────────


def _solver(order: tuple[int, ...]) -> np.ndarray:
    corners = _CORNERS[list(order)]
    return np.linalg.pinv(np.column_stack([corners, np.ones(len(corners))]))


def _corner_order(corners: np.ndarray) -> tuple[int, ...]:
    """Which corner of the stand-in each of these is, from how its triangles meet."""
    close = 1e-6 * np.ptp(corners, axis=0).max()
    points: list[np.ndarray] = []
    found = []
    for corner in corners:
        near = [i for i, p in enumerate(points) if np.abs(p - corner).max() <= close]
        if not near:
            near = [len(points)]
            points.append(corner)
        found.append(near[0])
    wanted = {frozenset(face) for face in _FACES}
    if len(points) == len(_CORNERS):
        for names in permutations(range(len(_CORNERS))):
            named = [names[i] for i in found]
            faces = {frozenset(named[i : i + 3]) for i in range(0, len(named), 3)}
            if faces == wanted:
                return tuple(named)
    raise StandInLostError
