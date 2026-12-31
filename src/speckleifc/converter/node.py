"""Node-kind managers (the ``nodes`` namespace): one manager per node concern —
materials, definitions, levels, systems and groups — each writing through the
:class:`BundleBuilder`."""

from __future__ import annotations

import hashlib
import logging
import struct
from collections import defaultdict
from typing import Any, cast

from ifcopenshell.entity_instance import entity_instance
from ifcopenshell.geom import file
from ifcopenshell.ifcopenshell_wrapper import Triangulation

from speckleifc.converter.geometry import (
    CurveDrawing,
    curve_ids,
    curves_to_speckle,
    drawing_reach,
    geometry_to_speckle,
    keeps_every_line,
    mapped_curve_colours,
)
from speckleifc.converter.grid import label_grid_lines
from speckleifc.converter.points import default_point_material
from specklepy.bundle import sgeo
from specklepy.bundle.builder import (
    BundleBuilder,
    BundleDefinition,
    BundleLevel,
    BundleMaterial,
    BundleObject,
)
from specklepy.bundle.spec import Level, Material
from specklepy.objects.geometry import Mesh, Point, PointCloud
from specklepy.objects.other import RenderMaterial

logger = logging.getLogger(__name__)

# catalogued CONTAINER subtype (bundle_spec NODE_KINDS), shared with rvextract
MEP_SYSTEM_SUBTYPE = "MEP System"


class MaterialManager:
    """MATERIAL nodes: interns one node per distinct render style."""

    def __init__(self, builder: BundleBuilder) -> None:
        self._builder = builder

    def get_or_add(self, material: RenderMaterial, fallback_key: str) -> BundleMaterial:
        return self._builder.get_or_add_material(
            material.applicationId or fallback_key,
            Material(
                argb=int(material.diffuse),
                opacity=float(material.opacity),
                metalness=0.0,
                roughness=1.0,
                name=material.name,
            ),
        )


def _feed(digest: Any, data: bytes) -> None:
    digest.update(struct.pack("<I", len(data)))
    digest.update(data)


def _solid_content_key(meshes: list[tuple[Mesh, RenderMaterial]]) -> bytes:
    digest = hashlib.sha256()
    digest.update(struct.pack("<I", len(meshes)))
    for mesh, material in meshes:
        _feed(digest, sgeo.encode(mesh))
        _feed(digest, material.name.encode())
        digest.update(struct.pack("<q", int(material.diffuse)))
        digest.update(struct.pack("<d", float(material.opacity)))
    return digest.digest()


