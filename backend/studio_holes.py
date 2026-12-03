"""Bind editable Studio hole regions to IR fields using kernel measurements."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
import math
import re
from typing import Any

try:
    from .ir_registry import POLAR_INSTANCE_LIMIT, polar_instance_diameters, translation_vector
except ImportError:  # pragma: no cover - direct backend module execution
    from ir_registry import POLAR_INSTANCE_LIMIT, polar_instance_diameters, translation_vector


@dataclass(frozen=True)
class HoleTarget:
    cut_id: str
    cutter_id: str
    field_path: str
    value_path: tuple[str | int, ...]
    size_field: str
    diameter_mm: float
    measured_diameter_mm: float
    mouth_mm: tuple[float, float, float]
    pattern_id: str | None = None
    instance_index: int | None = None

    def region(self) -> dict[str, Any]:
        return {
            "cut_id": self.cut_id, "cutter_id": self.cutter_id, "field_path": self.field_path,
            "size_field": self.size_field, "diameter_mm": self.diameter_mm, "mouth_mm": self.mouth_mm,
            **({"pattern_id": self.pattern_id, "instance_index": self.instance_index} if self.pattern_id is not None else {}),
        }


def _number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _near(value: Any, expected: float) -> bool:
    return _number(value) and math.isclose(value, expected, rel_tol=1e-6, abs_tol=1e-5)


def _same_coordinates(left: Any, right: Any) -> bool:
    return len(left) == len(right) and all(_number(a) and _number(b) and abs(a - b) <= 1e-5 for a, b in zip(left, right))


def _record(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _references(value: Any, name: str) -> bool:
    if isinstance(value, str):
        return value.strip() == name or name in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", value)
    if isinstance(value, dict):
        return any(_references(item, name) for item in value.values())
    if isinstance(value, list):
        return any(_references(item, name) for item in value)
    return False


def output_metrics(ir: dict[str, Any], outputs: Any) -> dict[str, Any]:
    """Retrieve the measured output without resolving or evaluating the IR."""
    if not isinstance(outputs, list):
        return {}
    definitions = ir.get("outputs")
    if not isinstance(definitions, list) or len(definitions) != 1:
        return {}
    cut_id = _record(definitions[0]).get("node")
    if not isinstance(cut_id, str):
        return {}
    return next((_record(entry.get("metrics")) for entry in outputs if isinstance(entry, dict) and entry.get("node") == cut_id), {})


def _matches_wall(face: Any, center: tuple[float, float], diameter: float, zmin: float, zmax: float) -> bool:
    face = _record(face)
    axis = face.get("axis")
    height = zmax - zmin
    if "axis_location" in face or "z_bounds_mm" in face:
        location, ends = face.get("axis_location"), face.get("z_bounds_mm")
        placement_matches = (isinstance(location, (list, tuple)) and len(location) == 3
                             and _same_coordinates(location[:2], center) and isinstance(ends, (list, tuple))
                             and _same_coordinates(ends, (zmin, zmax)))
    else:
        # Older manifests have the centroid and extent of the complete wall.
        centroid = face.get("center")
        placement_matches = (isinstance(centroid, (list, tuple))
                             and _same_coordinates(centroid, (*center, (zmin + zmax) / 2))
                             and _near(face.get("extent_mm"), height))
    return (
        isinstance(axis, (list, tuple)) and len(axis) == 3 and _number(axis[2])
        and _same_coordinates((axis[0], axis[1], abs(axis[2])), (0, 0, 1))
        and placement_matches and _near(face.get("diameter_mm"), diameter)
        and _near(face.get("area_mm2"), math.pi * diameter * height)
    )


def _transformed(node: dict[str, Any]) -> bool:
    params = _record(node.get("parameters"))
    return any(node.get(key) or params.get(key) for key in ("mount", "rotation", "orientation"))


def _plain_z_cylinder(node: dict[str, Any]) -> bool:
    return (node.get("operation") == "cylinder" and node.get("kind") == "primitive" and not node.get("inputs")
            and str(node.get("frame") or "xy").lower() == "xy" and not _transformed(node))


def _cylinder_position(values: dict[str, Any]) -> tuple[float, float, float]:
    position = values.get("position") or values.get("origin") or values.get("center") or [0, 0, 0]
    if not isinstance(position, list) or len(position) != 3 or not all(_number(value) for value in position):
        raise ValueError("请选择具有明确 XYZ 位置的 Z 轴圆通孔。")
    return tuple(position)


def _match_wall(walls: list[Any], matched: set[int], center: tuple[float, float], diameter: float, zmin: float, zmax: float) -> float:
    matches = [index for index, face in enumerate(walls) if _matches_wall(face, center, diameter, zmin, zmax)]
    if len(matches) != 1 or matches[0] in matched:
        raise ValueError("无法唯一确认孔口对应的切削特征，请改选。")
    index = matches[0]
    matched.add(index)
    return walls[index]["diameter_mm"]


def _polar_holes(
    cut_id: str, pattern_id: str, by_id: dict[str, tuple[int, dict[str, Any]]], named: dict[str, Any],
    walls: list[Any], zmin: float, zmax: float,
) -> list[HoleTarget]:
    unsupported = "阵列编辑需要单次切削、完整 Z 轴圆阵列和可确认的圆柱刀具。"
    cut = by_id[cut_id][1]
    pattern_index, pattern = by_id[pattern_id]
    values = _record(pattern.get("parameters"))
    pattern_inputs = pattern.get("inputs")
    if _transformed(cut) or _transformed(pattern) or not isinstance(pattern_inputs, list) or len(pattern_inputs) != 1:
        raise ValueError(unsupported)
    if cut_id == pattern_id:
        body_id, cutter_id = pattern_inputs[0], values.get("pattern_of")
    else:
        body_id, cutter_id = cut["inputs"][0], pattern_inputs[0]
        if values.get("pattern_of") is not None:
            raise ValueError(unsupported)
    if any(not isinstance(item, str) or item not in by_id for item in (body_id, cutter_id)):
        raise ValueError(unsupported)
    body, cutter = by_id[body_id][1], by_id[cutter_id][1]
    if body.get("kind") != "primitive" or body.get("inputs"):
        raise ValueError(unsupported)

    dependencies = {cut_id, pattern_id, body_id, cutter_id}
    offset = [0, 0, 0]
    if cutter.get("operation") == "translate":
        inputs = cutter.get("inputs")
        if (_transformed(cutter) or not isinstance(inputs, list) or len(inputs) != 1
            or not isinstance(inputs[0], str) or inputs[0] not in by_id or inputs[0] in dependencies):
            raise ValueError(unsupported)
        offset = translation_vector(_record(cutter.get("parameters")))
        if not isinstance(offset, list) or len(offset) != 3 or not all(_number(value) for value in offset):
            raise ValueError(unsupported)
        dependencies.add(inputs[0])
        cutter = by_id[inputs[0]][1]
    if not _plain_z_cylinder(cutter) or dependencies != set(by_id):
        raise ValueError(unsupported)
    count = values.get("count", 2)
    angle = values.get("angle", 360)
    axis = values.get("axis", [0, 0, 1])
    if (not _number(count) or not 2 <= count <= POLAR_INSTANCE_LIMIT or int(count) != count
        or not _number(angle) or angle != 360 or axis not in ([0, 0, 1], [0, 0, -1], "z", "+z", "-z")):
        raise ValueError(unsupported)
    if len(walls) != int(count):
        raise ValueError("无法将阵列实例与完整孔壁一一对应，请改选模型。")
    direction = -1 if axis in ([0, 0, -1], "-z") else 1
    sizes = polar_instance_diameters(values)
    params = _record(cutter.get("parameters"))
    size = params.get("radius")
    unit_factor = 2
    if size is None:
        size, unit_factor = params.get("diameter"), 1
    if isinstance(size, str):
        size = _record(named.get(size.strip())).get("value")
    if not _number(size) or size <= 0:
        raise ValueError(unsupported)
    start_x, start_y, _ = _cylinder_position(params)
    start_x, start_y = start_x + offset[0], start_y + offset[1]
    targets = []
    matched: set[int] = set()
    for index in range(int(count)):
        theta = direction * math.tau * index / count
        cosine, sine = math.cos(theta), math.sin(theta)
        center = (start_x * cosine - start_y * sine, start_x * sine + start_y * cosine)
        diameter = sizes.get(str(index), size * unit_factor)
        measured = _match_wall(walls, matched, center, diameter, zmin, zmax)
        targets.append(HoleTarget(
            cut_id, f"instance_{index + 1}", f"nodes[{pattern_index}].parameters.instance_diameters[{index}]",
            ("nodes", pattern_index, "parameters", "instance_diameters", str(index)),
            "diameter", diameter, measured, (*center, zmax), pattern_id, index,
        ))
    return targets


def validate_hole_clearance(targets: list[HoleTarget], diameter_overrides: dict[str, float] | None = None) -> None:
    """Check pairwise clearance using the verified opening centers."""
    diameters = diameter_overrides or {}
    for first, second in combinations(targets, 2):
        center_distance = math.dist(first.mouth_mm[:2], second.mouth_mm[:2])
        first_radius = diameters.get(first.cutter_id, first.diameter_mm) / 2
        second_radius = diameters.get(second.cutter_id, second.diameter_mm) / 2
        if center_distance <= first_radius + second_radius + 1e-5:
            raise ValueError(f"孔口 {first.cutter_id} 与 {second.cutter_id} 相交或相切，请缩小孔径。")


def inspect_holes(ir: dict[str, Any], metrics: dict[str, Any]) -> list[HoleTarget]:
    """Require a one-to-one mapping between plain Z cutters and full measured walls."""
    nodes, outputs = ir.get("nodes"), ir.get("outputs")
    unsupported = "请选择由单一末端切削形成的独立 Z 轴圆通孔。"
    if (ir.get("schema_version") != "0.2" or ir.get("units") != "mm"
        or not isinstance(nodes, list) or len(nodes) < 3
        or not isinstance(outputs, list) or len(outputs) != 1):
        raise ValueError(unsupported)
    cut_id = _record(outputs[0]).get("node")
    by_id = {_record(node).get("id"): (index, node) for index, node in enumerate(nodes)
             if isinstance(_record(node).get("id"), str)}
    cut = _record(by_id.get(cut_id, (0, None))[1]) if isinstance(cut_id, str) else {}
    inputs = cut.get("inputs")
    if (cut.get("operation") not in ("cut", "polar_pattern") or _transformed(cut) or not isinstance(inputs, list)
        or not inputs or any(not isinstance(item, str) or item not in by_id for item in inputs) or len(by_id) != len(nodes)):
        raise ValueError(unsupported)

    features = _record(metrics.get("feature_metrics"))
    bounds = _record(features.get("bounds_mm"))
    zmin, zmax = bounds.get("zmin"), bounds.get("zmax")
    walls = features.get("hole_faces")
    if (metrics.get("valid_brep") is not True or metrics.get("solid_count") != 1
        or features.get("occt_available") is not True or features.get("error")
        or not _number(zmin) or not _number(zmax) or zmax <= zmin
        or not isinstance(walls, list)):
        raise ValueError("无法将切削节点与完整孔壁一一对应，请改选模型。")

    named = _record(ir.get("parameters"))
    pattern_id = cut_id if cut.get("operation") == "polar_pattern" else None
    if len(inputs) == 2 and by_id[inputs[1]][1].get("operation") == "polar_pattern":
        pattern_id = inputs[1]
    if pattern_id is not None:
        targets = _polar_holes(cut_id, pattern_id, by_id, named, walls, zmin, zmax)
        validate_hole_clearance(targets)
        return targets

    body = by_id[inputs[0]][1]
    if len(inputs) != len(nodes) - 1 or set([cut_id, *inputs]) != set(by_id) or body.get("kind") != "primitive" or body.get("inputs"):
        raise ValueError(unsupported)
    if len(walls) != len(inputs) - 1:
        raise ValueError("无法将切削节点与完整孔壁一一对应，请改选模型。")
    targets = []
    matched_walls = set()
    for cutter_id in inputs[1:]:
        index, cutter = by_id[cutter_id]
        params = _record(cutter.get("parameters"))
        if not _plain_z_cylinder(cutter):
            raise ValueError(unsupported)
        position = _cylinder_position(params)
        center = (position[0], position[1])
        size_field = "radius" if params.get("radius") is not None else "diameter"
        size = params.get(size_field)
        if isinstance(size, str):
            name = size.strip()
            parameter = _record(named.get(name))
            if parameter.get("unit") != "mm" or parameter.get("role") != "dimension" or parameter.get("expression"):
                raise ValueError("请选择使用独立毫米尺寸参数的通孔。")
            for other in nodes:
                values = _record(other.get("parameters"))
                if other is cutter:
                    values = {key: value for key, value in values.items() if key != size_field}
                if _references([values, *(other.get(key) for key in ("mount", "rotation", "orientation"))], name):
                    raise ValueError("孔径参数被其他字段或特征共用，请改选独立的孔径。")
            if any(key != name and _references(entry, name) for key, entry in named.items()):
                raise ValueError("孔径参数被其他参数共用，请改选独立的孔径。")
            size = parameter.get("value")
            field_path, value_path = f"parameters.{name}.value", ("parameters", name, "value")
        else:
            field_path = f"nodes[{index}].parameters.{size_field}"
            value_path = ("nodes", index, "parameters", size_field)
        if not _number(size) or size <= 0:
            raise ValueError("请选择具有有限正孔径的圆通孔。")
        diameter = size * 2 if size_field == "radius" else size
        measured = _match_wall(walls, matched_walls, center, diameter, zmin, zmax)
        targets.append(HoleTarget(cut_id, cutter_id, field_path, value_path, size_field, diameter,
                                  measured, (*center, zmax)))
    validate_hole_clearance(targets)
    return targets


def describe_holes(ir: dict[str, Any], metrics: dict[str, Any]) -> dict[str, Any]:
    try:
        return {"targets": [hole.region() for hole in inspect_holes(ir, metrics)]}
    except (OverflowError, ValueError) as exc:
        return {"targets": [], "reason": str(exc)}


def same_ir(left: Any, right: Any) -> bool:
    """Compare JSON without treating a boolean as a number."""
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(same_ir(value, right[key]) for key, value in left.items())
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(same_ir(a, b) for a, b in zip(left, right))
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    return left == right


def verify_hole_geometry(
    before: list[HoleTarget], after: list[HoleTarget], parent_metrics: dict[str, Any],
    revised_metrics: dict[str, Any], cutter_id: str, diameter: float,
) -> None:
    by_id = {target.cutter_id: target for target in after}
    if set(by_id) != {target.cutter_id for target in before}:
        raise ValueError("重编译改变了通孔的数量或目标身份。")
    for target in before:
        measured = by_id[target.cutter_id]
        expected_diameter = diameter if target.cutter_id == cutter_id else target.measured_diameter_mm
        if (measured.field_path != target.field_path or not _same_coordinates(measured.mouth_mm, target.mouth_mm)
            or not _near(measured.measured_diameter_mm, expected_diameter)):
            raise ValueError("重编译改变了未选孔或未通过目标孔径校验。")
        if target.cutter_id == cutter_id and measured.measured_diameter_mm == target.measured_diameter_mm:
            raise ValueError("目标孔径的改动低于内核量测精度。")
    old_bounds = parent_metrics["feature_metrics"]["bounds_mm"]
    new_bounds = revised_metrics["feature_metrics"]["bounds_mm"]
    axes = ("xmin", "xmax", "ymin", "ymax", "zmin", "zmax")
    if not _same_coordinates([new_bounds.get(key) for key in axes], [old_bounds.get(key) for key in axes]):
        raise ValueError("重编译改变了包围盒。")
    old_diameter = next(target.diameter_mm for target in before if target.cutter_id == cutter_id)
    height = old_bounds["zmax"] - old_bounds["zmin"]
    old_volume = parent_metrics.get("volume_mm3")
    if not _number(old_volume) or not _near(revised_metrics.get("volume_mm3"), old_volume - math.pi * (diameter**2 - old_diameter**2) * height / 4):
        raise ValueError("重编译的体积变化与局部孔径改动不一致。")
