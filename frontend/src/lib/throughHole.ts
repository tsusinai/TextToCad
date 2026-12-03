import type { IrCompileResult, ModelResult } from '../types';

type RecordValue = Record<string, unknown>;
type BoreMetrics = { bbox: { x: number; y: number; z: number }; volume: number };

export interface ThroughHole {
  ir: RecordValue;
  cutId: string;
  cutterId: string;
  cutterIndex: number;
  center: [number, number];
  sizeField: 'radius' | 'diameter';
  parameterName?: string;
  fieldPath: string;
  diameter: number;
  metrics: BoreMetrics;
}

function record(value: unknown): RecordValue | undefined {
  if (value && typeof value === 'object' && !Array.isArray(value)) return value as RecordValue;
}

function positive(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value > 0;
}

function near(value: unknown, target: number) {
  return typeof value === 'number' && Math.abs(value - target) <= Math.max(1e-5, Math.abs(target) * 1e-6);
}

function boreMetrics(value: unknown, diameter: number, [x, y]: [number, number]): BoreMetrics | null {
  const metrics = record(value);
  const bbox = record(metrics?.bbox_mm);
  if (metrics?.valid_brep !== true || metrics.solid_count !== 1 || !positive(metrics.volume_mm3)
    || !positive(bbox?.x) || !positive(bbox.y) || !positive(bbox.z)) return null;

  const features = record(metrics.feature_metrics);
  if (features?.occt_available !== true || features.error || !Array.isArray(features.hole_faces)) return null;
  const height = bbox.z;
  // The internal cylinder must span the full Z height with a complete circumference.
  const through = features.hole_faces.some((value: unknown) => {
    const face = record(value);
    const axis = face?.axis;
    const center = face?.center;
    return Array.isArray(axis) && near(axis[0], 0) && near(axis[1], 0) && near(Math.abs(axis[2]), 1)
      && Array.isArray(center) && near(center[0], x) && near(center[1], y)
      && near(face?.diameter_mm, diameter) && near(face?.extent_mm, height)
      && near(face?.area_mm2, Math.PI * diameter * height);
  });
  return through ? { bbox: { x: bbox.x, y: bbox.y, z: height }, volume: metrics.volume_mm3 } : null;
}

function references(value: unknown, name: string): boolean {
  if (typeof value === 'string') return value.trim() === name || Boolean(value.match(/[A-Za-z_][A-Za-z0-9_]*/g)?.includes(name));
  if (value && typeof value === 'object') return Object.values(value).some((entry) => references(entry, name));
  return false;
}

export function findThroughHole(result: ModelResult): ThroughHole | null {
  const ir = result.design_ir;
  if (!result.artifacts?.glb || ir?.schema_version !== '0.2' || ir.units !== 'mm'
    || !Array.isArray(ir.nodes) || ir.nodes.length !== 3
    || !Array.isArray(ir.outputs) || ir.outputs.length !== 1) return null;

  const nodes = ir.nodes.map(record);
  const cutId = record(ir.outputs[0])?.node;
  if (typeof cutId !== 'string') return null;
  const cut = nodes.find((node) => node?.id === cutId);
  const cutParams = record(cut?.parameters);
  if (cut?.operation !== 'cut' || cut.mount || cutParams?.mount
    || !Array.isArray(cut.inputs) || cut.inputs.length !== 2) return null;
  const [bodyId, cutterId] = cut.inputs;
  if (typeof cutterId !== 'string' || new Set([cutId, bodyId, cutterId]).size !== 3) return null;
  const body = nodes.find((node) => node?.id === bodyId);
  const cutterIndex = nodes.findIndex((node) => node?.id === cutterId);
  const cutter = nodes[cutterIndex];
  const params = record(cutter?.parameters);
  if (body?.kind !== 'primitive' || (Array.isArray(body.inputs) && body.inputs.length > 0)
    || cutter?.operation !== 'cylinder' || cutter?.kind !== 'primitive'
    || (Array.isArray(cutter.inputs) && cutter.inputs.length > 0) || !params
    || (cutter.frame != null && String(cutter.frame).toLowerCase() !== 'xy')
    || cutter.mount || cutter.rotation || cutter.orientation || params.mount || params.rotation || params.orientation) return null;

  const position = params.position ?? params.origin ?? params.center ?? [0, 0, 0];
  if (!Array.isArray(position) || position.length !== 3 || !position.every(Number.isFinite)) return null;
  const center: [number, number] = [position[0], position[1]];
  const sizeField = params.radius == null ? 'diameter' : 'radius';
  const named = record(ir.parameters) ?? {};
  const raw = params[sizeField];
  const parameterName = typeof raw === 'string' ? raw.trim() : undefined;
  let size: unknown = raw;
  if (parameterName) {
    const parameter = record(named[parameterName]);
    if (!parameter || parameter.unit !== 'mm' || parameter.role !== 'dimension' || parameter.expression) return null;
    const otherCutterParams = { ...params };
    delete otherCutterParams[sizeField];
    const shared = [body.parameters, body.rotation, body.orientation, body.mount, cutParams, otherCutterParams]
      .some((entry) => references(entry, parameterName))
      || Object.entries(named).some(([name, entry]) => name !== parameterName && references(record(entry)?.value, parameterName));
    if (shared) return null;
    size = parameter.value;
  }
  if (!positive(size)) return null;

  const diameter = sizeField === 'radius' ? size * 2 : size;
  const outputs = result.analysis?.output_metrics;
  const output = Array.isArray(outputs) ? outputs.map(record).find((entry) => entry?.node === cutId) : undefined;
  const metrics = boreMetrics(output?.metrics, diameter, center);
  if (!metrics) return null;

  const fieldPath = parameterName ? `parameters.${parameterName}.value` : `nodes[${cutterIndex}].parameters.${sizeField}`;
  return { ir, cutId, cutterId, cutterIndex, center, sizeField, parameterName, fieldPath, diameter, metrics };
}

