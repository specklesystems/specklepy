"""ENG-12379 — a grid says which axes it has, and each axis line which axis it is."""

from __future__ import annotations

import re
from pathlib import Path

import duckdb
import pytest

api = pytest.importorskip("ifcopenshell.api")  # requires the [speckleifc] extra

from speckleifc.ifc_geometry_processing import open_ifc  # noqa: E402
from speckleifc.importer import ImportJob  # noqa: E402
from specklepy.bundle.spec import Rel  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "cube_with_distribution_system.ifc"
BASE = "grids"
CUBE_GUID = "18CFESN5fCsuplarC$2Ulg"


class _NoProgress:
    def report(self, progress_message: str, progress: float | None) -> None:
        pass

    def should_report_progress(self) -> bool:
        return False


class _Model:
    def __init__(self, out: Path) -> None:
        self.f = open_ifc(str(FIXTURE))
        self.out = out
        self.container = (
            self.f.by_guid(CUBE_GUID).ContainedInStructure[0].RelatingStructure
        )

    def line(self, *points: tuple[float, float]):
        return self.f.create_entity(
            "IfcPolyline",
            Points=[
                self.f.create_entity(
                    "IfcCartesianPoint", Coordinates=(float(x), float(y), 0.0)
                )
                for x, y in points
            ],
        )

    def drawing(self, *curves):
        context = next(
            c
            for c in self.f.by_type("IfcGeometricRepresentationContext")
            if c.ContextType == "Model"
        )
        return self.f.create_entity(
            "IfcShapeRepresentation",
            ContextOfItems=context,
            RepresentationIdentifier="FootPrint",
            RepresentationType="GeometricCurveSet",
            Items=[self.f.create_entity("IfcGeometricCurveSet", Elements=curves)],
        )

    def grid(self, drawing=None, **lists):
        """``lists``: U, V and W, each a list of ``(name, curve)``."""
        grid = api.run("root.create_entity", self.f, ifc_class="IfcGrid")
        api.run("geometry.edit_object_placement", self.f, product=grid, matrix=None)
        for letter, axes in lists.items():
            entities = [
                self.f.create_entity(
                    "IfcGridAxis", AxisTag=name, AxisCurve=curve, SameSense=True
                )
                for name, curve in axes
            ]
            setattr(grid, f"{letter}Axes", entities)
        if drawing is not None:
            grid.Representation = self.f.create_entity(
                "IfcProductDefinitionShape", Representations=[drawing]
            )
        api.run(
            "spatial.assign_container",
            self.f,
            products=[grid],
            relating_structure=self.container,
        )
        return grid.GlobalId

    def run(self) -> None:
        ImportJob(self.f, str(self.out), BASE, _NoProgress()).run()

    def edit(self, old: str, new: str) -> None:
        """For what the library refuses to create, but reads from a file."""
        text = self.f.to_string()
        assert text.count(old) == 1
        path = self.out / "edited.ifc"
        path.write_text(text.replace(old, new))
        self.f = open_ifc(str(path))

    def _table(self, name: str) -> str:
        return f"read_parquet('{self.out}/{BASE}.{name}.parquet')"

    def axes(self, guid: str) -> dict[str, object]:
        rows = duckdb.sql(
            f"""
            SELECT p.path, coalesce(e.value_string, e.value_double::VARCHAR)
            FROM {self._table("eav.objects")} o
            JOIN {self._table("eav.eav")} e ON e.object_index = o.object_index
            JOIN {self._table("eav.paths")} p ON p.path_index = e.path_index
            WHERE o.application_id = '{guid}'
              AND p.path LIKE 'properties.Grid Axes.%'
            """
        ).fetchall()
        return {path.removeprefix("properties.Grid Axes."): v for path, v in rows}

    def labels(self, guid: str) -> list[str]:
        """The names of the lines a grid shows, in their order."""
        rows = duckdb.sql(
            f"""
            SELECT d.name
            FROM {self._table("eav.objects")} o
            JOIN {self._table("envelope.relations")} r
              ON r.src = o.object_index AND r.rel = {int(Rel.DISPLAY_INSTANCE)}
            JOIN {self._table("envelope.nodes")} i ON i.id = r.dst
            JOIN {self._table("envelope.nodes")} d ON d.id = i.def_ref
            WHERE o.application_id = '{guid}' ORDER BY r.ord
            """
        ).fetchall()
        return [name for (name,) in rows]

    def shapes(self, guid: str) -> list[str]:
        """The labels without what is the same in all, or "-" for a line without one."""
        label = re.compile(r"Grid axis (\d+ of [UVW]) \([^()]+\)( - .+)?")
        found = [label.fullmatch(name) for name in self.labels(guid)]
        return [m[1] + (m[2] or "") if m else "-" for m in found]


@pytest.fixture
def model(tmp_path) -> _Model:
    return _Model(tmp_path)


def test_a_grid_lists_its_axes_and_names_their_lines(model):
    one, two = model.line((0, 0), (0, 9)), model.line((3, 0), (3, 9))
    b, w = model.line((0, 1), (9, 1)), model.line((0, 0), (9, 9))
    tick = model.line((0, 9), (0, 10))
    guid = model.grid(
        model.drawing(two, tick, b, one, w),
        U=[("1.1", one), ("2", two)],
        V=[("B", b)],
        W=[("D, E", w)],
    )
    model.run()

    assert model.axes(guid) == {"U": "1.1, 2", "V": "B", "W": "D, E"}
    assert model.shapes(guid) == [
        "2 of U - 2",
        "-",
        "1 of V - B",
        "1 of U - 1.1",
        "1 of W - D, E",
    ]


