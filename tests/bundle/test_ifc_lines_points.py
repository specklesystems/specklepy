"""IFC curve and point import: ENG-12411, 12412, 12441, 12367, 12372, 12368."""

from __future__ import annotations

import signal
from pathlib import Path

import duckdb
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
