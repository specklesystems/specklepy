"""IFC → Speckle bundle: one ``ImportJob`` drives a :class:`BundleBuilder` directly.

Two passes over the file: the geometry iterator interns definitions/materials
(:mod:`~speckleifc.converter.node` managers over
:mod:`~speckleifc.converter.geometry`) and caches per-element placements, with the
triangles of large meshes straight from the file
(:mod:`~speckleifc.converter.file_meshes`), then the spatial tree walk emits
containers and object rows (:mod:`~speckleifc.converter.object`). The relation-only
sweeps (:mod:`~speckleifc.converter.relation`) and the model-scoped rows
(:mod:`~speckleifc.converter.model`) run once at the end.
"""

from __future__ import annotations

import importlib.metadata
import logging
import math
import time
from typing import cast

import numpy as np
from ifcopenshell.entity_instance import entity_instance
from ifcopenshell.geom import file, iterator
from ifcopenshell.ifcopenshell_wrapper import Triangulation, TriangulationElement

from speckleifc.converter import relation
from speckleifc.converter.file_meshes import FileMeshes, StandInLostError
from speckleifc.converter.geometry import (
    CurveDrawing,
    keeps_every_line,
    placed_curve,
    transposed,
)
from speckleifc.converter.items import (
    ItemReader,
    mapped_representation,
    placement_loops,
    product_placement,
)
from speckleifc.converter.model import emit_georeferencing, emit_source_unit
from speckleifc.converter.node import (
    DefinitionManager,
    GroupManager,
    LevelManager,
    MaterialManager,
    SystemManager,
)
from speckleifc.converter.object import Placement, convert_object, product_parent_of
from speckleifc.converter.points import (
    POINT_ITEMS,
    point_geometry,
    point_items,
    point_reach,
    within_limit,
)
from speckleifc.ifc_geometry_processing import (
    all_contexts,
    contexts_for_3d_representations,
    create_curve_item_shape,
    create_curve_iterator,
    create_geometry_iterator,
    model_contexts,
    product_has_solid_representation,
)
from speckleifc.ifc_openshell_helpers import cut_decomposition_loops, get_children
from speckleifc.progress import ProgressReporter
from speckleifc.property_extraction import ExportHints
from specklepy.bundle.builder import (
    BundleBuilder,
    BundleContainer,
    BundleDefinition,
    BundleFiles,
    BundleObject,
)
from specklepy.bundle.envelope_writer import Producer, SceneViewKey
from specklepy.bundle.spec import Rel
from specklepy.logging.exceptions import SpeckleException
from specklepy.logging.telemetry import start_activity
from specklepy.objects.geometry import Point, PointCloud

logger = logging.getLogger(__name__)


def _producer() -> Producer:
    try:
        version = importlib.metadata.version("ifcopenshell")
    except importlib.metadata.PackageNotFoundError:
        version = "unknown"
    return Producer(slug="ifc", version=version)


def _representation_names(
    representation: entity_instance, known: dict[int, set[int]]
) -> set[int]:
    """The ids IfcOpenShell can name the shape of a representation after: one that is
    only a mapped item can take the name of its source. ``known`` keeps a shared map
    from being read again for each product."""
    key = representation.id()
    if key not in known:
        known[key] = {key}
        items = representation.Items or ()
        if len(items) == 1 and items[0].is_a("IfcMappedItem"):
            mapped = mapped_representation(items[0])
            if mapped is not None:
                known[key] = {key} | _representation_names(mapped, known)
    return known[key]


def _reported_id(curve: entity_instance) -> int:
    """IfcOpenShell reports a surface curve under the id of its 3D curve."""
    if curve.is_a("IfcSurfaceCurve") and curve.Curve3D is not None:
        return curve.Curve3D.id()
    return curve.id()


