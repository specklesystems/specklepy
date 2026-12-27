"""ENG-12349: the IFC type of a single-value property is stored once per eav path."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

ifcopenshell = pytest.importorskip("ifcopenshell")

import ifcopenshell.api as api  # noqa: E402

from speckleifc.ifc_geometry_processing import open_ifc  # noqa: E402
from speckleifc.importer import ImportJob  # noqa: E402
from tests.bundle.time_limit import time_limit  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "cube_with_distribution_system.ifc"
CUBE_GUID = "18CFESN5fCsuplarC$2Ulg"
BUILDING_GUID = "1fOYmUWu5FGA6WZZJzE67P"


class _NoProgress:
    def report(self, progress_message: str, progress: float | None) -> None:
        pass

    def should_report_progress(self) -> bool:
        return False


def _import_with_limit(job: ImportJob) -> None:
    with time_limit():
        job.run()


def _file():
    return open_ifc(str(FIXTURE))


def _add_pset(f, product, name: str, properties: list) -> None:
    pset = f.create_entity(
        "IfcPropertySet",
        GlobalId=ifcopenshell.guid.new(),
        Name=name,
        HasProperties=properties,
    )
    if product.is_a("IfcTypeObject"):
        existing = list(product.HasPropertySets or [])
        existing.append(pset)
        product.HasPropertySets = existing
        return
    f.create_entity(
        "IfcRelDefinesByProperties",
        GlobalId=ifcopenshell.guid.new(),
        RelatedObjects=[product],
        RelatingPropertyDefinition=pset,
    )


def _single(f, name: str, measure: str, value):
    return f.create_entity(
        "IfcPropertySingleValue",
        Name=name,
        NominalValue=f.create_entity(measure, value),
    )


def _model_rows(out: Path, base: str) -> dict[str, str | None]:
    rows = duckdb.execute(
        f"""
        SELECT path, value_string
        FROM '{out}/{base}.eav.model.parquet'
        WHERE path LIKE 'ifc.valueType.%'
        """
    ).fetchall()
    return {path: value for path, value in rows}


def _eav_paths(out: Path, base: str) -> set[str]:
    rows = duckdb.execute(
        f"SELECT path FROM '{out}/{base}.eav.paths.parquet'"
    ).fetchall()
    return {path for (path,) in rows}


def _import(f, tmp_path: Path, base: str = "types") -> Path:
    _import_with_limit(ImportJob(f, str(tmp_path), base, _NoProgress()))
    return tmp_path


def test_an_identifier_and_a_length_keep_their_ifc_types(tmp_path):
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    millimetre = f.create_entity(
        "IfcSIUnit", UnitType="LENGTHUNIT", Prefix="MILLI", Name="METRE"
    )
    f.by_type("IfcProject")[0].UnitsInContext = f.create_entity(
        "IfcUnitAssignment", [millimetre]
    )
    _add_pset(
        f,
        cube,
        "Stock",
        [
            _single(f, "Mark", "IfcIdentifier", "A-1"),
            _single(f, "Width", "IfcLengthMeasure", 1500.0),
            _single(f, "Note", "IfcLabel", "hello"),
        ],
    )

    out = _import(f, tmp_path)
    rows = _model_rows(out, "types")
    paths = _eav_paths(out, "types")

    assert "properties.Property Sets.Stock.Mark" in paths
    assert rows["ifc.valueType.properties.Property Sets.Stock.Mark"] == "IfcIdentifier"
    width = rows["ifc.valueType.properties.Property Sets.Stock.Width"]
    assert width == "IfcLengthMeasure"
    assert rows["ifc.valueType.properties.Property Sets.Stock.Note"] == "IfcLabel"


def test_a_type_property_uses_the_element_type_path(tmp_path):
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    kind = api.run("root.create_entity", f, ifc_class="IfcBuildingElementProxyType")
    api.run("type.assign_type", f, related_objects=[cube], relating_type=kind)
    _add_pset(f, kind, "Kind", [_single(f, "Code", "IfcIdentifier", "K1")])

    out = _import(f, tmp_path)
    rows = _model_rows(out, "types")
    paths = _eav_paths(out, "types")

    path = "properties.Element Type Property Sets.Kind.Code"
    assert path in paths
    assert rows[f"ifc.valueType.{path}"] == "IfcIdentifier"


def test_a_list_or_enumerated_value_gets_no_type_row(tmp_path):
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    listed = f.create_entity(
        "IfcPropertyListValue",
        Name="Tags",
        ListValues=[f.create_entity("IfcLabel", "a")],
    )
    enumerated = f.create_entity(
        "IfcPropertyEnumeratedValue",
        Name="Finish",
        EnumerationValues=[f.create_entity("IfcLabel", "Paint")],
    )
    _add_pset(
        f,
        cube,
        "Stock",
        [listed, enumerated, _single(f, "Mark", "IfcIdentifier", "A-1")],
    )

    rows = _model_rows(_import(f, tmp_path), "types")
    assert rows["ifc.valueType.properties.Property Sets.Stock.Mark"] == "IfcIdentifier"
    assert "ifc.valueType.properties.Property Sets.Stock.Tags" not in rows
    assert "ifc.valueType.properties.Property Sets.Stock.Finish" not in rows


def _mark_values(out: Path, base: str) -> set[str]:
    rows = duckdb.execute(
        f"""
        SELECT e.value_string
        FROM '{out}/{base}.eav.eav.parquet' e
        JOIN '{out}/{base}.eav.paths.parquet' p USING (path_index)
        WHERE p.path = 'properties.Property Sets.Stock.Mark'
        """
    ).fetchall()
    return {value for (value,) in rows}


def test_two_types_keep_the_first_type_met(tmp_path):
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    building = f.by_guid(BUILDING_GUID)
    _add_pset(
        f,
        building,
        "Stock",
        [_single(f, "Mark", "IfcLabel", "B-2")],
    )
    _add_pset(
        f,
        cube,
        "Stock",
        [_single(f, "Mark", "IfcIdentifier", "A-1")],
    )

    out = _import(f, tmp_path)
    rows = _model_rows(out, "types")
    assert rows["ifc.valueType.properties.Property Sets.Stock.Mark"] == "IfcLabel"
    assert _mark_values(out, "types") == {"A-1", "B-2"}


def test_the_reversed_order_keeps_the_other_first_type(tmp_path):
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    building = f.by_guid(BUILDING_GUID)
    _add_pset(
        f,
        building,
        "Stock",
        [_single(f, "Mark", "IfcIdentifier", "B-2")],
    )
    _add_pset(
        f,
        cube,
        "Stock",
        [_single(f, "Mark", "IfcLabel", "A-1")],
    )

    out = _import(f, tmp_path)
    rows = _model_rows(out, "types")
    assert rows["ifc.valueType.properties.Property Sets.Stock.Mark"] == "IfcIdentifier"
    assert _mark_values(out, "types") == {"A-1", "B-2"}


def test_a_second_import_keeps_the_same_first_type(tmp_path):
    def build():
        f = _file()
        cube = f.by_guid(CUBE_GUID)
        building = f.by_guid(BUILDING_GUID)
        _add_pset(f, building, "Stock", [_single(f, "Mark", "IfcLabel", "B-2")])
        _add_pset(f, cube, "Stock", [_single(f, "Mark", "IfcIdentifier", "A-1")])
        return f

    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    rows_a = _model_rows(_import(build(), first), "types")
    rows_b = _model_rows(_import(build(), second), "types")
    path = "ifc.valueType.properties.Property Sets.Stock.Mark"
    assert rows_a[path] == "IfcLabel"
    assert rows_b[path] == rows_a[path]


def test_a_repeated_set_name_keeps_the_last_set_type(tmp_path):
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    _add_pset(f, cube, "Same", [_single(f, "Mark", "IfcLabel", "first")])
    _add_pset(f, cube, "Same", [_single(f, "Mark", "IfcIdentifier", "second")])

    out = _import(f, tmp_path)
    rows = _model_rows(out, "types")
    value = duckdb.execute(
        f"""
        SELECT e.value_string
        FROM '{out}/types.eav.eav.parquet' e
        JOIN '{out}/types.eav.paths.parquet' p USING (path_index)
        WHERE p.path = 'properties.Property Sets.Same.Mark'
        """
    ).fetchone()

    assert value == ("second",)
    assert rows["ifc.valueType.properties.Property Sets.Same.Mark"] == "IfcIdentifier"


def test_a_property_name_with_a_dot_uses_the_full_eav_path(tmp_path):
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    _add_pset(f, cube, "Stock", [_single(f, "Foo.Bar", "IfcLabel", "x")])

    out = _import(f, tmp_path)
    rows = _model_rows(out, "types")
    assert "properties.Property Sets.Stock.Foo.Bar" in _eav_paths(out, "types")
    assert rows["ifc.valueType.properties.Property Sets.Stock.Foo.Bar"] == "IfcLabel"


def test_sets_of_the_same_name_keep_their_own_types(tmp_path):
    f = _file()
    cube = f.by_guid(CUBE_GUID)
    _add_pset(f, cube, "Twice", [_single(f, "Mark", "IfcLabel", "A")])
    _add_pset(f, cube, "Twice", [_single(f, "Mark", "IfcIdentifier", "B")])

    rows = _model_rows(_import(f, tmp_path), "types")

    twice = "ifc.valueType.properties.Property Sets.Twice"
    assert rows[f"{twice} (2).Mark"] == "IfcLabel"
    assert rows[f"{twice}.Mark"] == "IfcIdentifier"


def test_an_enumerated_value_takes_the_type_of_a_single_value_away(tmp_path):
    f = _file()
    enumerated = f.create_entity(
        "IfcPropertyEnumeratedValue",
        Name="Mark",
        EnumerationValues=[f.create_entity("IfcInteger", 5)],
    )
    single = _single(f, "Mark", "IfcLabel", "A")
    _add_pset(f, f.by_guid(CUBE_GUID), "Mixed", [single, enumerated])

    rows = _model_rows(_import(f, tmp_path), "types")

    assert "ifc.valueType.properties.Property Sets.Mixed.Mark" not in rows
