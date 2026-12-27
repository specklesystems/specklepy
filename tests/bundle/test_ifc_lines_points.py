"""IFC curve and point import: ENG-12411, 12412, 12441, 12367, 12372, 12368."""

from __future__ import annotations

import signal
from pathlib import Path

import duckdb
import numpy as np
import pytest

api = pytest.importorskip("ifcopenshell.api")

from speckleifc.ifc_geometry_processing import open_ifc  # noqa: E402
from speckleifc.importer import ImportJob  # noqa: E402
from specklepy.bundle.sgeo import decode  # noqa: E402
from specklepy.bundle.spec import NodeKind, Rel  # noqa: E402
from specklepy.objects.geometry import Polyline  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "cube_with_distribution_system.ifc"
CUBE_GUID = "18CFESN5fCsuplarC$2Ulg"
IMPORT_TIMEOUT_S = 30


class _NoProgress:
    def report(self, progress_message: str, progress: float | None) -> None:
        pass

    def should_report_progress(self) -> bool:
        return False


class _Timeout(Exception):
    pass


def _run_import(ifc_file, out: Path, base: str) -> ImportJob:
    def _alarm(_signum, _frame):
        raise _Timeout(f"IFC import exceeded {IMPORT_TIMEOUT_S}s")

    previous = signal.signal(signal.SIGALRM, _alarm)
    signal.alarm(IMPORT_TIMEOUT_S)
    try:
        job = ImportJob(ifc_file, str(out), base, _NoProgress())
        job.run()
        return job
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


class _Model:
    def __init__(self, out: Path, fixture: bool = True) -> None:
        self.out = out
        self.base = "lines"
        if fixture:
            self.f = open_ifc(str(FIXTURE))
            self.container = (
                self.f.by_guid(CUBE_GUID).ContainedInStructure[0].RelatingStructure
            )
        else:
            self.f, self.container = _lines_only_project()
        self.context = next(
            c
            for c in self.f.by_type("IfcGeometricRepresentationContext")
            if c.ContextType == "Model"
        )

    def point(self, *coords: float):
        values = tuple(float(c) for c in coords)
        if len(values) == 2:
            values = (*values, 0.0)
        return self.f.create_entity("IfcCartesianPoint", Coordinates=values)

    def polyline(self, *points: tuple[float, ...]):
        return self.f.create_entity(
            "IfcPolyline", Points=[self.point(*p) for p in points]
        )

    def circle(self, radius: float = 1000.0):
        origin = self.f.create_entity(
            "IfcAxis2Placement3D", Location=self.point(0.0, 0.0, 0.0)
        )
        return self.f.create_entity("IfcCircle", Position=origin, Radius=float(radius))

    def untrimmed_line(self):
        direction = self.f.create_entity(
            "IfcVector",
            Orientation=self.f.create_entity(
                "IfcDirection", DirectionRatios=(1.0, 0.0, 0.0)
            ),
            Magnitude=1.0,
        )
        return self.f.create_entity(
            "IfcLine", Pnt=self.point(0.0, 0.0, 0.0), Dir=direction
        )

    def representation(self, identifier: str, rtype: str, items: list):
        return self.f.create_entity(
            "IfcShapeRepresentation",
            ContextOfItems=self.context,
            RepresentationIdentifier=identifier,
            RepresentationType=rtype,
            Items=items,
        )

    def product(self, ifc_class: str, representations: list, container=True):
        product = api.run("root.create_entity", self.f, ifc_class=ifc_class)
        api.run("geometry.edit_object_placement", self.f, product=product, matrix=None)
        product.Representation = self.f.create_entity(
            "IfcProductDefinitionShape", Representations=representations
        )
        if container:
            api.run(
                "spatial.assign_container",
                self.f,
                products=[product],
                relating_structure=self.container,
            )
        return product

    def run(self) -> ImportJob:
        return _run_import(self.f, self.out, self.base)

    def _table(self, name: str) -> str:
        return f"read_parquet('{self.out}/{self.base}.{name}.parquet')"

    def displayed(self, guid: str) -> list[tuple[str, bytes, str]]:
        rows = duckdb.sql(
            f"""
            SELECT geo.type, geo.content, d.name
            FROM {self._table("eav.objects")} o
            JOIN {self._table("envelope.relations")} i
              ON i.src = o.object_index AND i.rel = {int(Rel.DISPLAY_INSTANCE)}
            JOIN {self._table("envelope.nodes")} n ON n.id = i.dst
            JOIN {self._table("envelope.relations")} drel
              ON drel.src = n.def_ref AND drel.rel = {int(Rel.DEFINES)}
            JOIN {self._table("geometries")} geo ON geo.geometryIndex = drel.dst
            JOIN {self._table("envelope.nodes")} d ON d.id = n.def_ref
            WHERE o.application_id = '{guid}'
            ORDER BY i.ord
            """
        ).fetchall()
        return [(kind, bytes(content), name) for kind, content, name in rows]

    def colours(self, guid: str) -> list[int]:
        rows = duckdb.sql(
            f"""
            SELECT mat.argb
            FROM {self._table("eav.objects")} o
            JOIN {self._table("envelope.relations")} i
              ON i.src = o.object_index AND i.rel = {int(Rel.DISPLAY_INSTANCE)}
            JOIN {self._table("envelope.nodes")} n ON n.id = i.dst
            JOIN {self._table("envelope.relations")} drel
              ON drel.src = n.def_ref AND drel.rel = {int(Rel.DEFINES)}
            JOIN {self._table("envelope.relations")} hm
              ON hm.src = drel.dst AND hm.rel = {int(Rel.HAS_MATERIAL)}
            JOIN {self._table("envelope.nodes")} mat ON mat.id = hm.dst
            WHERE o.application_id = '{guid}' AND mat.kind = {int(NodeKind.MATERIAL)}
            ORDER BY i.ord
            """
        ).fetchall()
        return [int(argb) for (argb,) in rows]


