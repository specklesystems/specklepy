"""ENG-12521: a one-value enumerated property is kept in the imported bundle."""

from __future__ import annotations

import signal

import duckdb
import pytest

ifcopenshell = pytest.importorskip("ifcopenshell")

from speckleifc.importer import ImportJob  # noqa: E402

IMPORT_LIMIT_SECONDS = 60


class _NoProgress:
    def report(self, progress_message: str, progress: float | None) -> None:
        pass

    def should_report_progress(self) -> bool:
        return False


def _import_with_limit(job: ImportJob) -> None:
    def _expired(signum: int, frame: object) -> None:
        raise TimeoutError("IFC import exceeded the time limit")

    previous = signal.signal(signal.SIGALRM, _expired)
    signal.alarm(IMPORT_LIMIT_SECONDS)
    try:
        job.run()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def _axis(f, origin=(0.0, 0.0, 0.0)):
    return f.create_entity(
        "IfcAxis2Placement3D",
        Location=f.create_entity("IfcCartesianPoint", Coordinates=origin),
    )


def _made_up_file():
    f = ifcopenshell.file(schema="IFC4")
    project = f.create_entity(
        "IfcProject", GlobalId=ifcopenshell.guid.new(), Name="Project"
    )
    project.UnitsInContext = f.create_entity(
        "IfcUnitAssignment",
        Units=[f.create_entity("IfcSIUnit", UnitType="LENGTHUNIT", Name="METRE")],
    )
    wcs = _axis(f)
    model = f.create_entity(
        "IfcGeometricRepresentationContext",
        ContextType="Model",
        CoordinateSpaceDimension=3,
        Precision=1e-6,
        WorldCoordinateSystem=wcs,
    )
    project.RepresentationContexts = [model]
    site = f.create_entity("IfcSite", GlobalId=ifcopenshell.guid.new(), Name="Site")
    f.create_entity(
        "IfcRelAggregates",
        GlobalId=ifcopenshell.guid.new(),
        RelatingObject=project,
        RelatedObjects=[site],
    )
    profile = f.create_entity(
        "IfcRectangleProfileDef",
        ProfileType="AREA",
        Position=f.create_entity(
            "IfcAxis2Placement2D",
            Location=f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0)),
        ),
        XDim=1.0,
        YDim=0.2,
    )
    solid = f.create_entity(
        "IfcExtrudedAreaSolid",
        SweptArea=profile,
        Position=_axis(f),
        ExtrudedDirection=f.create_entity(
            "IfcDirection", DirectionRatios=(0.0, 0.0, 1.0)
        ),
        Depth=2.0,
    )
    body = f.create_entity(
        "IfcShapeRepresentation",
        ContextOfItems=model,
        RepresentationIdentifier="Body",
        RepresentationType="SweptSolid",
        Items=[solid],
    )
    wall = f.create_entity(
        "IfcWall",
        GlobalId=ifcopenshell.guid.new(),
        Name="Wall",
        ObjectPlacement=f.create_entity(
            "IfcLocalPlacement", RelativePlacement=_axis(f)
        ),
        Representation=f.create_entity(
            "IfcProductDefinitionShape", Representations=[body]
        ),
    )
    f.create_entity(
        "IfcRelContainedInSpatialStructure",
        GlobalId=ifcopenshell.guid.new(),
        RelatingStructure=site,
        RelatedElements=[wall],
    )
    kind = f.create_entity(
        "IfcWallType",
        GlobalId=ifcopenshell.guid.new(),
        Name="WallType",
        PredefinedType="STANDARD",
    )
    f.create_entity(
        "IfcRelDefinesByType",
        GlobalId=ifcopenshell.guid.new(),
        RelatedObjects=[wall],
        RelatingType=kind,
    )
    occurrence = f.create_entity(
        "IfcPropertySet",
        GlobalId=ifcopenshell.guid.new(),
        Name="Pset_WallCommon",
        HasProperties=[
            f.create_entity(
                "IfcPropertyEnumeratedValue",
                Name="Status",
                EnumerationValues=[f.create_entity("IfcLabel", "NEW")],
            ),
            f.create_entity(
                "IfcPropertyListValue",
                Name="Tags",
                ListValues=[f.create_entity("IfcLabel", "A")],
            ),
            f.create_entity(
                "IfcPropertyListValue",
                Name="Width",
                ListValues=[f.create_entity("IfcLengthMeasure", 1500.0)],
                Unit=f.create_entity(
                    "IfcSIUnit",
                    UnitType="LENGTHUNIT",
                    Prefix="MILLI",
                    Name="METRE",
                ),
            ),
            f.create_entity(
                "IfcPropertyEnumeratedValue",
                Name="Choices",
                EnumerationValues=[
                    f.create_entity("IfcLabel", "NEW"),
                    f.create_entity("IfcLabel", "EXISTING"),
                ],
            ),
        ],
    )
    f.create_entity(
        "IfcRelDefinesByProperties",
        GlobalId=ifcopenshell.guid.new(),
        RelatedObjects=[wall],
        RelatingPropertyDefinition=occurrence,
    )
    kind.HasPropertySets = [
        f.create_entity(
            "IfcPropertySet",
            GlobalId=ifcopenshell.guid.new(),
            Name="Pset_WallCommon",
            HasProperties=[
                f.create_entity(
                    "IfcPropertyEnumeratedValue",
                    Name="Status",
                    EnumerationValues=[f.create_entity("IfcLabel", "EXISTING")],
                ),
                f.create_entity(
                    "IfcPropertyListValue",
                    Name="Tags",
                    ListValues=[f.create_entity("IfcLabel", "B")],
                ),
            ],
        )
    ]
    return f


def test_the_bundle_keeps_a_one_value_enum_on_the_element_and_its_type(tmp_path):
    _import_with_limit(ImportJob(_made_up_file(), str(tmp_path), "enum", _NoProgress()))

    found = duckdb.execute(
        f"""
        SELECT p.path, e.value_string, e.value_double, e.unit
        FROM '{tmp_path}/enum.eav.eav.parquet' e
        JOIN '{tmp_path}/enum.eav.paths.parquet' p USING (path_index)
        WHERE p.path LIKE 'properties.%Pset_WallCommon%'
        """
    ).fetchall()
    rows = {path: (text, number, unit) for path, text, number, unit in found}

    assert rows["properties.Property Sets.Pset_WallCommon.Status"] == (
        "NEW",
        None,
        None,
    )
    assert rows["properties.Element Type Property Sets.Pset_WallCommon.Status"] == (
        "EXISTING",
        None,
        None,
    )
    assert rows["properties.Property Sets.Pset_WallCommon.Tags"][0] == "A"
    assert rows["properties.Element Type Property Sets.Pset_WallCommon.Tags"][0] == "B"
    width = rows["properties.Property Sets.Pset_WallCommon.Width"]
    assert width[1] == 1500.0
    assert width[2] == "Millimetre"
    assert "properties.Property Sets.Pset_WallCommon.Choices" not in rows