class DefinitionManager:
    """DEFINITION nodes: one definition per non-empty style mesh. Solids intern by
    a SHA-256 of the written mesh and material, because IfcOpenShell gives a new
    geometry.id to each representation even when several products share one solid
    (ENG-12421). Length-prefixed fields keep two different mesh lists from hashing
    as the same input, and the digest keeps the import from holding every blob."""

    def __init__(self, builder: BundleBuilder, materials: MaterialManager) -> None:
        self._builder = builder
        self._materials = materials
        self._definitions_by_geometry: dict[str, list[BundleDefinition]] = {}
        self._definitions_by_content: dict[bytes, list[BundleDefinition]] = {}
        self._drawings: dict[str, tuple[float, list[int]]] = {}
        """geometry id → reach and curve ids"""
        self.empty_meshes_skipped = 0
        self.oversized_curves_skipped = 0
        self._ids_in_maps: dict[int, set[int]] = {}
        self._mapped_colours: tuple[int, dict[int, int | None]] = (0, {})

    def definitions_for(self, geometry: Triangulation) -> list[BundleDefinition]:
        geometry_id = cast(str, geometry.id)
        cached = self._definitions_by_geometry.get(geometry_id)
        if cached is not None:
            return cached

        meshes = []
        for mesh, material in geometry_to_speckle(geometry):
            if not mesh.faces:
                self.empty_meshes_skipped += 1
                continue
            meshes.append((mesh, material))
        content_key = _solid_content_key(meshes)
        definitions = self._definitions_by_content.get(content_key)
        if definitions is None:
            definitions = self._add_definitions(meshes)
            self._definitions_by_content[content_key] = definitions
        self._definitions_by_geometry[geometry_id] = definitions
        return definitions

    def curve_definitions_for(
        self,
        geometry: Triangulation | CurveDrawing,
        ifc_file: file,
        product: entity_instance,
        placement: list[float],
    ) -> list[BundleDefinition]:
        key = cast(str, geometry.id)
        is_grid = product.is_a("IfcGrid")
        if is_grid:
            # two grids can share a drawing, and each has its own names for the lines
            key = f"{key}_{product.id()}"
        colours = self._mapped_colours_of(product)
        cache_key = f"crv:{key}:{product.id()}"
        if not is_grid:
            reach, drawn = self._drawing(geometry)
            if keeps_every_line(reach, placement):
                # Only the colours can still differ between the products that share it.
                shades = [colours.get(curve) for curve in drawn] if colours else []
                cache_key = f"crv:{key}:shared:{shades if any(shades) else ''}"
        cached = self._definitions_by_geometry.get(cache_key)
        if cached is not None:
            return cached

        oversized = [0]
        curves = curves_to_speckle(
            geometry,
            key,
            ifc_file,
            colours,
            placement,
            oversized,
        )
        self.oversized_curves_skipped += oversized[0]
        labels: dict[str, str] = {}
        if is_grid:
            keys = [cast(str, line.applicationId) for line, _ in curves]
            lines = dict(
                zip(keys, curve_ids(geometry, ifc_file, placement), strict=True)
            )
            labels = label_grid_lines(product, lines)
        definitions = self._add_definitions(curves, labels)
        self._definitions_by_geometry[cache_key] = definitions
        return definitions

    def _drawing(
        self, geometry: Triangulation | CurveDrawing
    ) -> tuple[float, list[int]]:
        key = cast(str, geometry.id)
        if key not in self._drawings:
            drawn = sorted(set(geometry.edges_item_ids))
            self._drawings[key] = (drawing_reach(geometry), drawn)
        return self._drawings[key]

    def _mapped_colours_of(self, product: entity_instance) -> dict[int, int | None]:
        """Kept for the last product, whose curves can come one at a time."""
        if self._mapped_colours[0] != product.id():
            self._mapped_colours = (
                product.id(),
                mapped_curve_colours(product, self._ids_in_maps),
            )
        return self._mapped_colours[1]

    def point_definitions_for(
        self, geometries: list[Point | PointCloud]
    ) -> list[BundleDefinition]:
        material = default_point_material()
        return self._add_definitions([(geometry, material) for geometry in geometries])

    def _add_definitions(
        self,
        geometries: list[tuple[Any, RenderMaterial]],
        labels: dict[str, str] | None = None,
    ) -> list[BundleDefinition]:
        definitions: list[BundleDefinition] = []
        for geometry, material in geometries:
            geometry_key = geometry.applicationId
            assert geometry_key is not None
            name = (labels or {}).get(geometry_key, geometry_key)
            handle = self._materials.get_or_add(material, geometry_key)

            def populate(
                definition: BundleDefinition,
                geometry: Any = geometry,
                geometry_key: str = geometry_key,
                handle: Any = handle,
            ) -> None:
                definition.add_geometry(
                    geometry, geometry_key=geometry_key
                ).material = handle

            definitions.append(
                self._builder.get_or_add_definition(geometry_key, name, populate)
            )
        return definitions


