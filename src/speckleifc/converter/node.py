"""Node-kind managers (the ``nodes`` namespace): one manager per node concern —
materials, definitions, levels, systems and groups — each writing through the
:class:`BundleBuilder`."""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, cast

from ifcopenshell.entity_instance import entity_instance
from ifcopenshell.geom import file
from ifcopenshell.ifcopenshell_wrapper import Triangulation

from speckleifc.converter.file_meshes import FileMeshes
from speckleifc.converter.geometry import (
    CurveDrawing,
    curve_ids,
    curves_to_speckle,
    drawing_content_key,
    drawing_reach,
    geometry_to_speckle,
    keeps_every_line,
    mapped_curve_colours,
    read_solid,
    solid_content_key,
)
from speckleifc.converter.grid import label_grid_lines
from speckleifc.converter.points import default_point_material
from specklepy.bundle.builder import (
    BundleBuilder,
    BundleDefinition,
    BundleLevel,
    BundleMaterial,
    BundleObject,
)
from specklepy.bundle.spec import Level, Material
from specklepy.objects.geometry import Point, PointCloud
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


@dataclass
class _Drawing:
    key: str
    reach: float
    curves: list[int]


class DefinitionManager:
    """DEFINITION nodes: one definition per non-empty style mesh. Solids and drawings
    intern by a digest of their content, because IfcOpenShell can give a new
    geometry.id to each product even when several share one shape (ENG-12421)."""

    def __init__(self, builder: BundleBuilder, materials: MaterialManager) -> None:
        self._builder = builder
        self._materials = materials
        self._definitions_by_geometry: dict[str, list[BundleDefinition]] = {}
        self._solids_by_content: dict[bytes, tuple[list[BundleDefinition], int]] = {}
        """content key → definitions and the number of empty meshes left out"""
        self._drawings: dict[str, _Drawing] = {}
        self._drawings_by_content: dict[bytes, _Drawing] = {}
        self.empty_meshes_skipped = 0
        self.oversized_curves_skipped = 0
        self._ids_in_maps: dict[int, set[int]] = {}
        self._mapped_colours: tuple[int, dict[int, int | None]] = (0, {})

    def definitions_for(
        self, geometry: Triangulation, meshes: FileMeshes | None = None
    ) -> list[BundleDefinition]:
        geometry_id = cast(str, geometry.id)
        cached = self._definitions_by_geometry.get(geometry_id)
        if cached is not None:
            return cached

        solid = meshes.solid(geometry) if meshes else read_solid(geometry)
        content_key = solid_content_key(solid)
        known = self._solids_by_content.get(content_key)
        if known is None:
            styled = geometry_to_speckle(solid)
            shown = [(mesh, material) for mesh, material in styled if mesh.faces]
            known = (self._add_definitions(shown), len(styled) - len(shown))
            self._solids_by_content[content_key] = known
        definitions, empty = known
        self.empty_meshes_skipped += empty
        self._definitions_by_geometry[geometry_id] = definitions
        return definitions

    def curve_definitions_for(
        self,
        geometry: Triangulation | CurveDrawing,
        ifc_file: file,
        product: entity_instance,
        placement: list[float],
    ) -> list[BundleDefinition]:
        drawing = self._drawing(geometry)
        cached = self.known_curve_definitions(drawing.key, product, placement)
        if cached is not None:
            return cached

        is_grid = product.is_a("IfcGrid")
        # two grids can share a drawing, and each has its own names for the lines
        key = f"{drawing.key}_{product.id()}" if is_grid else drawing.key
        oversized = [0]
        curves = curves_to_speckle(
            geometry,
            key,
            ifc_file,
            self._mapped_colours_of(product),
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
        self._definitions_by_geometry[
            self._curve_cache_key(drawing, product, placement)
        ] = definitions
        return definitions

    def known_curve_definitions(
        self, geometry_id: str, product: entity_instance, placement: list[float]
    ) -> list[BundleDefinition] | None:
        """What an earlier product with this geometry made, if it holds here too."""
        drawing = self._drawings.get(geometry_id)
        if drawing is None:
            return None
        return self._definitions_by_geometry.get(
            self._curve_cache_key(drawing, product, placement)
        )

    def _curve_cache_key(
        self, drawing: _Drawing, product: entity_instance, placement: list[float]
    ) -> str:
        if product.is_a("IfcGrid") or not keeps_every_line(drawing.reach, placement):
            return f"crv:{drawing.key}:{product.id()}"
        # Only the colours can still differ between the products that share it.
        colours = self._mapped_colours_of(product)
        shades = [colours.get(curve) for curve in drawing.curves] if colours else []
        return f"crv:{drawing.key}:shared:{shades if any(shades) else ''}"

    def _drawing(self, geometry: Triangulation | CurveDrawing) -> _Drawing:
        geometry_id = cast(str, geometry.id)
        drawing = self._drawings.get(geometry_id)
        if drawing is None:
            drawing = self._drawings_by_content.setdefault(
                drawing_content_key(geometry),
                _Drawing(
                    geometry_id,
                    drawing_reach(geometry),
                    sorted(set(geometry.edges_item_ids)),
                ),
            )
            self._drawings[geometry_id] = drawing
        return drawing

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

    def get_or_add(self, storey: entity_instance) -> BundleLevel:
        guid = cast(str, storey.GlobalId)
        elevation = getattr(storey, "Elevation", None)
        return self._builder.get_or_add_level(
            guid,
            Level(
                elevation=float(elevation) if elevation is not None else 0.0,
                name=cast(str, storey.Name or guid),
            ),
        )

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
