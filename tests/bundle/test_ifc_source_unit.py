"""The length unit of the source file, stored once per model (ENG-12457)."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

api = pytest.importorskip("ifcopenshell.api")  # requires the [speckleifc] extra

from speckleifc.ifc_geometry_processing import open_ifc  # noqa: E402
from speckleifc.importer import ImportJob  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "cube_with_distribution_system.ifc"
BASE = "unit"


class _NoProgress:
    def report(self, progress_message: str, progress: float | None) -> None:
        pass

    def should_report_progress(self) -> bool:
        return False


def _import(f, out: Path) -> tuple[dict, list[float]]:
    ImportJob(f, str(out), BASE, _NoProgress()).run()
    rows = duckdb.sql(
        f"SELECT path, value_string, value_double "
        f"FROM read_parquet('{out}/{BASE}.eav.model.parquet') "
        f"WHERE path LIKE 'sourceFile.%'"
    ).fetchall()
    levels = duckdb.sql(
        f"SELECT elevation FROM read_parquet('{out}/{BASE}.envelope.nodes.parquet') "
        f"WHERE elevation IS NOT NULL"
    ).fetchall()
    return {path: text or number for path, text, number in rows}, [z for (z,) in levels]


def _set_length_unit(f, unit) -> None:
    assignment = f.by_type("IfcUnitAssignment")[0]
    others = [u for u in assignment.Units if u.UnitType != "LENGTHUNIT"]
    assignment.Units = [*others, unit] if unit else others


def _of_size(f, name: str, metres: float):
    metre = f.create_entity("IfcSIUnit", UnitType="LENGTHUNIT", Name="METRE")
    return f.create_entity(
        "IfcConversionBasedUnit",
        Dimensions=f.create_entity("IfcDimensionalExponents", 1, 0, 0, 0, 0, 0, 0),
        UnitType="LENGTHUNIT",
        Name=name,
        ConversionFactor=f.create_entity(
            "IfcMeasureWithUnit",
            ValueComponent=f.create_entity("IfcLengthMeasure", metres),
            UnitComponent=metre,
        ),
    )


def test_an_elevation_keeps_its_number_and_the_model_has_its_unit(tmp_path):
    f = open_ifc(str(FIXTURE))
    _set_length_unit(
        f,
        f.create_entity(
            "IfcSIUnit", UnitType="LENGTHUNIT", Name="METRE", Prefix="MILLI"
        ),
    )
    storey = api.run("root.create_entity", f, ifc_class="IfcBuildingStorey", name="1")
    storey.Elevation = 3000.0
    api.run(
        "aggregate.assign_object",
        f,
        products=[storey],
        relating_object=f.by_type("IfcProject")[0],
    )
    api.run(
        "spatial.assign_container",
        f,
        products=f.by_type("IfcElement")[:1],
        relating_structure=storey,
    )
    assert _import(f, tmp_path) == ({"sourceFile.units": "mm"}, [3000.0])


@pytest.mark.parametrize(
    ("name", "metres", "stored"),
    [
        ("FOOT", 0.3048, {"sourceFile.units": "ft"}),
        ("US SURVEY FOOT", 0.3048, {"sourceFile.units": "US survey foot"}),
        ("YARD", 0.9144, {"sourceFile.metresPerUnit": 0.9144}),
    ],
)
def test_a_unit_is_stored_by_its_name_or_its_size(tmp_path, name, metres, stored):
    f = open_ifc(str(FIXTURE))
    _set_length_unit(f, _of_size(f, name, metres))
    assert _import(f, tmp_path)[0] == stored


def test_a_file_without_a_length_unit_is_imported_without_one(tmp_path, caplog):
    f = open_ifc(str(FIXTURE))
    _set_length_unit(f, None)
    assert _import(f, tmp_path)[0] == {}
    assert "no known length unit" in caplog.text


def test_of_two_length_units_the_one_of_the_geometry_is_stored(tmp_path):
    f = open_ifc(str(FIXTURE))
    foot = _of_size(f, "FOOT", 0.3048)
    millimetre = f.create_entity(
        "IfcSIUnit", UnitType="LENGTHUNIT", Name="METRE", Prefix="MILLI"
    )
    f.by_type("IfcUnitAssignment")[0].Units = [millimetre, foot]
    assert _import(f, tmp_path)[0] == {"sourceFile.units": "ft"}
