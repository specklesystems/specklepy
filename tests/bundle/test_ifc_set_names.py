"""ENG-12365: a set whose name holds a dot stores that name on the model table."""

from __future__ import annotations

import signal
from pathlib import Path

import duckdb
import pytest

ifcopenshell = pytest.importorskip("ifcopenshell")

from speckleifc.ifc_geometry_processing import open_ifc  # noqa: E402
from speckleifc.importer import ImportJob  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "cube_with_distribution_system.ifc"
CUBE_GUID = "18CFESN5fCsuplarC$2Ulg"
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


def _add_pset(f, product, name: str, properties: list) -> None:
    pset = f.create_entity(
        "IfcPropertySet",
        GlobalId=ifcopenshell.guid.new(),
        Name=name,
        HasProperties=properties,
    )
    f.create_entity(
        "IfcRelDefinesByProperties",
        GlobalId=ifcopenshell.guid.new(),
        RelatedObjects=[product],
        RelatingPropertyDefinition=pset,
    )


def _single(f, name: str, value: str):
    return f.create_entity(
        "IfcPropertySingleValue",
        Name=name,
        NominalValue=f.create_entity("IfcLabel", value),
    )


def _set_name_rows(out: Path, base: str) -> dict[str, str | None]:
    rows = duckdb.execute(
        f"""
        SELECT path, value_string
        FROM '{out}/{base}.eav.model.parquet'
        WHERE path LIKE 'ifc.setName.%'
        """
    ).fetchall()
    return {path: value for path, value in rows}


def test_a_set_name_with_a_dot_is_stored(tmp_path):
    f = open_ifc(str(FIXTURE))
    cube = f.by_guid(CUBE_GUID)
    _add_pset(f, cube, "ACME.v2", [_single(f, "Owner", "Ann")])
    _add_pset(f, cube, "Stock", [_single(f, "Mark", "A-1")])

    _import_with_limit(ImportJob(f, str(tmp_path), "sets", _NoProgress()))
    rows = _set_name_rows(tmp_path, "sets")
    paths = {
        path
        for (path,) in duckdb.execute(
            f"SELECT path FROM '{tmp_path}/sets.eav.paths.parquet'"
        ).fetchall()
    }

    assert "properties.Property Sets.ACME.v2.Owner" in paths
    assert rows["ifc.setName.properties.Property Sets.ACME.v2"] == "ACME.v2"
    assert "ifc.setName.properties.Property Sets.Stock" not in rows


def test_a_plain_file_writes_no_set_name_row(tmp_path):
    f = open_ifc(str(FIXTURE))
    _import_with_limit(ImportJob(f, str(tmp_path), "sets", _NoProgress()))
    assert _set_name_rows(tmp_path, "sets") == {}


def test_a_quantity_set_name_with_a_dot_is_stored(tmp_path):
    f = open_ifc(str(FIXTURE))
    cube = f.by_guid(CUBE_GUID)
    quantity = f.create_entity(
        "IfcQuantityLength",
        Name="Length",
        LengthValue=1.0,
    )
    qset = f.create_entity(
        "IfcElementQuantity",
        GlobalId=ifcopenshell.guid.new(),
        Name="Qto.Wall",
        Quantities=[quantity],
    )
    f.create_entity(
        "IfcRelDefinesByProperties",
        GlobalId=ifcopenshell.guid.new(),
        RelatedObjects=[cube],
        RelatingPropertyDefinition=qset,
    )

    _import_with_limit(ImportJob(f, str(tmp_path), "sets", _NoProgress()))
    rows = _set_name_rows(tmp_path, "sets")
    assert rows["ifc.setName.properties.Quantities.Qto.Wall"] == "Qto.Wall"
