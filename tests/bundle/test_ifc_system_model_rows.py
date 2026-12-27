"""ENG-12351: the source name, class and predefined type of an IFC system
are stored on the model table, keyed by the container node id.
"""

from __future__ import annotations

import signal
from pathlib import Path

import duckdb
import pytest

ifcopenshell = pytest.importorskip("ifcopenshell")

from speckleifc.converter.node import MEP_SYSTEM_SUBTYPE  # noqa: E402
from speckleifc.ifc_geometry_processing import open_ifc  # noqa: E402
from speckleifc.importer import ImportJob  # noqa: E402
from specklepy.bundle.spec import NodeKind  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "cube_with_distribution_system.ifc"
SYSTEM_GUID = "1EXXO5mlv2GQbM_kriwNSo"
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


def _system_container(out: Path, base: str) -> tuple[int, str, str]:
    row = duckdb.execute(
        f"""
        SELECT id, name, subtype
        FROM '{out}/{base}.envelope.nodes.parquet'
        WHERE kind = {int(NodeKind.CONTAINER)} AND subtype = ?
        """,
        [MEP_SYSTEM_SUBTYPE],
    ).fetchone()
    assert row is not None
    return int(row[0]), str(row[1]), str(row[2])


def _model_rows(out: Path, base: str) -> dict[str, str | None]:
    rows = duckdb.execute(
        f"""
        SELECT path, value_string
        FROM '{out}/{base}.eav.model.parquet'
        WHERE path LIKE 'ifc.system.%'
        """
    ).fetchall()
    return {path: value for path, value in rows}


def test_a_named_system_stores_its_source_name_class_and_predefined_type(tmp_path):
    _import_with_limit(
        ImportJob(open_ifc(str(FIXTURE)), str(tmp_path), "named", _NoProgress())
    )

    container_id, display, subtype = _system_container(tmp_path, "named")
    rows = _model_rows(tmp_path, "named")

    assert display == "HVAC Supply (AIRCONDITIONING)"
    assert subtype == MEP_SYSTEM_SUBTYPE
    assert rows[f"ifc.system.{container_id}.name"] == "HVAC Supply"
    assert rows[f"ifc.system.{container_id}.class"] == "IfcDistributionSystem"
    assert rows[f"ifc.system.{container_id}.predefinedType"] == "AIRCONDITIONING"
    assert f"ifc.system.{container_id}.objectType" not in rows
    assert set(rows) == {
        f"ifc.system.{container_id}.name",
        f"ifc.system.{container_id}.class",
        f"ifc.system.{container_id}.predefinedType",
    }


def test_a_system_with_no_name_writes_no_name_row(tmp_path):
    ifc_file = open_ifc(str(FIXTURE))
    ifc_file.by_guid(SYSTEM_GUID).Name = None

    _import_with_limit(ImportJob(ifc_file, str(tmp_path), "unnamed", _NoProgress()))

    container_id, display, _subtype = _system_container(tmp_path, "unnamed")
    rows = _model_rows(tmp_path, "unnamed")

    assert display == f"{SYSTEM_GUID} (AIRCONDITIONING)"
    assert f"ifc.system.{container_id}.name" not in rows
    assert rows[f"ifc.system.{container_id}.class"] == "IfcDistributionSystem"
    assert rows[f"ifc.system.{container_id}.predefinedType"] == "AIRCONDITIONING"


def test_a_system_stores_object_type_when_the_source_has_one(tmp_path):
    ifc_file = open_ifc(str(FIXTURE))
    system = ifc_file.by_guid(SYSTEM_GUID)
    system.PredefinedType = "USERDEFINED"
    system.ObjectType = "Supply air"

    _import_with_limit(ImportJob(ifc_file, str(tmp_path), "object", _NoProgress()))

    container_id, _display, _subtype = _system_container(tmp_path, "object")
    rows = _model_rows(tmp_path, "object")

    assert rows[f"ifc.system.{container_id}.predefinedType"] == "USERDEFINED"
    assert rows[f"ifc.system.{container_id}.objectType"] == "Supply air"


def test_a_system_with_no_predefined_type_writes_no_predefined_type_row(tmp_path):
    ifc_file = open_ifc(str(FIXTURE))
    ifc_file.by_guid(SYSTEM_GUID).PredefinedType = None

    _import_with_limit(ImportJob(ifc_file, str(tmp_path), "notype", _NoProgress()))

    container_id, display, _subtype = _system_container(tmp_path, "notype")
    rows = _model_rows(tmp_path, "notype")

    assert display == "HVAC Supply"
    assert rows[f"ifc.system.{container_id}.name"] == "HVAC Supply"
    assert rows[f"ifc.system.{container_id}.class"] == "IfcDistributionSystem"
    assert f"ifc.system.{container_id}.predefinedType" not in rows


def test_two_relations_to_the_same_system_write_each_row_once(tmp_path):
    ifc_file = open_ifc(str(FIXTURE))
    system = ifc_file.by_guid(SYSTEM_GUID)
    cube = ifc_file.by_guid("18CFESN5fCsuplarC$2Ulg")
    ifc_file.create_entity(
        "IfcRelAssignsToGroup",
        GlobalId=ifcopenshell.guid.new(),
        RelatedObjects=[cube],
        RelatingGroup=system,
    )

    _import_with_limit(ImportJob(ifc_file, str(tmp_path), "twice", _NoProgress()))

    container_id, _display, _subtype = _system_container(tmp_path, "twice")
    paths = [
        path
        for (path,) in duckdb.execute(
            f"""
            SELECT path FROM '{tmp_path}/twice.eav.model.parquet'
            WHERE path LIKE 'ifc.system.%'
            """
        ).fetchall()
    ]

    assert paths.count(f"ifc.system.{container_id}.name") == 1
    assert paths.count(f"ifc.system.{container_id}.class") == 1
    assert paths.count(f"ifc.system.{container_id}.predefinedType") == 1