class ImportJob:
    def __init__(
        self,
        ifc_file: file,
        output_dir: str,
        base_name: str,
        progress: ProgressReporter,
    ) -> None:
        self.ifc_file = ifc_file
        self.builder = BundleBuilder(_producer(), "m", output_dir, base_name)
        self.progress = progress

        self._materials = MaterialManager(self.builder)
        self._definitions = DefinitionManager(self.builder, self._materials)
        self._levels = LevelManager(self.builder)
        self._systems = SystemManager(self.builder)
        self._groups = GroupManager(self.builder)
        self._hints = ExportHints()

        self._placements: dict[int, Placement] = {}
        """step id → placement, filled by the geometry pre-pass"""
        self._current_level = None
        self._current_storey_name: str | None = None
        self._current_room: BundleObject | None = None

        self._names: dict[int, set[int]] = {}
        self._curves_without_shape: set[int] = set()
        self._placed_curves: dict[tuple[int, bytes], str] = {}
        """step id and place in the product → geometry id"""
        self._shared_points: dict[
            tuple[int, bytes], tuple[float, list[BundleDefinition]]
        ] = {}
        """step id and place in the product → reach and definitions"""
        self.geometries_count = 0
        self.curve_geometries_count = 0
        self.geometries_used = 0
        self.num_elements_converted = 0
        self.uncontained_converted = 0

    @property
    def empty_meshes_skipped(self) -> int:
        return self._definitions.empty_meshes_skipped

    def run(self) -> BundleFiles:
        with start_activity(
            "ImportJob.Run",
            {
                "ifc.schema": self.ifc_file.schema,
                "ifc.schema_identifier": self.ifc_file.schema_identifier,
            },
        ) as activity:
            start = time.time()
            cut_decomposition_loops(self.ifc_file)
            with start_activity("ImportJob.PreProcessGeometry"):
                self._pre_process_geometry()
            print(f"Geometry conversion complete after {(time.time() - start):.3f}s")
            print(f"Created {self.geometries_count} geometries")
            print(f"Created {self.curve_geometries_count} curve geometries")
            if self.empty_meshes_skipped:
                logger.info("Skipped %d empty style meshes", self.empty_meshes_skipped)
            with start_activity("ImportJob.ConvertAndEmit"):
                self._convert_and_emit()
            with start_activity("BundleBuilder.Build"):
                files = self.builder.build()
            activity.set_attributes(
                {
                    "ifc.geometriesCount": self.geometries_count,
                    "ifc.curveGeometriesCount": self.curve_geometries_count,
                    "ifc.geometriesUsed": self.geometries_used,
                    "ifc.elementsConverted": self.num_elements_converted,
                    "ifc.uncontainedElements": self.uncontained_converted,
                    "ifc.emptyMeshesSkipped": self.empty_meshes_skipped,
                    "speckle.objectCount": files.object_count,
                }
            )
            return files

    def _convert_and_emit(self) -> None:
        start = time.time()
        self._convert_project_tree()
        print(f"Element tree conversion complete after {(time.time() - start):.3f}s")
        self._convert_uncontained()
        print(f"Used {self.geometries_used} geometries")

        self._systems.extract(self.ifc_file)
        self._groups.extract(self.ifc_file)
        relation.emit_connections(self.ifc_file, self.builder, self._systems.systems_of)
        relation.emit_hosting(self.ifc_file, self.builder)
        relation.emit_space_boundaries(self.ifc_file, self.builder)
        emit_source_unit(self.ifc_file, self.builder)
        emit_georeferencing(self.ifc_file, self.builder)
        self._hints.write_value_types(self.builder)
        self._hints.write_set_names(self.builder)

        keys = [SceneViewKey.rel(Rel.ON_LEVEL)] if self._levels.has_levels else []
        self.builder.scene_view(
            "Level / Class", True, *keys, SceneViewKey.eav("ifcType")
        )

    # ── geometry pre-pass ────────────────────────────────────────────────────

    def _pre_process_geometry(self) -> None:
        with_mesh: set[int] = set()
        without_mesh: set[int] = set()
        with FileMeshes(self.ifc_file) as meshes:
            found_3d, context_ids, lost = self._convert_solids(
                meshes, with_mesh, without_mesh
            )
        if lost:
            logger.warning(
                "%d products did not get the meshes of the file; shaping them again",
                len(lost),
            )
            if with_mesh or without_mesh:
                iterator = create_geometry_iterator(self.ifc_file, context_ids, lost)
                if iterator.initialize():
                    self._convert_shapes(iterator, None, with_mesh, without_mesh)
            else:
                # Only a stand-in was found, so these may be the wrong contexts.
                found_3d, _, _ = self._convert_solids(None, with_mesh, without_mesh)

        # ENG-12367: a file of lines has no 3D iterator yield.
        self._pre_process_curves(with_mesh, without_mesh)
        self._pre_process_points(with_mesh)
        if not found_3d and not self._placements:
            raise SpeckleException("Failed to find any geometry in file")

    def _convert_solids(
        self, meshes: FileMeshes | None, with_mesh: set[int], without_mesh: set[int]
    ) -> tuple[bool, list[int] | None, list[entity_instance]]:
        context_ids: list[int] | None = None
        iterator = create_geometry_iterator(self.ifc_file)
        found_3d = iterator.initialize()
        if not found_3d:
            # The default context-first selection came up empty. Before declaring the
            # file empty, retry with the contexts the 3D representations actually
            # reference (ENG-9524: exporters that put Body representations in a Plan
            # context). A file that converts today never reaches this branch.
            context_ids = contexts_for_3d_representations(self.ifc_file)
            if context_ids:
                logger.warning(
                    "Default context selection found no geometry; "
                    "retrying with contexts %s",
                    context_ids,
                )
                iterator = create_geometry_iterator(self.ifc_file, context_ids)
                found_3d = iterator.initialize()

        self.progress.report("Converting geometries", None)
        lost = []
        if found_3d:
            lost = self._convert_shapes(iterator, meshes, with_mesh, without_mesh)
        return found_3d, context_ids, lost

    def _convert_shapes(
        self,
        shapes: iterator,
        meshes: FileMeshes | None,
        with_mesh: set[int],
        without_mesh: set[int],
    ) -> list[entity_instance]:
        """Returns the products whose stand-ins IfcOpenShell did not give back."""
        lost = []
        while True:
            shape = cast(TriangulationElement, shapes.get())
            step_id = cast(int, shape.id)
            try:
                definitions = self._definitions.definitions_for(
                    cast(Triangulation, shape.geometry), meshes
                )
                self.geometries_count += 1
                if definitions:
                    with_mesh.add(step_id)
                    matrix = shape.transformation.matrix
                    self._placements[step_id] = (transposed(matrix), definitions)
                else:
                    without_mesh.add(step_id)
            except StandInLostError:
                lost.append(self.ifc_file.by_id(step_id))
            except Exception as ex:
                raise SpeckleException(
                    f"Failed to convert geometry with id: {step_id}"
                ) from ex

            if self.progress.should_report_progress():
                self.progress.report(
                    f"Converted {self.geometries_count:,} geometries", None
                )
            if not shapes.next():
                return lost

    def _pre_process_points(self, with_mesh: set[int]) -> None:
        # ENG-12372: IfcOpenShell does not shape IfcCartesianPoint items.
        # Annotations keep their points; their lines and text stay out.
        reader = ItemReader(self.ifc_file, *POINT_ITEMS)
        left_out = 0
        for product in self.ifc_file.by_type("IfcProduct"):
            if (
                product.Representation is None
                or product.GlobalId is None
                or product.is_a("IfcFeatureElement")
            ):
                continue
            try:
                left_out += self._store_points(
                    product, reader, product.id() in with_mesh
                )
            except Exception:
                logger.warning(
                    "Left out the points of product #%d", product.id(), exc_info=True
                )

        if left_out:
            logger.warning("Left out %d points beyond 100000 km", left_out)

    def _store_points(
        self, product: entity_instance, reader: ItemReader, has_mesh: bool
    ) -> int:
        """Returns how many points are too far away to store."""
        items = point_items(product, reader, has_mesh)
        if not items:
            return 0
        placement = self._transform_of(product)
        found: list[tuple[tuple[int, bytes], Point | PointCloud | None, float]] = []
        total_left_out = 0
        for n, (item, transform) in enumerate(items):
            place = (item.id(), transform.tobytes())
            reach, _ = self._shared_points.get(place, (math.inf, []))
            if keeps_every_line(reach, transposed(placement)):
                found.append((place, None, reach))
                continue
            geometry = point_geometry(item, transform, reader.unit_scale)
            if geometry is None:
                continue
            reach = point_reach(geometry)
            geometry, left_out = within_limit(geometry, placement)
            total_left_out += left_out
            if geometry is not None:
                # Not the GlobalId, which a malformed file can give to two products.
                geometry.applicationId = f"{product.id()}_pt{n}"
                found.append((place, geometry, reach))

        # Only now, as an item that cannot be read leaves out the whole product.
        definitions: list[BundleDefinition] = []
        for place, geometry, reach in found:
            if geometry is None:
                definitions.extend(self._shared_points[place][1])
                continue
            made = self._definitions.point_definitions_for([geometry])
            if keeps_every_line(reach, transposed(placement)):
                self._shared_points[place] = (reach, made)
            definitions.extend(made)
        if definitions:
            self._store_placement(product.id(), placement, definitions)
        return total_left_out

    def _transform_of(self, product: entity_instance) -> list[float]:
        existing = self._placements.get(product.id())
        if existing is not None:
            return existing[0]
        return product_placement(product)

    def _pre_process_curves(self, with_mesh: set[int], without_mesh: set[int]) -> None:
        # ENG-11487: curves only for products with no solid representation, as a
        # product with a Body would also yield its Axis/FootPrint here. A faceless
        # 3D yield is not a Body: a drawing that holds a circle is yielded that way
        # (ENG-12412). Annotations are drafting content rather than model geometry.
        products = [
            product
            for product in self.ifc_file.by_type("IfcProduct")
            if product.Representation is not None
            and isinstance(product.GlobalId, str)
            and product.id() not in with_mesh
            and not (
                product.id() in without_mesh
                and product_has_solid_representation(product)
            )
            and not product.is_a("IfcFeatureElement")
            and not product.is_a("IfcAnnotation")
        ]
        known: dict[int, bool] = {}
        looped = {
            product.id() for product in products if placement_loops(product, known)
        }
        if looped:
            logger.warning(
                "Left out lines of %d products placed relative to themselves",
                len(looped),
            )
            products = [product for product in products if product.id() not in looped]
        if not products:
            return
        # ENG-12523: left to itself, IfcOpenShell reads only the Plan contexts for
        # curves once one of them holds a drawing, and all other lines are lost.
        self._read_curves(products, model_contexts(self.ifc_file))
        self._read_curves(
            [product for product in products if product.id() not in self._placements],
            all_contexts(self.ifc_file),
        )
        skipped = self._definitions.oversized_curves_skipped
        if skipped:
            noun = "line" if skipped == 1 else "lines"
            logger.warning("Left out %d %s beyond 100000 km", skipped, noun)
        if self._curves_without_shape:
            logger.warning(
                "Left out %d curves that have no shape", len(self._curves_without_shape)
            )

    def _read_curves(
        self, products: list[entity_instance], context_ids: list[int]
    ) -> None:
        if not products or not context_ids:
            return
        shown: dict[tuple[int, int], frozenset[int]] = {}
        # Products that share a drawing show the same ids, kept here only once.
        same: dict[frozenset[int], frozenset[int]] = {}
        iterator = create_curve_iterator(self.ifc_file, products, context_ids)
        if iterator.initialize():
            while True:
                shape = cast(TriangulationElement, iterator.get())
                step_id = cast(int, shape.id)
                geometry = cast(Triangulation, shape.geometry)
                # A geometry id starts with the id of its representation.
                representation_id = int(cast(str, geometry.id).split("-")[0])
                ids = frozenset(geometry.edges_item_ids)
                ids |= shown.get((step_id, representation_id), frozenset())
                shown[step_id, representation_id] = same.setdefault(ids, ids)
                self._store_curves(
                    self.ifc_file.by_id(step_id),
                    geometry,
                    transposed(shape.transformation.matrix),
                )
                if not iterator.next():
                    break
        reader = ItemReader(self.ifc_file, "IfcCurve")
        for product in products:
            try:
                self._read_refused_curves(product, reader, shown, context_ids)
            except Exception:
                logger.warning(
                    "Left out lines of product #%d", product.id(), exc_info=True
                )

    def _read_refused_curves(
        self,
        product: entity_instance,
        reader: ItemReader,
        shown: dict[tuple[int, int], frozenset[int]],
        context_ids: list[int],
    ) -> None:
        """IfcOpenShell leaves out a full IfcCircle, and every line of a set that
        holds one, a point or an untrimmed IfcLine (ENG-12412). Read one by one, each
        curve has a shape."""
        for representation in product.Representation.Representations or ():
            context = representation.ContextOfItems
            if context is None or context.id() not in context_ids:
                continue
            already: set[int] = set()
            for name in _representation_names(representation, self._names):
                already |= shown.get((product.id(), name), frozenset())
            if reader.ids_in(representation.Items) <= already:
                continue
            for item, transform in reader.read(representation.Items):
                if item.is_a("IfcLine") or _reported_id(item) in already:
                    continue
                if item.id() in self._curves_without_shape:
                    continue
                self._store_refused_curve(product, item, transform)

    def _store_refused_curve(
        self, product: entity_instance, item: entity_instance, transform: np.ndarray
    ) -> None:
        placement = self._transform_of(product)
        # Products that share a map ask for the same curves in the same places.
        place = (item.id(), transform.tobytes())
        geometry_id = self._placed_curves.get(place)
        if geometry_id is not None:
            definitions = self._definitions.known_curve_definitions(
                geometry_id, product, transposed(placement)
            )
            if definitions is not None:
                self.curve_geometries_count += 1
                if definitions:
                    self._store_placement(product.id(), placement, definitions)
                return
        try:
            shape = create_curve_item_shape(item)
        except Exception:
            shape = None
        if shape is None or not shape.edges:
            self._curves_without_shape.add(item.id())
            return
        curve = placed_curve(shape, transform)
        self._placed_curves[place] = curve.id
        self._store_curves(product, curve, placement)

    def _store_curves(
        self,
        product: entity_instance,
        geometry: Triangulation | CurveDrawing,
        transform: list[float],
    ) -> None:
        self.curve_geometries_count += 1
        try:
            definitions = self._definitions.curve_definitions_for(
                geometry, self.ifc_file, product, transposed(transform)
            )
        except Exception as ex:
            raise SpeckleException(
                f"Failed to convert curve geometry with id: {product.id()}"
            ) from ex
        if definitions:
            self._store_placement(product.id(), transform, definitions)

    def _store_placement(
        self, step_id: int, transform: list[float], definitions: list
    ) -> None:
        existing = self._placements.get(step_id)
        if existing is None:
            self._placements[step_id] = (transform, definitions)
            return
        # ENG-12411: one product can yield one curve shape per representation.
        self._placements[step_id] = (existing[0], [*existing[1], *definitions])

    # ── spatial tree ─────────────────────────────────────────────────────────

    def _convert_project_tree(self) -> None:
        projects = self.ifc_file.by_type("IfcProject", False)
        if len(projects) != 1:
            raise SpeckleException("Expected exactly one IfcProject in file")

        self.progress.report("Converting elements", None)
        self._convert_element(projects[0], None, None, None)

    def _convert_uncontained(self) -> None:
        num_elements_converted_before = self.num_elements_converted
        for step_id in list(self._placements):
            if step_id not in self._placements:
                continue
            element = self.ifc_file.by_id(step_id)
            if element.is_a("IfcFeatureElement") or not self._should_convert(element):
                continue
            root = element
            while (parent := product_parent_of(root)) is not None:
                existing = self.builder.try_get_object(cast(str, parent.GlobalId))
                if existing is not None and existing.properties_written:
                    break
                root = parent
            self._convert_element(root, None, None, None)

        self.uncontained_converted = (
            self.num_elements_converted - num_elements_converted_before
        )
        if self.uncontained_converted:
            logger.warning(
                "Converted %d elements not in the spatial structure",
                self.uncontained_converted,
            )

    def _convert_element(
        self,
        element: entity_instance,
        parent_container: BundleContainer | None,
        parent_object: BundleObject | None,
        parent_element: entity_instance | None,
    ) -> None:
        try:
            self._convert(element, parent_container, parent_object, parent_element)
        except SpeckleException:
            raise
        except Exception as ex:
            raise SpeckleException(
                f"Failed to convert {element.is_a()} #{element.id()}"
            ) from ex

    def _convert(
        self,
        element: entity_instance,
        parent_container: BundleContainer | None,
        parent_object: BundleObject | None,
        parent_element: entity_instance | None,
    ) -> None:
        if element.GlobalId is None:
            # ENG-12391: invalid, but no reason to lose what hangs under it
            logger.warning(
                "Skipping #%d: %s has no GlobalId", element.id(), element.is_a()
            )
            for child in get_children(element):
                if self._should_convert(child):
                    self._convert_element(
                        child, parent_container, parent_object, parent_element
                    )
            return

        guid = cast(str, element.GlobalId)
        existing = self.builder.try_get_object(guid)
        if existing is not None and existing.properties_written:
            logger.warning(
                "Element %s (#%d) is reachable more than once; keeping the first "
                "conversion",
                guid,
                element.id(),
            )
            return

        previous_level = self._current_level
        previous_storey_name = self._current_storey_name
        previous_room = self._current_room

        if element.is_a("IfcBuildingStorey"):
            self._current_level = self._levels.get_or_add(element)
            self._current_storey_name = cast(str, element.Name or guid)

        if element.is_a("IfcProject") or element.is_a("IfcSpatialStructureElement"):
            self._convert_spatial(element, parent_container)
        else:
            self._convert_product(
                element, parent_container, parent_object, parent_element
            )

        self._current_level = previous_level
        self._current_storey_name = previous_storey_name
        self._current_room = previous_room

        self.num_elements_converted += 1
        if self.progress.should_report_progress():
            self.progress.report(
                f"Converted {self.num_elements_converted:,} elements", None
            )

    def _convert_spatial(
        self, element: entity_instance, parent_container: BundleContainer | None
    ) -> None:
        guid = cast(str, element.GlobalId)
        name = cast(str, element.Name or element.LongName or guid)
        container = self.builder.get_or_add_container(
            guid, name, parent_container, element.is_a()
        )
        if not element.is_a("IfcProject"):
            obj = self._emit_object(element, name)
            obj.collection = container
            if element.is_a("IfcSpace"):
                self._current_room = obj
        for child in get_children(element):
            if self._should_convert(child):
                self._convert_element(child, container, None, element)

    def _convert_product(
        self,
        element: entity_instance,
        parent_container: BundleContainer | None,
        parent_object: BundleObject | None,
        parent_element: entity_instance | None,
    ) -> None:
        obj = self._emit_object(element, cast(str, element.Name or element.GlobalId))

        if parent_object is not None:
            parent_object.add_child(obj)
            if parent_element is not None and parent_element.is_a("IfcElementAssembly"):
                parent_object.add_assembly_member(obj)
        elif parent_container is not None:
            obj.collection = parent_container

        if self._current_level is not None:
            self._levels.assign(obj, self._current_level)
        if self._current_room is not None:
            obj.room = self._current_room

        for child in get_children(element):
            if self._should_convert(child):
                self._convert_element(child, parent_container, obj, element)

    def _emit_object(self, element: entity_instance, name: str) -> BundleObject:
        # popped so the leftovers are the geometry no tree-walked element claimed
        placement = self._placements.pop(element.id(), None)
        if placement is not None:
            self.geometries_used += 1
        return convert_object(
            self.builder,
            element,
            name,
            storey_name=self._current_storey_name,
            placement=placement,
            hints=self._hints,
        )

    @staticmethod
    def _should_convert(element: entity_instance) -> bool:
        # Only IfcRoot entities (the GUID-carrying roots) are convertible; this
        # skips e.g. IfcGridAxis
        if not element.is_a("IfcRoot"):
            logger.debug(
                "Skipping #%d: %s is not an IfcRoot", element.id(), element.is_a()
            )
            return False
        return True