def test_an_axis_without_a_name_is_counted_and_still_marked(model):
    one, two = model.line((0, 0), (0, 9)), model.line((3, 0), (3, 9))
    a = model.line((0, 1), (9, 1))
    guid = model.grid(
        model.drawing(one, two, a), U=[("1", one), (None, two)], V=[(" ", a)]
    )
    model.run()

    assert model.axes(guid) == {"U": "1", "Unnamed": "2"}
    assert model.shapes(guid) == [
        "1 of U - 1",
        "2 of U",
        "1 of V",
    ]


def test_axes_that_touch_stay_separate_lines(model):
    corner = model.f.create_entity("IfcCartesianPoint", Coordinates=(3.0, 0.0, 0.0))
    one, a = model.line((0, 0), (3, 0)), model.line((3, 0), (3, 9))
    one.Points = [one.Points[0], corner]
    a.Points = [corner, a.Points[1]]
    guid = model.grid(model.drawing(one, a), U=[("1", one)], V=[("A", a)])
    model.run()

    assert model.shapes(guid) == ["1 of U - 1", "1 of V - A"]


def test_an_axis_that_is_not_drawn_is_still_listed(model):
    one, a = model.line((0, 0), (0, 9)), model.line((0, 1), (9, 1))
    partly = model.grid(model.drawing(one), U=[("1", one)], V=[("A", a)])
    bare = model.grid(U=[("1", one)], V=[("A", a)])
    model.run()

    assert model.axes(partly) == {"U": "1", "V": "A"}
    assert model.shapes(partly) == ["1 of U - 1"]
    assert model.axes(bare) == {"U": "1", "V": "A"}


def test_grids_that_share_a_drawing_keep_their_own_names(model):
    one, a = model.line((0, 0), (0, 9)), model.line((0, 1), (9, 1))
    drawing = model.drawing(one, a)
    first = model.grid(drawing, U=[("1", one)], V=[("A", a)])
    second = model.grid(drawing, U=[("X", one)], V=[("Y", a)])
    model.run()

    assert model.shapes(first) == ["1 of U - 1", "1 of V - A"]
    assert model.shapes(second) == ["1 of U - X", "1 of V - Y"]


def test_lines_of_two_grids_never_have_the_same_label(model):
    # The Revit connector takes the label for the name of a family, and cuts it to its
    # first 90 characters.
    name = "1" * 120
    guids = [
        model.grid(model.drawing(one), U=[(name, one)], V=[])
        for one in (model.line((0, 0), (0, 9)), model.line((3, 0), (3, 9)))
    ]
    model.run()

    first, second = (model.labels(guid)[0] for guid in guids)
    assert first[:90] != second[:90]


@pytest.mark.parametrize(
    ("axis", "listed"),
    [
        ("IFCGRIDAXIS('2',$,.T.)", {"U": "1, 2", "V": "A"}),
        ("IFCGRIDAXIS('2',#999999,.T.)", {"U": "1, 2", "V": "A"}),
        ("IFCGRIDAXIS(2,$,.T.)", {"U": "1", "V": "A", "Unnamed": "1"}),
        ("IFCGRIDAXIS('2',5,.T.)", {"U": "1, 2", "V": "A"}),
        ("IFCGRIDAXIS('2')", {"U": "1, 2", "V": "A"}),
        ("IFCGRIDAXIS()", {"U": "1", "V": "A", "Unnamed": "1"}),
        ("IFCWALL('2',$,$,$,$,$,$,$,$)", {"U": "1", "V": "A"}),
    ],
)
@pytest.mark.parametrize("drawn", [True, False])
def test_a_malformed_axis_costs_only_itself(model, axis, listed, drawn):
    one, two = model.line((0, 0), (0, 9)), model.line((3, 0), (3, 9))
    a = model.line((0, 1), (9, 1))
    guid = model.grid(
        model.drawing(one, a) if drawn else None,
        U=[("1", one), ("2", two)],
        V=[("A", a)],
    )
    model.edit(f"IFCGRIDAXIS('2',#{two.id()},.T.)", axis)
    model.run()

    assert model.axes(guid) == listed
    assert model.shapes(guid) == (["1 of U - 1", "1 of V - A"] if drawn else [])


@pytest.mark.parametrize("listed", ["5", "'x'", "(1,2)", "('x','y')", "#{axis}"])
def test_a_malformed_list_costs_only_itself(model, listed):
    one, a = model.line((0, 0), (0, 9)), model.line((0, 1), (9, 1))
    guid = model.grid(model.drawing(one, a), U=[("1", one)], V=[("A", a)])
    axis = model.f.by_guid(guid).UAxes[0].id()
    model.edit(f",(#{axis}),", f",{listed.format(axis=axis)},")
    model.run()

    assert model.axes(guid) == {"V": "A"}
    assert model.shapes(guid) == ["-", "1 of V - A"]


def test_a_grid_record_that_is_cut_off_keeps_what_it_has(model):
    one, a = model.line((0, 0), (0, 9)), model.line((0, 1), (9, 1))
    guid = model.grid(model.drawing(one, a), U=[("1", one)], V=[("A", a)])
    v = model.f.by_guid(guid).VAxes[0].id()
    model.edit(f",(#{v}),$,$);", ");")
    model.run()

    assert model.axes(guid) == {"U": "1"}
    assert model.shapes(guid) == ["1 of U - 1", "-"]


def test_an_axis_that_is_listed_twice_counts_once(model):
    one = model.line((0, 0), (0, 9))
    guid = model.grid(model.drawing(one), U=[("1", one)], V=[("A", one)])
    grid = model.f.by_guid(guid)
    grid.UAxes = [grid.UAxes[0]] * 5
    model.run()

    assert model.axes(guid) == {"U": "1", "V": "A"}
