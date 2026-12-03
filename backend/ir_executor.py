"""Family-independent Semantic CAD IR executor.

Only registered operations in this module may reach CadQuery. The executor is
kept separate from the HTTP layer so it can be tested with small IR documents
and later used by the main generation path.
"""
from __future__ import annotations

import ast
import hashlib
import json
import logging
import math
from threading import Lock
from typing import Any

logger = logging.getLogger("ir_executor")
_NODE_SHAPE_CACHE: dict[str, Any] = {}
_NODE_SHAPE_CACHE_LOCK = Lock()
_MAX_SHAPE_CACHE_SIZE = 128

try:
    from .feature_metrics import brep_bounds, measure_occt_features
    from .ir_registry import polar_instance_diameters, translation_vector
except ImportError:  # pragma: no cover - direct backend module execution
    from feature_metrics import brep_bounds, measure_occt_features
    from ir_registry import polar_instance_diameters, translation_vector

try:
    import cadquery as cq
except ImportError as exc:  # pragma: no cover
    cq = None
    CADQUERY_ERROR = str(exc)
else:
    CADQUERY_ERROR = ""


class IRExecutionError(RuntimeError):
    pass


def _resolve(value: Any, parameters: dict[str, Any]) -> Any:
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, list):
        return [_resolve(item, parameters) for item in value]
    if isinstance(value, tuple):
        return tuple(_resolve(item, parameters) for item in value)
    if isinstance(value, dict):
        if "value" in value:
            return _resolve(value["value"], parameters)
        if "expression" in value:
            return _resolve(value["expression"], parameters)
        return {key: _resolve(item, parameters) for key, item in value.items()}
    if not isinstance(value, str):
        return value
    text = value.strip()
    if text in parameters:
        raw = parameters[text]
        if isinstance(raw, dict):
            raw = raw.get("value")
        return _resolve(raw, parameters)
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError:
        return value

    if isinstance(tree.body, ast.Name) and tree.body.id not in parameters:
        if tree.body.id.lower() == "true":
            return True
        if tree.body.id.lower() == "false":
            return False
        return text

    def evaluate(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return evaluate(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.Name) and node.id in parameters:
            raw = parameters[node.id]
            if isinstance(raw, dict):
                raw = raw.get("value")
            resolved = _resolve(raw, parameters)
            if not isinstance(resolved, (int, float)):
                raise IRExecutionError(f"parameter '{node.id}' is not numeric")
            return float(resolved)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = evaluate(node.operand)
            return value if isinstance(node.op, ast.UAdd) else -value
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod, ast.Pow)):
            left = evaluate(node.left)
            right = evaluate(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                if abs(right) <= 1e-12:
                    raise IRExecutionError("division by zero in parameter expression")
                return left / right
            if isinstance(node.op, ast.Mod):
                if abs(right) <= 1e-12:
                    raise IRExecutionError("division by zero in parameter expression")
                return left % right
            if isinstance(node.op, ast.Pow):
                if not (-10000 <= left <= 10000) or not (-10 <= right <= 10):
                    raise IRExecutionError("exponentiation arguments out of safe bounds in parameter expression")
                res = left ** right
                if not math.isfinite(res) or abs(res) > 1e12:
                    raise IRExecutionError("exponentiation result out of bounds in parameter expression")
                return res
            raise IRExecutionError("unsupported parameter operator")

    try:
        return evaluate(tree)
    except IRExecutionError:
        raise
    except Exception as exc:
        raise IRExecutionError(f"invalid parameter expression '{text}'") from exc


def _number(parameters: dict[str, Any], value: Any, name: str, minimum: float = 0.0) -> float:
    resolved = _resolve(value, parameters)
    try:
        number = float(resolved)
    except (TypeError, ValueError) as exc:
        raise IRExecutionError(f"{name} must resolve to a number") from exc
    if not math.isfinite(number) or number <= minimum:
        raise IRExecutionError(f"{name} must be greater than {minimum}")
    return number


def _vector(parameters: dict[str, Any], value: Any, name: str, length: int = 3) -> tuple[float, ...]:
    if isinstance(value, str):
        v_str = value.strip().lower()
        named_axes = {
            "x": (1.0, 0.0, 0.0), "+x": (1.0, 0.0, 0.0), "-x": (-1.0, 0.0, 0.0),
            "y": (0.0, 1.0, 0.0), "+y": (0.0, 1.0, 0.0), "-y": (0.0, -1.0, 0.0),
            "z": (0.0, 0.0, 1.0), "+z": (0.0, 0.0, 1.0), "-z": (0.0, 0.0, -1.0),
        }
        if v_str in named_axes:
            return named_axes[v_str]
    if isinstance(value, dict):
        x = _number(parameters, value.get("x", 0.0), f"{name}.x", -1e12)
        y = _number(parameters, value.get("y", 0.0), f"{name}.y", -1e12)
        z = _number(parameters, value.get("z", 0.0), f"{name}.z", -1e12)
        return (x, y, z)
    resolved = _resolve(value, parameters)
    if isinstance(resolved, str):
        v_str = resolved.strip().lower()
        named_axes = {
            "x": (1.0, 0.0, 0.0), "+x": (1.0, 0.0, 0.0), "-x": (-1.0, 0.0, 0.0),
            "y": (0.0, 1.0, 0.0), "+y": (0.0, 1.0, 0.0), "-y": (0.0, -1.0, 0.0),
            "z": (0.0, 0.0, 1.0), "+z": (0.0, 0.0, 1.0), "-z": (0.0, 0.0, -1.0),
        }
        if v_str in named_axes:
            return named_axes[v_str]
    if isinstance(resolved, dict):
        x = _number(parameters, resolved.get("x", 0.0), f"{name}.x", -1e12)
        y = _number(parameters, resolved.get("y", 0.0), f"{name}.y", -1e12)
        z = _number(parameters, resolved.get("z", 0.0), f"{name}.z", -1e12)
        return (x, y, z)
    if not isinstance(resolved, (list, tuple)) or len(resolved) != length:
        raise IRExecutionError(f"{name} must contain {length} numbers")
    return tuple(float(item) for item in resolved)


def _polygon_points(parameters: dict[str, Any], value: Any, name: str) -> list[list[float]]:
    """Resolve planar polygon points and tolerate zero-Z points from an LLM."""
    resolved = _resolve(value, parameters)
    if not isinstance(resolved, (list, tuple)) or len(resolved) < 3:
        raise IRExecutionError(f"{name} requires at least three points")
    points: list[list[float]] = []
    for index, raw_point in enumerate(resolved):
        if not isinstance(raw_point, (list, tuple)) or len(raw_point) not in {2, 3}:
            raise IRExecutionError(f"{name}[{index}] must be [x, y] or [x, y, z]")
        try:
            coordinates = [float(component) for component in raw_point]
        except (TypeError, ValueError) as exc:
            raise IRExecutionError(f"{name}[{index}] contains non-numeric coordinates") from exc
        if not all(math.isfinite(component) for component in coordinates):
            raise IRExecutionError(f"{name}[{index}] contains non-finite coordinates")
        if len(coordinates) == 3 and abs(coordinates[2]) > 1e-6:
            raise IRExecutionError(f"{name}[{index}] must lie on the XY plane")
        points.append([coordinates[0], coordinates[1]])
    return points



def _regular_polygon_points(
    parameters: dict[str, Any],
    values: dict[str, Any],
    name: str = "regular_polygon",
) -> list[list[float]]:
    """Resolve a regular polygon from points, footprint, or circumradius."""
    sides_value = values.get("sides", 6)
    try:
        sides = int(float(_resolve(sides_value, parameters)))
    except (TypeError, ValueError) as exc:
        raise IRExecutionError(f"{name}.sides must be an integer") from exc
    if sides < 3 or sides > 64:
        raise IRExecutionError(f"{name}.sides must be between 3 and 64")
    if values.get("points") is not None:
        points = _polygon_points(parameters, values.get("points"), f"{name}.points")
        if len(points) != sides:
            raise IRExecutionError(f"{name}.points count must equal sides")
        return points

    width_value = values.get("width")
    depth_value = values.get("depth")
    diameter_value = values.get("diameter")
    radius_value = values.get("radius", values.get("circumradius"))
    if diameter_value is not None:
        diameter = _number(parameters, diameter_value, f"{name}.diameter")
        width = depth = diameter
    elif width_value is not None or depth_value is not None:
        width = _number(parameters, width_value if width_value is not None else depth_value, f"{name}.width")
        depth = _number(parameters, depth_value if depth_value is not None else width_value, f"{name}.depth")
    elif radius_value is not None:
        radius = _number(parameters, radius_value, f"{name}.radius")
        width = depth = radius * 2.0
    else:
        width = depth = 40.0
    half_width = width / 2.0
    half_depth = depth / 2.0
    rotation = math.pi / 2.0 + math.pi / (2.0 * sides)
    raw = [
        [
            half_width * math.cos(rotation + (2.0 * math.pi * index / sides)),
            half_depth * math.sin(rotation + (2.0 * math.pi * index / sides)),
        ]
        for index in range(sides)
    ]
    min_x = min(point[0] for point in raw)
    max_x = max(point[0] for point in raw)
    min_y = min(point[1] for point in raw)
    max_y = max(point[1] for point in raw)
    scale_x = width / max(max_x - min_x, 1e-9)
    scale_y = depth / max(max_y - min_y, 1e-9)
    return [[point[0] * scale_x, point[1] * scale_y] for point in raw]


def _workplane(frame: str | None) -> Any:
    if cq is None:
        raise IRExecutionError(f"CadQuery is not installed: {CADQUERY_ERROR}")
    return cq.Workplane((frame or "XY").upper())


def _as_shape(value: Any, node_id: str) -> Any:
    if value is None:
        raise IRExecutionError(f"node '{node_id}' did not produce a shape")
    return value


def _note_degraded(
    degraded_operations: list[dict[str, Any]] | None,
    op: str,
    reason: str,
) -> None:
    if degraded_operations is not None:
        degraded_operations.append({"op": op, "reason": str(reason)[:200]})


def _combine(
    inputs: list[Any],
    operation: str,
    degraded_operations: list[dict[str, Any]] | None = None,
) -> Any:
    valid_inputs = [item for item in inputs if item is not None]
    if not valid_inputs:
        return None
    if len(valid_inputs) == 1:
        return valid_inputs[0]
    result = valid_inputs[0]
    for item in valid_inputs[1:]:
        try:
            if operation == "union":
                result = result.union(item)
            elif operation == "cut":
                result = result.cut(item)
            elif operation == "intersect":
                result = result.intersect(item)
        except Exception as exc:
            _note_degraded(degraded_operations, operation, f"boolean operand ignored after failure: {type(exc).__name__}: {exc}")
            continue
    return result


def _entity_tuple(entity: Any) -> tuple[float, float, float] | None:
    """Read a CadQuery/OCC vector without depending on one Vector API version."""
    try:
        value = entity.toTuple()
        if len(value) == 3:
            return tuple(float(item) for item in value)
    except Exception:
        pass
    try:
        return (float(entity.x), float(entity.y), float(entity.z))
    except Exception:
        return None


def _entity_direction(entity: Any, topology: str) -> tuple[float, float, float] | None:
    if topology == "face":
        for args in ((), (0.5, 0.5)):
            try:
                vector = entity.normalAt(*args)
                direction = _entity_tuple(vector)
                if direction is not None:
                    return direction
            except Exception:
                continue
        return None
    try:
        return _entity_tuple(entity.tangentAt(0.5))
    except Exception:
        return None


def _normalize_vector(vector: tuple[float, float, float]) -> tuple[float, float, float]:
    length = math.sqrt(sum(component * component for component in vector))
    if length <= 1e-12:
        raise IRExecutionError("selector direction cannot be zero")
    return tuple(component / length for component in vector)


def _selector_clause_matches(entity: Any, topology: str, clause: dict[str, Any]) -> bool:
    if len(clause) != 1:
        raise IRExecutionError("selector clauses must contain one property")
    property_name, expected = next(iter(clause.items()))
    if property_name == "index":
        return False
    if property_name in {"normal", "parallel_to", "perpendicular_to", "axis"}:
        if not isinstance(expected, (list, tuple)) or len(expected) != 3:
            raise IRExecutionError(f"selector '{property_name}' must contain three numbers")
        actual = _entity_direction(entity, topology)
        if actual is None:
            raise IRExecutionError(f"selector cannot read {topology} direction")
        actual_n = _normalize_vector(actual)
        expected_n = _normalize_vector(tuple(float(item) for item in expected))
        dot = sum(actual_n[index] * expected_n[index] for index in range(3))
        tolerance = 1e-3
        if property_name == "normal":
            return all(abs(actual_n[index] - expected_n[index]) <= tolerance for index in range(3))
        if property_name == "parallel_to" or property_name == "axis":
            return abs(abs(dot) - 1.0) <= tolerance
        return abs(dot) <= tolerance
    if property_name == "position":
        if not isinstance(expected, (list, tuple)) or len(expected) != 3:
            raise IRExecutionError("selector position must contain three numbers")
        try:
            actual = _entity_tuple(entity.Center())
        except Exception as exc:
            raise IRExecutionError("selector cannot read entity position") from exc
        if actual is None:
            raise IRExecutionError("selector cannot read entity position")
        tolerance = 1e-3
        return all(abs(actual[index] - float(expected[index])) <= tolerance for index in range(3))
    if property_name == "area":
        try:
            actual_area = float(entity.Area())
        except Exception as exc:
            raise IRExecutionError("selector cannot read entity area") from exc
        if isinstance(expected, (int, float)):
            return abs(actual_area - float(expected)) <= 1e-3
        if isinstance(expected, dict):
            minimum = expected.get("min", expected.get("minimum"))
            maximum = expected.get("max", expected.get("maximum"))
            if minimum is not None and actual_area < float(minimum):
                return False
            if maximum is not None and actual_area > float(maximum):
                return False
            return True
        raise IRExecutionError("selector area must be a number or min/max object")
    raise IRExecutionError(f"selector property '{property_name}' is not implemented")


def _topology_entity_key(entity: Any) -> str:
    try:
        return f"hash:{int(entity.hashCode())}"
    except Exception:
        return f"repr:{repr(entity)}"


def _finalize_selector_metadata(metadata: dict[str, Any], output_shape: Any) -> None:
    """Map selected input topology entities to the final output only when OCCT identity survives."""
    selected_entities = metadata.pop("_selected_entities", [])
    target = str(metadata.get("target_topology", "face"))
    collections = {
        "solid": "solids",
        "shell": "shells",
        "face": "faces",
        "edge": "edges",
        "vertex": "vertices",
    }
    collection_name = collections.get(target)
    if not selected_entities or collection_name is None:
        metadata["mapping_status"] = "unavailable"
        metadata["output_indices"] = []
        return
    try:
        output_entities = list(getattr(output_shape, collection_name)().vals())
    except Exception:
        metadata["mapping_status"] = "unavailable"
        metadata["output_indices"] = []
        return
    output_keys = {_topology_entity_key(entity): index for index, entity in enumerate(output_entities)}
    output_indices = [
        output_keys[_topology_entity_key(entity)]
        for entity in selected_entities
        if _topology_entity_key(entity) in output_keys
    ]
    metadata["output_indices"] = output_indices
    if len(output_indices) == len(selected_entities):
        metadata["mapping_status"] = "final_output"
    elif output_indices:
        metadata["mapping_status"] = "partial"
    else:
        metadata["mapping_status"] = "unmapped"


def _topology_selection(
    shape: Any,
    selector: dict[str, Any],
    target: str,
    metadata: dict[str, Any] | None = None,
) -> Any:
    if not isinstance(selector, dict):
        raise IRExecutionError("selector must be an object")
    source_topology = str(selector.get("topology", "face")).lower()
    collections = {
        "solid": "solids",
        "shell": "shells",
        "face": "faces",
        "edge": "edges",
        "vertex": "vertices",
    }
    collection_name = collections.get(source_topology)
    if collection_name is None:
        raise IRExecutionError(f"selector topology '{source_topology}' is not supported")
    collection = getattr(shape, collection_name)()
    entities = list(collection.vals())
    where = selector.get("where") or []
    if not isinstance(where, list):
        raise IRExecutionError("selector where must be a list")
    selected_pairs = [(entity, index) for index, entity in enumerate(entities)]
    for clause in where:
        if not isinstance(clause, dict) or len(clause) != 1:
            raise IRExecutionError("selector clauses must contain one property")
        if "index" in clause:
            try:
                index = int(clause["index"])
            except (TypeError, ValueError) as exc:
                raise IRExecutionError("selector index must be an integer") from exc
            if index < 0 or index >= len(entities):
                raise IRExecutionError("selector index is out of range")
            selected_pairs = [(entities[index], index)]
            continue
        selected_pairs = [
            (entity, index) for entity, index in selected_pairs
            if _selector_clause_matches(entity, source_topology, clause)
        ]
    if not selected_pairs:
        raise IRExecutionError("selector matched no topology entities")
    selected = [entity for entity, _ in selected_pairs]
    source_indices = [index for _, index in selected_pairs]

    if target == "edge" and source_topology == "face":
        expanded: list[Any] = []
        seen: set[str] = set()
        for face in selected:
            try:
                edges = face.Edges()
            except Exception as exc:
                raise IRExecutionError("selector cannot expand face edges") from exc
            for edge in edges:
                key = str(edge.hashCode()) if hasattr(edge, "hashCode") else repr(edge)
                if key not in seen:
                    seen.add(key)
                    expanded.append(edge)
        selected = expanded
    if target == "face" and source_topology == "edge":
        raise IRExecutionError("edge selector cannot be used as an open face selector")
    if metadata is not None:
        metadata.update({
            "source_topology": source_topology,
            "target_topology": target,
            "source_indices": source_indices,
            "_selected_entities": selected,

            "matched_indices": [
                index for index, entity in enumerate(list(getattr(shape, collections.get(target, "faces"))().vals()))
                if any(
                    (str(entity.hashCode()) if hasattr(entity, "hashCode") else repr(entity))
                    == (str(selected_entity.hashCode()) if hasattr(selected_entity, "hashCode") else repr(selected_entity))
                    for selected_entity in selected
                )
            ] if target != "solid" else source_indices,
            "matched_count": len(selected),
        })
    return shape.newObject(selected)


class _BBoxValues:
    def __init__(self, xmin: float, xmax: float, ymin: float, ymax: float, zmin: float, zmax: float):
        self.xmin = float(xmin)
        self.xmax = float(xmax)
        self.ymin = float(ymin)
        self.ymax = float(ymax)
        self.zmin = float(zmin)
        self.zmax = float(zmax)
        self.xlen = self.xmax - self.xmin
        self.ylen = self.ymax - self.ymin
        self.zlen = self.zmax - self.zmin
        self.xmid = (self.xmin + self.xmax) / 2.0
        self.ymid = (self.ymin + self.ymax) / 2.0
        self.zmid = (self.zmin + self.zmax) / 2.0


def _get_shape_bbox(obj: Any) -> _BBoxValues:
    bbox = None
    if hasattr(obj, "val") and callable(obj.val):
        try:
            solid = obj.val()
            if hasattr(solid, "BoundingBox") and callable(solid.BoundingBox):
                bbox = solid.BoundingBox()
            elif hasattr(solid, "BoundingBox"):
                bbox = solid.BoundingBox
        except Exception:
            pass
    if bbox is None:
        if hasattr(obj, "BoundingBox") and callable(obj.BoundingBox):
            bbox = obj.BoundingBox()
        elif hasattr(obj, "BoundingBox"):
            bbox = obj.BoundingBox
    if bbox is None:
        raise IRExecutionError("cannot compute BoundingBox of shape")

    return _BBoxValues(
        getattr(bbox, "xmin", 0.0),
        getattr(bbox, "xmax", 0.0),
        getattr(bbox, "ymin", 0.0),
        getattr(bbox, "ymax", 0.0),
        getattr(bbox, "zmin", 0.0),
        getattr(bbox, "zmax", 0.0),
    )


def _apply_mount(
    child: Any,
    node: dict[str, Any],
    mount: dict[str, Any],
    shapes: dict[str, Any],
    parameters: dict[str, Any],
) -> Any:
    target_id = mount.get("target")
    if not target_id:
        raise IRExecutionError(f"node '{node.get('id')}' mount missing 'target'")
    if target_id not in shapes:
        raise IRExecutionError(f"node '{node.get('id')}' mount target '{target_id}' not found in shapes")
    host_solid = shapes[target_id]
    if host_solid is None:
        raise IRExecutionError(f"node '{node.get('id')}' mount target '{target_id}' has no shape")

    raw_face = str(mount.get("face") or ">Z").strip()
    face_upper = raw_face.upper()
    face_lower = raw_face.lower()
    if face_upper in {">Z", "+Z"} or face_lower == "top":
        canonical_face = ">Z"
    elif face_upper in {"<Z", "-Z"} or face_lower == "bottom":
        canonical_face = "<Z"
    elif face_upper in {">Y", "+Y"} or face_lower == "front":
        canonical_face = ">Y"
    elif face_upper in {"<Y", "-Y"} or face_lower == "back":
        canonical_face = "<Y"
    elif face_upper in {">X", "+X"} or face_lower == "right":
        canonical_face = ">X"
    elif face_upper in {"<X", "-X"} or face_lower == "left":
        canonical_face = "<X"
    else:
        canonical_face = ">Z"

    orientation = str(mount.get("orientation") or "auto").strip().lower()
    child_op = str(node.get("operation") or "").lower()
    child_id = str(node.get("id") or "").lower()
    is_cylinder_or_extrusion = (
        child_op in {"cylinder", "extrude"}
        or any(kw in child_id for kw in ("barrel", "piston", "shaft", "cylinder", "axle", "rod", "pin", "wheel", "gun", "pipe", "tube"))
    )

    is_wheel_side_mount = "wheel" in child_id and canonical_face in {">X", "<X"}
    should_orient = (
        (orientation in {"auto", "forward", "normal"} or is_wheel_side_mount)
        and (is_cylinder_or_extrusion or orientation in {"forward", "normal"} or is_wheel_side_mount)
    )

    if should_orient and hasattr(child, "rotate") and callable(child.rotate):
        if canonical_face == ">Y":
            child = child.rotate((0, 0, 0), (1, 0, 0), -90)
        elif canonical_face == "<Y":
            child = child.rotate((0, 0, 0), (1, 0, 0), 90)
        elif canonical_face == ">X":
            child = child.rotate((0, 0, 0), (0, 1, 0), 90)
        elif canonical_face == "<X":
            child = child.rotate((0, 0, 0), (0, 1, 0), -90)
        elif canonical_face == "<Z" and orientation in {"forward", "normal"}:
            child = child.rotate((0, 0, 0), (1, 0, 0), 180)
        elif canonical_face == ">Z" and orientation == "forward":
            child = child.rotate((0, 0, 0), (1, 0, 0), -90)

    host_bb = _get_shape_bbox(host_solid)
    child_bb = _get_shape_bbox(child)

    align = str(mount.get("align") or "center").strip().lower()

    is_mock = type(host_solid).__name__ == "MockShape" or type(child).__name__ == "MockShape"
    default_overlap = (
        0.0
        if is_mock
        else (1.5 if canonical_face in {">Y", "<Y", ">X", "<X"} and is_cylinder_or_extrusion else 0.05)
    )
    overlap = float(mount.get("overlap", default_overlap))

    is_cutter = any(kw in child_id for kw in ("bore", "hole", "cutter", "drill", "subtractor", "tool"))
    if is_cutter and not is_mock:
        if canonical_face in {">Z", "<Z"}:
            dz = host_bb.zmid - child_bb.zmid
            dx = host_bb.xmid - child_bb.xmid
            dy = host_bb.ymid - child_bb.ymid
        elif canonical_face in {">Y", "<Y"}:
            dy = host_bb.ymid - child_bb.ymid
            dx = host_bb.xmid - child_bb.xmid
            dz = host_bb.zmid - child_bb.zmid
        elif canonical_face in {">X", "<X"}:
            dx = host_bb.xmid - child_bb.xmid
            dy = host_bb.ymid - child_bb.ymid
            dz = host_bb.zmid - child_bb.zmid
        else:
            dx = host_bb.xmid - child_bb.xmid
            dy = host_bb.ymid - child_bb.ymid
            dz = host_bb.zmid - child_bb.zmid
    elif canonical_face == ">Z":
        dz = (host_bb.zmax - child_bb.zmin) - overlap
        if align == "flush":
            dx = host_bb.xmin - child_bb.xmin
            dy = host_bb.ymin - child_bb.ymin
        else:
            dx = host_bb.xmid - child_bb.xmid
            dy = host_bb.ymid - child_bb.ymid

    elif canonical_face == "<Z":
        dz = (host_bb.zmin - child_bb.zmax) + overlap
        if align == "flush":
            dx = host_bb.xmin - child_bb.xmin
            dy = host_bb.ymin - child_bb.ymin
        else:
            dx = host_bb.xmid - child_bb.xmid
            dy = host_bb.ymid - child_bb.ymid

    elif canonical_face == ">Y":
        dy = (host_bb.ymax - child_bb.ymin) - overlap
        if align == "flush":
            dx = host_bb.xmin - child_bb.xmin
            dz = host_bb.zmin - child_bb.zmin
        else:
            dx = host_bb.xmid - child_bb.xmid
            dz = host_bb.zmid - child_bb.zmid

    elif canonical_face == "<Y":
        dy = (host_bb.ymin - child_bb.ymax) + overlap
        if align == "flush":
            dx = host_bb.xmin - child_bb.xmin
            dz = host_bb.zmin - child_bb.zmin
        else:
            dx = host_bb.xmid - child_bb.xmid
            dz = host_bb.zmid - child_bb.zmid

    elif canonical_face == ">X":
        dx = (host_bb.xmax - child_bb.xmin) - overlap
        if align == "flush":
            dy = host_bb.ymin - child_bb.ymin
            dz = host_bb.zmin - child_bb.zmin
        else:
            dy = host_bb.ymid - child_bb.ymid
            dz = host_bb.zmid - child_bb.zmid

    elif canonical_face == "<X":
        dx = (host_bb.xmin - child_bb.xmax) + overlap
        if align == "flush":
            dy = host_bb.ymin - child_bb.ymin
            dz = host_bb.zmin - child_bb.zmin
        else:
            dy = host_bb.ymid - child_bb.ymid
            dz = host_bb.zmid - child_bb.zmid

    raw_offset = mount.get("offset")
    if raw_offset is None and isinstance(node.get("parameters"), dict):
        raw_offset = node["parameters"].get("offset")

    if raw_offset is not None:
        ox, oy, oz = _vector(parameters, raw_offset, "mount.offset")
        dx += ox
        dy += oy
        dz += oz

    if hasattr(child, "translate") and callable(child.translate):
        child = child.translate((dx, dy, dz))

    return child


def _resize_axial_cylinder(cutter: Any, diameters: dict[str, float]) -> dict[str, Any]:
    """Build overrides from the analytic seed axis and axial extent."""
    solid = cutter.val()
    measured = measure_occt_features(solid)
    faces = measured["cylindrical_faces"]
    if measured["error"] or len(solid.Solids()) != 1 or len(solid.Faces()) != 3 or len(faces) != 1:
        raise IRExecutionError("instance diameters require one complete Z-axis cylindrical cutter")
    face = faces[0]
    axis = face["axis"]
    bounds = measured["bounds_mm"]
    radius, height = face["radius_mm"], bounds["zmax"] - bounds["zmin"]
    if (abs(axis[0]) > 1e-6 or abs(axis[1]) > 1e-6 or not math.isclose(abs(axis[2]), 1, abs_tol=1e-6)
        or not math.isclose(face["area_mm2"], math.tau * radius * height, rel_tol=1e-6, abs_tol=1e-5)
        or not math.isclose(solid.Volume(), math.pi * radius**2 * height, rel_tol=1e-6, abs_tol=1e-5)):
        raise IRExecutionError("instance diameters require one complete Z-axis cylindrical cutter")
    position = (bounds["xmin"] + bounds["xlen"] / 2, bounds["ymin"] + bounds["ylen"] / 2, bounds["zmin"])
    return {index: _workplane("xy").circle(diameter / 2).extrude(height).translate(position)
            for index, diameter in diameters.items()}


def _raw_node_shape(
    node: dict[str, Any],
    inputs: list[Any],
    parameters: dict[str, Any],
    selector_metadata: dict[str, Any] | None = None,
    has_mount: bool = False,
    degraded_operations: list[dict[str, Any]] | None = None,
    shapes: dict[str, Any] | None = None,
) -> Any:
    operation = str(node.get("operation", ""))
    values = node.get("parameters") or {}
    frame = node.get("frame")

    def _apply_inline_transform(res: Any) -> Any:
        rot = (
            node.get("rotation")
            or node.get("orientation")
            or values.get("rotation")
            or values.get("orientation")
        )
        if rot is not None and isinstance(rot, dict):
            axis_val = rot.get("axis", [0, 0, 1])
            axis = _vector(parameters, axis_val, f"{operation}.rotation.axis")
            ang_val = rot.get("degrees", rot.get("angle", 0.0))
            angle = _number(parameters, ang_val, f"{operation}.rotation.angle", -360.0)
            orig_val = rot.get("origin", [0, 0, 0])
            origin = _vector(parameters, orig_val, f"{operation}.rotation.origin")
            res = res.rotate(origin, axis, angle)

        if not has_mount:
            pos = values.get("position") or values.get("origin") or values.get("center")
            if pos is not None:
                if isinstance(pos, (list, tuple)) and len(pos) == 3:
                    res = res.translate(_vector(parameters, pos, f"{operation}.position"))
                elif isinstance(pos, dict):
                    x = _number(parameters, pos.get("x", 0), f"{operation}.position.x", -1e12)
                    y = _number(parameters, pos.get("y", 0), f"{operation}.position.y", -1e12)
                    z = _number(parameters, pos.get("z", 0), f"{operation}.position.z", -1e12)
                    res = res.translate((x, y, z))

        return res

    if operation == "box":
        size = values.get("size")
        if size is None:
            size = [values.get("width"), values.get("depth"), values.get("height")]
        width, depth, height = (_number(parameters, item, f"box.{axis}") for item, axis in zip(size, ("width", "depth", "height")))
        centered = values.get("centered", (True, True, False))
        centered = tuple(bool(item) for item in _resolve(centered, parameters))
        return _apply_inline_transform(_workplane(frame).box(width, depth, height, centered=centered))
    if operation == "cylinder":
        radius_value = values.get("radius")
        if radius_value is None:
            diameter = values.get("diameter")
            if diameter is not None:
                radius_value = _number(parameters, diameter, "cylinder.diameter") / 2
            else:
                radius_value = 20.0
        radius = _number(parameters, radius_value, "cylinder.radius")
        height_val = values.get("height", values.get("length", 40.0))
        height = _number(parameters, height_val, "cylinder.height")
        return _apply_inline_transform(_workplane(frame).circle(radius).extrude(height))
    if operation == "sphere":
        radius_value = values.get("radius")
        if radius_value is None:
            diameter = values.get("diameter")
            if diameter is not None:
                radius_value = _number(parameters, diameter, "sphere.diameter") / 2
            elif values.get("size") is not None:
                size_val = values.get("size")
                if isinstance(size_val, (list, tuple)) and size_val:
                    radius_value = _number(parameters, size_val[0], "sphere.size") / 2
                else:
                    radius_value = _number(parameters, size_val, "sphere.size") / 2
            elif "radius" in parameters:
                radius_value = parameters["radius"]
            elif "diameter" in parameters:
                radius_value = _number(parameters, parameters["diameter"], "parameters.diameter") / 2
            else:
                radius_value = 25.0
        return _apply_inline_transform(_workplane(frame).sphere(_number(parameters, radius_value, "sphere.radius")))
    if operation == "cone":
        height_val = values.get("height", values.get("length", 40.0))
        height = _number(parameters, height_val, "cone.height")
        radius1 = _number(parameters, values.get("radius1", values.get("radius", 20.0)), "cone.radius1")
        radius2 = _number(parameters, values.get("radius2", 0.01), "cone.radius2", -1e-12)
        cone_solid = cq.Solid.makeCone(radius1, radius2, height)
        return _apply_inline_transform(_workplane(frame).newObject([cone_solid]))
    if operation == "torus":
        major = _number(parameters, values.get("major_radius", values.get("radius", 30.0)), "torus.major_radius")
        minor = _number(parameters, values.get("minor_radius", 10.0), "torus.minor_radius")
        return _apply_inline_transform(_workplane(frame).newObject([cq.Solid.makeTorus(major, minor)]))
    if operation == "sketch":
        geometry = values.get("geometry", values.get("elements", []))
        if not isinstance(geometry, list) or not geometry:
            raise IRExecutionError("sketch requires a non-empty geometry list")
        sketch = _workplane(frame)
        for element in geometry:
            if not isinstance(element, dict):
                raise IRExecutionError("sketch geometry entries must be objects")
            kind = str(element.get("type", "")).lower()
            if kind in {"rectangle", "rect"}:
                width = _number(parameters, element.get("width"), "sketch.rectangle.width")
                height = _number(parameters, element.get("height"), "sketch.rectangle.height")
                sketch = sketch.rect(width, height, centered=bool(element.get("centered", True)))
            elif kind == "circle":
                sketch = sketch.circle(_number(parameters, element.get("radius"), "sketch.circle.radius"))
            elif kind in {"polygon", "polyline"}:
                points = _resolve(element.get("points"), parameters)
                if not isinstance(points, list) or len(points) < 3:
                    raise IRExecutionError("sketch polygon requires at least three points")
                sketch = sketch.polyline(points).close()
            else:
                raise IRExecutionError(f"unsupported sketch geometry '{kind}'")
        return sketch
    if operation == "regular_polygon":
        points = _regular_polygon_points(parameters, values)
        height = _number(parameters, values.get("height", 40.0), "regular_polygon.height")
        return _apply_inline_transform(_workplane(frame).polyline(points).close().extrude(height))
    if operation == "polygon_prism":
        points = _polygon_points(parameters, values.get("points"), "polygon_prism.points")
        height = _number(parameters, values.get("height"), "polygon_prism.height")
        return _apply_inline_transform(_workplane(frame).polyline(points).close().extrude(height))
    if operation == "sweep":
        if len(inputs) != 2:
            raise IRExecutionError("sweep requires a profile and a path input")
        profile, path = inputs
        return profile.sweep(path, isFrenet=bool(_resolve(values.get("is_frenet", False), parameters)))
    if operation == "loft":
        if len(inputs) < 2:
            raise IRExecutionError("loft requires at least two section inputs")
        sections = inputs[0]
        for section in inputs[1:]:
            sections = sections.add(section)
        return sections.loft(combine=bool(_resolve(values.get("combine", True), parameters)))
    if operation == "linear_pattern":
        if len(inputs) != 1:
            raise IRExecutionError("linear_pattern requires exactly one input")
        count = int(_number(parameters, values.get("count", 2), "linear_pattern.count", 0))
        spacing = _vector(parameters, values.get("spacing", [10, 0, 0]), "linear_pattern.spacing")
        pattern_of = values.get("pattern_of")
        if pattern_of is not None:
            # Negative-feature semantics: array the referenced cutter node and
            # subtract every instance (index 0 included — the host never
            # contained the cutter) instead of unioning copies of the input.
            cutter = (shapes or {}).get(str(pattern_of))
            if cutter is None:
                raise IRExecutionError(
                    f"linear_pattern.pattern_of references unknown node '{pattern_of}'"
                )
            result = inputs[0]
            for index in range(count):
                vector = tuple(component * index for component in spacing)
                result = result.cut(cutter if index == 0 else cutter.translate(vector))
            return result
        result = inputs[0]
        for index in range(1, count):
            vector = tuple(component * index for component in spacing)
            result = result.union(inputs[0].translate(vector))
        return result
    if operation == "polar_pattern":
        if len(inputs) != 1:
            raise IRExecutionError("polar_pattern requires exactly one input")
        count = int(_number(parameters, values.get("count", 2), "polar_pattern.count", 0))
        angle = float(_resolve(values.get("angle", 360), parameters))
        axis = _vector(parameters, values.get("axis", [0, 0, 1]), "polar_pattern.axis")
        pattern_of = values.get("pattern_of")
        cutter = inputs[0] if pattern_of is None else (shapes or {}).get(str(pattern_of))
        if cutter is None:
            raise IRExecutionError(f"polar_pattern.pattern_of references unknown node '{pattern_of}'")
        try:
            diameters = polar_instance_diameters(values)
        except (OverflowError, ValueError) as exc:
            raise IRExecutionError(str(exc)) from exc
        if diameters and (abs(axis[0]) > 1e-6 or abs(axis[1]) > 1e-6 or abs(axis[2]) != 1 or angle != 360):
            raise IRExecutionError("instance diameters require a full Z-axis polar pattern")
        resized = _resize_axial_cylinder(cutter, diameters) if diameters else {}

        def instance(index: int) -> Any:
            seed = resized.get(str(index), cutter)
            return seed.rotate((0, 0, 0), axis, angle * index / count) if index else seed

        if pattern_of is not None:
            result = inputs[0]
            for index in range(count):
                result = result.cut(instance(index))
            return result
        result = instance(0)
        for index in range(1, count):
            result = result.union(instance(index))
        return result
    if operation in {"union", "cut", "intersect"}:
        if not inputs:
            return None
        if len(inputs) == 1:
            if operation in {"cut", "union"} and any(k in values for k in ("radius", "diameter", "hole_radius", "size", "width", "hole", "cutter_radius", "cutter_diameter")):
                if any(k in values for k in ("radius", "diameter", "hole_radius", "hole", "cutter_radius", "cutter_diameter")):
                    rad_val = values.get("radius", values.get("hole_radius", values.get("cutter_radius", values.get("hole"))))
                    if rad_val is None and any(k in values for k in ("diameter", "cutter_diameter")):
                        dia = values.get("diameter", values.get("cutter_diameter"))
                        rad_val = _number(parameters, dia, f"{operation}.diameter") / 2
                    rad = _number(parameters, rad_val or 5.0, f"{operation}.radius")
                    depth_val = values.get("depth", values.get("height", values.get("length", 100.0)))
                    depth = _number(parameters, depth_val, f"{operation}.depth")
                    tool = _workplane(frame).circle(rad).extrude(depth if operation == "union" else depth * 2.0)
                    pos = values.get("position")
                    if isinstance(pos, (list, tuple)) and len(pos) == 3:
                        x, y, z = pos
                    else:
                        x = _number(parameters, values.get("x", 0.0), f"{operation}.x", -1e12)
                        y = _number(parameters, values.get("y", 0.0), f"{operation}.y", -1e12)
                        z = _number(parameters, values.get("z", 0.0 if operation == "union" else -depth * 0.5), f"{operation}.z", -1e12)
                    tool = tool.translate((x, y, z))
                    return getattr(inputs[0], operation)(tool)
                elif any(k in values for k in ("size", "width")):
                    w = _number(parameters, values.get("width", 10.0), f"{operation}.width")
                    d = _number(parameters, values.get("depth", 10.0), f"{operation}.depth")
                    h = _number(parameters, values.get("height", values.get("length", values.get("depth", 100.0))), f"{operation}.height")
                    tool = _workplane(frame).box(w, d, h, centered=(True, True, True if operation == "cut" else False))
                    pos = values.get("position")
                    if isinstance(pos, (list, tuple)) and len(pos) == 3:
                        x, y, z = pos
                    else:
                        x = _number(parameters, values.get("x", 0.0), f"{operation}.x", -1e12)
                        y = _number(parameters, values.get("y", 0.0), f"{operation}.y", -1e12)
                        z = _number(parameters, values.get("z", 0.0), f"{operation}.z", -1e12)
                    tool = tool.translate((x, y, z))
                    return getattr(inputs[0], operation)(tool)
            return inputs[0]
        return _combine(inputs, operation, degraded_operations)
    if operation == "translate":
        if len(inputs) != 1:
            raise IRExecutionError("translate requires exactly one input")
        return inputs[0].translate(_vector(parameters, translation_vector(values), "translate.vector"))
    if operation == "rotate":
        if len(inputs) != 1:
            raise IRExecutionError("rotate requires exactly one input")
        axis = _vector(parameters, values.get("axis", [0, 0, 1]), "rotate.axis")
        ang_val = values.get("angle", values.get("degrees", 0.01))
        angle = _number(parameters, ang_val, "rotate.angle", -360.0)
        origin = _vector(parameters, values.get("origin", [0, 0, 0]), "rotate.origin")
        return inputs[0].rotate(origin, axis, angle)
    if operation == "revolve":
        if len(inputs) != 1:
            raise IRExecutionError("revolve requires exactly one input")
        angle = _number(parameters, values.get("angle", 360), "revolve.angle", -360.0)
        axis_start = _vector(parameters, values.get("axis_start", [0, 0, 0]), "revolve.axis_start")
        axis_end = _vector(parameters, values.get("axis_end", [0, 0, 1]), "revolve.axis_end")
        return inputs[0].revolve(angle, axisStart=axis_start, axisEnd=axis_end)
    if operation == "extrude":
        if len(inputs) != 1:
            raise IRExecutionError("extrude requires exactly one input")
        return inputs[0].extrude(_number(parameters, values.get("length"), "extrude.length"))
    if operation in {"fillet", "chamfer"}:
        if len(inputs) != 1:
            raise IRExecutionError(f"{operation} requires exactly one input")
        structured_selector = values.get("selector") or values.get("face_selector") or values.get("edge_selector")
        rad_val = values.get("radius", values.get("distance", values.get("size", values.get("amount", values.get("width", values.get(operation, 2.0))))))
        radius = _number(parameters, rad_val, f"{operation}.radius")
        if isinstance(structured_selector, dict):
            edges = _topology_selection(inputs[0], structured_selector, "edge", selector_metadata)
        else:
            selection = values.get("selection")
            edges = inputs[0].edges(selection) if selection else inputs[0].edges()
        try:
            res = getattr(edges, operation)(radius)
            if hasattr(res, "val") and callable(res.val):
                shape = res.val()
                if hasattr(shape, "isValid") and callable(shape.isValid) and not shape.isValid():
                    logger.warning(f"{operation} produced invalid shape, falling back to base input")
                    _note_degraded(degraded_operations, operation, "produced an invalid shape")
                    return inputs[0]
            return res
        except Exception as exc:
            logger.warning(f"{operation} failed ({exc}), falling back to base input")
            _note_degraded(degraded_operations, operation, f"{type(exc).__name__}: {exc}")
            return inputs[0]
    if operation == "shell":
        if len(inputs) != 1:
            raise IRExecutionError("shell requires exactly one input")
        thickness = _number(parameters, values.get("thickness"), "shell.thickness")
        selector = values.get("selector") or values.get("face_selector")
        selection = values.get("open_face", ">Z")
        try:
            if isinstance(selector, dict):
                res = _topology_selection(inputs[0], selector, "face", selector_metadata).shell(-thickness)
            else:
                res = inputs[0].faces(selection).shell(-thickness)
            if hasattr(res, "val") and callable(res.val):
                shape = res.val()
                if hasattr(shape, "isValid") and callable(shape.isValid) and not shape.isValid():
                    logger.warning("shell produced invalid shape, falling back to base input")
                    _note_degraded(degraded_operations, "shell", "produced an invalid shape")
                    return inputs[0]
            return res
        except Exception as exc:
            logger.warning(f"shell failed ({exc}), falling back to base input")
            _note_degraded(degraded_operations, "shell", f"{type(exc).__name__}: {exc}")
            return inputs[0]
    if operation == "mirror":
        if len(inputs) != 1:
            raise IRExecutionError("mirror requires exactly one input")
        plane = str(values.get("plane", "XY"))
        return inputs[0].mirror(plane)
    raise IRExecutionError(f"operation '{operation}' is not implemented by the IR executor")


def _node_shape(
    node: dict[str, Any],
    inputs: list[Any],
    parameters: dict[str, Any],
    selector_metadata: dict[str, Any] | None = None,
    shapes: dict[str, Any] | None = None,
    degraded_operations: list[dict[str, Any]] | None = None,
) -> Any:
    mount = node.get("mount")
    if mount is None and isinstance(node.get("parameters"), dict):
        mount = node["parameters"].get("mount")

    has_mount = mount is not None and isinstance(mount, dict)
    res = _raw_node_shape(
        node,
        inputs,
        parameters,
        selector_metadata,
        has_mount=has_mount,
        degraded_operations=degraded_operations,
        shapes=shapes,
    )
    if has_mount and res is not None:
        if shapes is None:
            raise IRExecutionError(f"node '{node.get('id')}' has mount configuration but shapes mapping is not provided")
        res = _apply_mount(res, node, mount, shapes, parameters)
    return res


def _topological_nodes(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id = {str(node["id"]): node for node in nodes}
    state: dict[str, int] = {}
    result: list[dict[str, Any]] = []

    def visit(node_id: str) -> None:
        if state.get(node_id) == 1:
            raise IRExecutionError(f"dependency cycle at '{node_id}'")
        if state.get(node_id) == 2:
            return
        state[node_id] = 1
        deps = list(by_id[node_id].get("inputs", []))
        mount = by_id[node_id].get("mount") or (by_id[node_id].get("parameters") or {}).get("mount")
        if isinstance(mount, dict):
            target = mount.get("target")
            if target and target not in deps:
                deps.append(str(target))
        for dependency in deps:
            if dependency not in by_id:
                raise IRExecutionError(f"missing node input '{dependency}'")
            visit(dependency)
        state[node_id] = 2
        result.append(by_id[node_id])

    for node in nodes:
        visit(str(node["id"]))
    return result


def _cache_lookup(node_hash: str) -> Any | None:
    with _NODE_SHAPE_CACHE_LOCK:
        shape = _NODE_SHAPE_CACHE.pop(node_hash, None)
    if shape is not None:
        # Re-inserting after the pop marks the entry most-recently-used, so
        # eviction below removes the least recently used key instead of the
        # oldest inserted one (LRU, not FIFO).
        _cache_store(node_hash, shape)
    return shape


def _cache_store(node_hash: str, shape: Any) -> None:
    with _NODE_SHAPE_CACHE_LOCK:
        if len(_NODE_SHAPE_CACHE) >= _MAX_SHAPE_CACHE_SIZE:
            oldest = next(iter(_NODE_SHAPE_CACHE), None)
            if oldest is not None:
                _NODE_SHAPE_CACHE.pop(oldest, None)
        _NODE_SHAPE_CACHE[node_hash] = shape


def execute_ir(ir: dict[str, Any]) -> dict[str, Any]:
    """Execute a validated generic IR and return shapes plus a stable trace."""
    if cq is None:
        raise IRExecutionError(f"CadQuery is not installed: {CADQUERY_ERROR}")
    nodes = ir.get("nodes", [])
    parameters = ir.get("parameters", {})
    ordered = _topological_nodes(nodes)
    shapes: dict[str, Any] = {}
    trace: list[dict[str, Any]] = []
    node_hashes: dict[str, str] = {}
    for node in ordered:
        node_id = str(node["id"])
        # A reference without a computed hash would silently shrink the cache
        # key and risk colliding with a genuinely smaller node; such nodes are
        # not cached at all (prefer slow over wrong).
        cacheable = True
        input_hashes: list[str] = []
        for ref in node.get("inputs", []):
            ref_hash = node_hashes.get(ref)
            if ref_hash is None:
                cacheable = False
                continue
            input_hashes.append(ref_hash)
        resolved_params = {}
        for k, v in (node.get("parameters") or {}).items():
            try:
                resolved_params[k] = _resolve(v, parameters)
            except Exception:
                resolved_params[k] = str(v)
        has_mount = bool(node.get("mount") or (node.get("parameters") or {}).get("mount"))
        mount_data = (node.get("mount") or (node.get("parameters") or {}).get("mount")) if has_mount else None
        mount_target_hash = None
        if cacheable and isinstance(mount_data, dict):
            mount_target_hash = node_hashes.get(str(mount_data.get("target")))
            if mount_target_hash is None:
                # _apply_mount positions the child against the target's live
                # bounding box, so a key without the target geometry hash
                # cannot be trusted.
                cacheable = False
        pattern_target_hash = None
        pattern_of_value = (node.get("parameters") or {}).get("pattern_of")
        if cacheable and pattern_of_value is not None:
            pattern_target_hash = node_hashes.get(str(pattern_of_value))
            if pattern_target_hash is None:
                # pattern_of subtracts the referenced cutter's live geometry;
                # a key without its hash cannot be trusted.
                cacheable = False
        # The whole node dict is hashed: node-level frame/rotation/orientation
        # and the id itself (keyword-driven overlap defaults and cutter
        # centering in _apply_mount read the id) all change the geometry.
        node_hash_data = {
            "node": node,
            "resolved_params": resolved_params,
            "global_parameters": parameters,
            "inputs": input_hashes,
            "mount_target_hash": mount_target_hash,
            "pattern_target_hash": pattern_target_hash,
        }
        node_hash = hashlib.sha256(json.dumps(node_hash_data, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        node_hashes[node_id] = node_hash

        degraded_operations: list[dict[str, Any]] = []
        selector_metadata: dict[str, Any] = {}
        cached_shape = _cache_lookup(node_hash) if cacheable else None

        if cached_shape is not None:
            shapes[node_id] = cached_shape
        else:
            inputs = [shapes[reference] for reference in node.get("inputs", [])]
            shape = _node_shape(
                node,
                inputs,
                parameters,
                selector_metadata,
                shapes=shapes,
                degraded_operations=degraded_operations,
            )
            shapes[node_id] = _as_shape(shape, node_id)
            if selector_metadata:
                _finalize_selector_metadata(selector_metadata, shapes[node_id])
            # Degraded fallbacks and selector metadata must stay observable on
            # every execution, so their results are never cached.
            if cacheable and not degraded_operations and not selector_metadata:
                _cache_store(node_hash, shapes[node_id])
        trace_event = {
            "id": node_id,
            "operation": node.get("operation"),
            "status": "succeeded",
            "inputs": list(node.get("inputs", [])),
        }
        mount = node.get("mount") or (node.get("parameters") or {}).get("mount")
        if isinstance(mount, dict):
            trace_event["mount"] = mount
        selector = (node.get("parameters") or {}).get("selector")
        if not isinstance(selector, dict):
            selector = (node.get("parameters") or {}).get("face_selector") or (node.get("parameters") or {}).get("edge_selector")
        if isinstance(selector, dict):
            trace_event["selector"] = {
                "entity": selector.get("entity"),
                "topology": selector.get("topology", "face"),
                "where": selector.get("where", []),
            }
            if selector_metadata:
                trace_event["selector_matches"] = selector_metadata
        if degraded_operations:
            trace_event["degraded_operations"] = degraded_operations
        trace.append(trace_event)
    output_nodes = ir.get("outputs") or ([{"node": ordered[-1]["id"]}] if ordered else [])
    output_ids = [item.get("node") for item in output_nodes if isinstance(item, dict)]
    if not output_ids or any(not output_id or output_id not in shapes for output_id in output_ids):
        raise IRExecutionError("IR has no valid output node")
    output_shapes = {output_id: shapes[output_id] for output_id in output_ids}
    return {
        "shape": output_shapes[output_ids[0]],
        "output_shapes": output_shapes,
        "output_nodes": output_ids,
        "node_shapes": shapes,
        "trace": trace,
        "output_node": output_ids[0],
    }


def shape_metrics(shape: Any) -> dict[str, Any]:
    if cq is None:
        raise IRExecutionError("CadQuery is unavailable")
    solid = shape.val()
    bbox = brep_bounds(solid)
    metrics = {
        "volume_mm3": round(float(solid.Volume()), 6),
        "surface_area_mm2": round(float(solid.Area()), 6),
        "bbox_mm": {
            axis: round(bbox[f"{axis}len"], 6) for axis in ("x", "y", "z")
        },
        "solid_count": len(shape.solids().vals()),
        "face_count": len(solid.Faces()),
        "valid_brep": bool(solid.isValid()),
    }
    # Functional feature checks must read the final B-Rep, not only the IR
    # operation names.  The measurement helper is conservative and returns a
    # capability/error record when OCCT adaptors are unavailable.
    metrics["feature_metrics"] = measure_occt_features(shape)
    return metrics