def _lines_only_project():
    import ifcopenshell

    f = ifcopenshell.file(schema="IFC4")
    project = f.create_entity(
        "IfcProject", GlobalId=ifcopenshell.guid.new(), Name="Lines"
    )
    project.UnitsInContext = f.create_entity(
        "IfcUnitAssignment",
        Units=[f.create_entity("IfcSIUnit", UnitType="LENGTHUNIT", Name="METRE")],
    )
    origin = f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0, 0.0))
    axis = f.create_entity("IfcAxis2Placement3D", Location=origin)
    context = f.create_entity(
        "IfcGeometricRepresentationContext",
        ContextType="Model",
        CoordinateSpaceDimension=3,
        Precision=1e-5,
        WorldCoordinateSystem=axis,
    )
    project.RepresentationContexts = [context]
    site = f.create_entity("IfcSite", GlobalId=ifcopenshell.guid.new(), Name="Site")
    f.create_entity(
        "IfcRelAggregates",
        GlobalId=ifcopenshell.guid.new(),
        RelatingObject=project,
        RelatedObjects=[site],
    )
    return f, site


@pytest.fixture
def model(tmp_path) -> _Model:
    return _Model(tmp_path)


def _polylines(model: _Model, guid: str) -> list[Polyline]:
    found = []
    for kind, content, _name in model.displayed(guid):
        if kind == "polyline":
            found.append(decode(content))
    return found


def test_each_curve_representation_of_a_product_is_shown(model):
    reps = [
        model.representation(
            "Body", "Curve3D", [model.polyline((0, y, 0), (1000, y, 0))]
        )
        for y in (0.0, 1000.0, 2000.0)
    ]
    product = model.product("IfcBuildingElementProxy", reps)
    job = model.run()

    assert job.curve_geometries_count == 3
    assert len(_polylines(model, product.GlobalId)) == 3


def _curve_set(model: _Model, items: list):
    return model.representation(
        "FootPrint",
        "GeometricCurveSet",
        [model.f.create_entity("IfcGeometricCurveSet", Elements=items)],
    )


def test_ordinary_lines_arrive_beside_a_full_circle(model):
    drawing = _curve_set(
        model,
        [
            model.polyline((0, 0, 0), (2000, 0, 0)),
            model.polyline((0, 1000, 0), (2000, 1000, 0)),
            model.circle(),
        ],
    )
    product = model.product("IfcBuildingElementProxy", [drawing])
    model.run()

    lines = _polylines(model, product.GlobalId)
    assert len(lines) == 3
    lengths = sorted(
        max(line.value[0::3])
        - min(line.value[0::3])
        + max(line.value[1::3])
        - min(line.value[1::3])
        for line in lines
    )
    assert lengths[0] == pytest.approx(2.0)
    assert lengths[1] == pytest.approx(2.0)


def test_ordinary_lines_arrive_beside_an_untrimmed_line(model):
    drawing = _curve_set(
        model,
        [
            model.polyline((0, 0, 0), (2000, 0, 0)),
            model.polyline((0, 1000, 0), (2000, 1000, 0)),
            model.untrimmed_line(),
        ],
    )
    product = model.product("IfcBuildingElementProxy", [drawing])
    model.run()

    lines = _polylines(model, product.GlobalId)
    assert len(lines) == 2
    for line in lines:
        assert max(abs(v) for v in line.value) < 10


def test_a_full_circle_alone_is_shown(model):
    product = model.product(
        "IfcBuildingElementProxy", [_curve_set(model, [model.circle()])]
    )
    model.run()

    assert len(_polylines(model, product.GlobalId)) == 1