class LevelManager:
    """LEVEL nodes: one per storey, plus ON_LEVEL membership."""

    def __init__(self, builder: BundleBuilder) -> None:
        self._builder = builder
        self.has_levels = False
        self.storeys_of: defaultdict[
            entity_instance | None, list[tuple[entity_instance, BundleLevel]]
        ] = defaultdict(list)
        """building → its storeys"""

    def get_or_add(
        self, storey: entity_instance, building: entity_instance | None
    ) -> BundleLevel:
        guid = cast(str, storey.GlobalId)
        elevation = getattr(storey, "Elevation", None)
        level = self._builder.get_or_add_level(
            guid,
            Level(
                elevation=float(elevation) if elevation is not None else 0.0,
                name=cast(str, storey.Name or guid),
            ),
        )
        self.storeys_of[building].append((storey, level))
        return level

    def assign(self, obj: BundleObject, level: BundleLevel) -> None:
        obj.level = level
        self.has_levels = True


class SystemManager:
    """MEP System semantic containers + IN_SYSTEM membership, from IFC system
    grouping (``IfcSystem``/``IfcDistributionSystem`` via ``IfcRelAssignsToGroup``)."""

    def __init__(self, builder: BundleBuilder) -> None:
        self._builder = builder
        self.systems_of: defaultdict[int, set[int]] = defaultdict(set)
        self._stored_source: set[str] = set()

    def extract(self, ifc_file: file) -> None:
        for rel in ifc_file.by_type("IfcRelAssignsToGroup"):
            group: entity_instance | None = rel.RelatingGroup
            if group is None or not group.is_a("IfcSystem"):
                continue
            guid = getattr(group, "GlobalId", None)
            if not guid:
                continue
            name = group.Name or guid
            system_type = getattr(group, "PredefinedType", None) or getattr(
                group, "ObjectType", None
            )
            display = name
            if system_type and system_type != name:
                display = f"{name} ({system_type})"
            system = self._builder.get_or_add_semantic_container(
                guid, display, None, MEP_SYSTEM_SUBTYPE
            )
            self._store_source(group, guid, system.k)
            for member in rel.RelatedObjects or []:
                member_id = getattr(member, "GlobalId", None)
                if not member_id:
                    continue
                obj = self._builder.try_get_object(member_id)
                if obj is None:
                    logger.debug(
                        "System member %s (%s) was not converted; skipping IN_SYSTEM",
                        member_id,
                        member.is_a(),
                    )
                    continue
                if system.k not in self.systems_of[obj.k]:
                    self.systems_of[obj.k].add(system.k)
                    obj.add_to_system(system)

    def _store_source(
        self, group: entity_instance, guid: str, container_id: int
    ) -> None:
        if guid in self._stored_source:
            return
        self._stored_source.add(guid)
        prefix = f"ifc.system.{container_id}"
        if group.Name:
            self._builder.add_model_property(f"{prefix}.name", group.Name)
        self._builder.add_model_property(f"{prefix}.class", group.is_a())
        predefined = getattr(group, "PredefinedType", None)
        if predefined:
            self._builder.add_model_property(f"{prefix}.predefinedType", predefined)
        object_type = getattr(group, "ObjectType", None)
        if object_type:
            self._builder.add_model_property(f"{prefix}.objectType", object_type)


class GroupManager:
    """Group semantic containers + IN_GROUP membership, from plain ``IfcGroup``s."""

    def __init__(self, builder: BundleBuilder) -> None:
        self._builder = builder

    def extract(self, ifc_file: file) -> None:
        emitted: set[tuple[int, int]] = set()
        for rel in ifc_file.by_type("IfcRelAssignsToGroup"):
            group: entity_instance | None = rel.RelatingGroup
            if group is None or not group.is_a("IfcGroup") or group.is_a("IfcSystem"):
                continue
            guid = getattr(group, "GlobalId", None)
            if not guid:
                continue
            container = self._builder.get_or_add_semantic_container(
                guid, group.Name or guid, None, "Group"
            )
            for member in rel.RelatedObjects or []:
                member_id = getattr(member, "GlobalId", None)
                if not member_id:
                    continue
                obj = self._builder.try_get_object(member_id)
                if obj is None:
                    logger.debug(
                        "Group member %s was not converted; skipping IN_GROUP",
                        member_id,
                    )
                    continue
                if (obj.k, container.k) not in emitted:
                    emitted.add((obj.k, container.k))
                    obj.add_to_group(container)