export function patchThroughHole(hole: ThroughHole, diameter: number) {
  if (!positive(diameter) || diameter === hole.diameter) throw new Error('请输入与当前值不同的正数直径。');
  const ir = structuredClone(hole.ir);
  const size = hole.sizeField === 'radius' ? diameter / 2 : diameter;
  if (hole.parameterName) {
    const parameters = ir.parameters as Record<string, { value: number }>;
    parameters[hole.parameterName].value = size;
  } else {
    const nodes = ir.nodes as Array<{ parameters: RecordValue }>;
    nodes[hole.cutterIndex].parameters[hole.sizeField] = size;
  }
  return ir;
}

function sameJson(left: unknown, right: unknown): boolean {
  if (left === right) return true;
  if (Array.isArray(left) && Array.isArray(right)) {
    return left.length === right.length && left.every((value, index) => sameJson(value, right[index]));
  }
  const a = record(left);
  const b = record(right);
  return Boolean(a && b && Object.keys(a).length === Object.keys(b).length
    && Object.entries(a).every(([key, value]) => Object.hasOwn(b, key) && sameJson(value, b[key])));
}

export function throughHoleRevision(base: ModelResult, hole: ThroughHole, diameter: number, compiled: IrCompileResult): ModelResult {
  if (compiled?.valid !== true || compiled.output_node !== hole.cutId
    || compiled.constraints?.valid !== true || compiled.output_quality?.valid !== true) {
    throw new Error('重编译未通过约束和几何校验。');
  }
  const degradation = compiled.trace?.flatMap((entry) => entry.degraded_operations ?? [])[0];
  if (degradation) throw new Error(`内核执行降级。${degradation.reason}`);

  const revision = compiled.studio_revision;
  if (revision?.schema_version !== 1 || revision.kind !== 'through_hole'
    || revision.parent_id !== base.model_id || revision.cutter_id !== hole.cutterId
    || revision.field_path !== hole.fieldPath || revision.diameter_mm !== diameter
    || !compiled.design_ir || !sameJson(patchThroughHole(hole, diameter), compiled.design_ir)) {
    throw new Error('修订记录与原版 IR 或所选孔径不一致。');
  }

  const measured = boreMetrics(compiled.metrics, diameter, hole.center);
  const { bbox, volume } = hole.metrics;
  const expectedVolume = volume - Math.PI * (diameter ** 2 - hole.diameter ** 2) * bbox.z / 4;
  if (!measured || !near(measured.bbox.x, bbox.x) || !near(measured.bbox.y, bbox.y)
    || !near(measured.bbox.z, bbox.z) || !near(measured.volume, expectedVolume)) {
    throw new Error('内核量测未确认目标孔径、轴向贯通和预期的体积变化。');
  }

  const { model_id, artifacts } = compiled;
  if (typeof model_id !== 'string' || !/^[0-9a-f]{32}$/.test(model_id) || model_id === base.model_id || !artifacts?.glb) {
    throw new Error('重编译缺少可载入的 GLB 工件。');
  }
  return {
    model_id,
    title: base.title,
    parameters: { ...base.parameters, width: measured.bbox.x, depth: measured.bbox.y, height: measured.bbox.z },
    process: base.process,
    checks: { valid_brep: true, bbox_mm: compiled.metrics.bbox_mm },
    analysis: { output_metrics: [{ node: hole.cutId, metrics: compiled.metrics }] },
    artifacts,
    design_ir: compiled.design_ir,
  };
}