def test_a_lone_untrimmed_line_is_left_out(model):
    product = model.product(
        "IfcBuildingElementProxy", [_curve_set(model, [model.untrimmed_line()])]
    )
    model.run()

    assert _polylines(model, product.GlobalId) == []


def test_a_grid_keeps_axis_names_when_one_axis_is_a_circle(model):
    one = model.polyline((0, 0, 0), (0, 9000, 0))
    two = model.polyline((3000, 0, 0), (3000, 9000, 0))
    circle = model.circle(2000)
    drawing = _curve_set(model, [one, two, circle])
    grid = api.run("root.create_entity", model.f, ifc_class="IfcGrid")
    api.run("geometry.edit_object_placement", model.f, product=grid, matrix=None)
    grid.UAxes = [
        model.f.create_entity(
            "IfcGridAxis", AxisTag="1.1", AxisCurve=one, SameSense=True
        ),
        model.f.create_entity(
            "IfcGridAxis", AxisTag="2", AxisCurve=two, SameSense=True
        ),
    ]
    grid.VAxes = [
        model.f.create_entity(
            "IfcGridAxis", AxisTag="C", AxisCurve=circle, SameSense=True
        )
    ]
    grid.Representation = model.f.create_entity(
        "IfcProductDefinitionShape", Representations=[drawing]
    )
    api.run(
        "spatial.assign_container",
        model.f,
        products=[grid],
        relating_structure=model.container,
    )
    model.run()

    labels = [name for _kind, _content, name in model.displayed(grid.GlobalId)]
    assert labels == [
        "Grid axis 1 of U (" + labels[0].split("(")[1],
        "Grid axis 2 of U (" + labels[1].split("(")[1],
        "Grid axis 1 of V (" + labels[2].split("(")[1],
    ]
    assert labels[0].endswith(" - 1.1")
    assert labels[1].endswith(" - 2")
    assert labels[2].endswith(" - C")


def test_a_meshed_wall_still_hides_axis_and_footprint(model):
    cube = model.f.by_guid(CUBE_GUID)
    body = cube.Representation.Representations[0]
    axis = model.representation(
        "Axis", "Curve2D", [model.polyline((0, 0, 0), (0, 0, 3000))]
    )
    foot = model.representation(
        "FootPrint", "Curve2D", [model.polyline((0, 0, 0), (1000, 0, 0))]
    )
    wall = model.product("IfcWall", [body, axis, foot])
    model.run()

    kinds = [kind for kind, _content, _name in model.displayed(wall.GlobalId)]
    assert kinds == ["mesh"]


def test_a_wall_whose_body_fails_still_hides_axis_and_footprint(model):
    empty_body = model.representation("Body", "SweptSolid", [])
    axis = model.representation(
        "Axis", "Curve2D", [model.polyline((0, 0, 0), (0, 0, 3000))]
    )
    foot = model.representation(
        "FootPrint", "Curve2D", [model.polyline((0, 0, 0), (1000, 0, 0))]
    )
    wall = model.product("IfcWall", [empty_body, axis, foot])
    model.run()

    assert model.displayed(wall.GlobalId) == []


def test_a_trimmed_line_still_arrives(model):
    direction = model.f.create_entity(
        "IfcVector",
        Orientation=model.f.create_entity(
            "IfcDirection", DirectionRatios=(1.0, 0.0, 0.0)
        ),
        Magnitude=1.0,
    )
    basis = model.f.create_entity(
        "IfcLine", Pnt=model.point(0.0, 0.0, 0.0), Dir=direction
    )
    trimmed = model.f.create_entity(
        "IfcTrimmedCurve",
        BasisCurve=basis,
        Trim1=[model.point(0.0, 0.0, 0.0)],
        Trim2=[model.point(2000.0, 0.0, 0.0)],
        SenseAgreement=True,
        MasterRepresentation="CARTESIAN",
    )
    product = model.product("IfcBuildingElementProxy", [_curve_set(model, [trimmed])])
    model.run()

    lines = _polylines(model, product.GlobalId)
    assert len(lines) == 1
    assert max(abs(v) for v in lines[0].value) < 10


def test_a_line_at_six_million_metres_is_kept(model):
    drawing = _curve_set(
        model,
        [model.polyline((6_000_000_000, 0, 0), (6_000_002_000, 0, 0))],
    )
    product = model.product("IfcBuildingElementProxy", [drawing])
    model.run()

    lines = _polylines(model, product.GlobalId)
    assert len(lines) == 1
    assert max(lines[0].value[0::3]) == pytest.approx(6_000_002.0)


def test_a_line_at_sixty_million_metres_is_kept(model):
    drawing = _curve_set(
        model,
        [model.polyline((60_500_000_000, 0, 0), (60_500_002_000, 0, 0))],
    )
    product = model.product("IfcBuildingElementProxy", [drawing])
    model.run()

    lines = _polylines(model, product.GlobalId)
    assert len(lines) == 1
    assert max(lines[0].value[0::3]) == pytest.approx(60_500_002.0)


def test_a_line_beyond_a_hundred_thousand_kilometres_is_left_out(model, caplog):
    drawing = _curve_set(
        model,
        [model.polyline((200_000_000_000, 0, 0), (200_000_002_000, 0, 0))],
    )
    product = model.product("IfcBuildingElementProxy", [drawing])
    with caplog.at_level("WARNING"):
        model.run()

    assert _polylines(model, product.GlobalId) == []
    assert "Left out 1 line" in caplog.text


def test_a_placed_line_beyond_a_hundred_thousand_kilometres_is_left_out(model, caplog):
    drawing = _curve_set(model, [model.polyline((0, 0, 0), (2000, 0, 0))])
    product = model.product("IfcBuildingElementProxy", [drawing])
    matrix = np.eye(4)
    matrix[0, 3] = 200_000_000.0
    api.run(
        "geometry.edit_object_placement",
        model.f,
        product=product,
        matrix=matrix,
    )
    with caplog.at_level("WARNING"):
        model.run()

    assert _polylines(model, product.GlobalId) == []
    assert "Left out 1 line" in caplog.text


def test_a_mapped_untrimmed_line_is_left_out(model):
    line = model.untrimmed_line()
    mapped_rep = model.representation("FootPrint", "Curve2D", [line])
    origin = model.f.create_entity(
        "IfcAxis2Placement3D", Location=model.point(0.0, 0.0, 0.0)
    )
    mapped = model.f.create_entity(
        "IfcMappedItem",
        MappingSource=model.f.create_entity(
            "IfcRepresentationMap",
            MappingOrigin=origin,
            MappedRepresentation=mapped_rep,
        ),
        MappingTarget=model.f.create_entity(
            "IfcCartesianTransformationOperator3D",
            LocalOrigin=model.point(0.0, 0.0, 0.0),
        ),
    )
    product = model.product(
        "IfcBuildingElementProxy",
        [model.representation("Body", "MappedRepresentation", [mapped])],
    )
    model.run()

    assert _polylines(model, product.GlobalId) == []


def test_a_file_that_holds_only_lines_imports(tmp_path):
    model = _Model(tmp_path, fixture=False)
    drawing = _curve_set(model, [model.polyline((0, 0, 0), (2000, 0, 0))])
    product = model.product("IfcBuildingElementProxy", [drawing])
    model.run()

    assert len(_polylines(model, product.GlobalId)) == 1


def test_a_plan_lines_only_file_imports_when_model_is_empty(tmp_path):
    model = _Model(tmp_path, fixture=False)
    plan_origin = model.f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0))
    plan = model.f.create_entity(
        "IfcGeometricRepresentationContext",
        ContextType="Plan",
        CoordinateSpaceDimension=2,
        Precision=1e-5,
        WorldCoordinateSystem=model.f.create_entity(
            "IfcAxis2Placement2D", Location=plan_origin
        ),
    )
    project = model.f.by_type("IfcProject")[0]
    project.RepresentationContexts = [*project.RepresentationContexts, plan]
    drawing = model.f.create_entity(
        "IfcShapeRepresentation",
        ContextOfItems=plan,
        RepresentationIdentifier="FootPrint",
        RepresentationType="Curve2D",
        Items=[
            model.f.create_entity(
                "IfcPolyline",
                Points=[
                    model.f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0)),
                    model.f.create_entity("IfcCartesianPoint", Coordinates=(2.0, 0.0)),
                ],
            )
        ],
    )
    product = model.product("IfcBuildingElementProxy", [drawing])
    model.run()

    assert len(_polylines(model, product.GlobalId)) == 1


def test_a_grid_whose_only_axis_is_a_circle_keeps_its_name(model):
    circle = model.circle(2000)
    drawing = _curve_set(model, [circle])
    grid = api.run("root.create_entity", model.f, ifc_class="IfcGrid")
    api.run("geometry.edit_object_placement", model.f, product=grid, matrix=None)
    grid.UAxes = []
    grid.VAxes = [
        model.f.create_entity(
            "IfcGridAxis", AxisTag="C", AxisCurve=circle, SameSense=True
        )
    ]
    grid.WAxes = []
    grid.Representation = model.f.create_entity(
        "IfcProductDefinitionShape", Representations=[drawing]
    )
    api.run(
        "spatial.assign_container",
        model.f,
        products=[grid],
        relating_structure=model.container,
    )
    model.run()

    labels = [name for _kind, _content, name in model.displayed(grid.GlobalId)]
    assert len(labels) == 1
    assert labels[0].startswith("Grid axis 1 of V (")
    assert labels[0].endswith(" - C")
