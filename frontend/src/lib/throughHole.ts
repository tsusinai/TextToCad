import type { IrCompileResult, ModelResult } from '../types';

type RecordValue = Record<string, unknown>;
type BoreMetrics = { bbox: { x: number; y: number; z: number }; volume: number };

export interface ThroughHole {
  modelId: string;
  ir: RecordValue;
  cutId: string;
  cutterId: string;
  cutterIndex: number;
  mouth: [number, number, number];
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

function boreMetrics(value: unknown): BoreMetrics | null {
  const metrics = record(value);
  const bbox = record(metrics?.bbox_mm);
  if (metrics?.valid_brep !== true || metrics.solid_count !== 1 || !positive(metrics.volume_mm3)
    || !positive(bbox?.x) || !positive(bbox.y) || !positive(bbox.z)) return null;

  return { bbox: { x: bbox.x, y: bbox.y, z: bbox.z }, volume: metrics.volume_mm3 };
}

function resolveRegion(result: ModelResult, value: unknown): ThroughHole | null {
  const ir = result.design_ir;
  const region = record(value);
  if (ir?.schema_version !== '0.2' || ir.units !== 'mm' || !Array.isArray(ir.nodes)
    || !Array.isArray(ir.outputs) || ir.outputs.length !== 1 || !region) return null;
  const { cutter_id: cutterId, cut_id: cutId, size_field: sizeField, diameter_mm: diameter, mouth_mm: mouth } = region;
  if (typeof cutId !== 'string' || cutId !== record(ir.outputs[0])?.node || typeof cutterId !== 'string'
    || (sizeField !== 'radius' && sizeField !== 'diameter') || !positive(diameter)
    || !Array.isArray(mouth) || mouth.length !== 3 || !mouth.every(Number.isFinite)) return null;
  const nodes = ir.nodes.map(record);
  const cut = nodes.find((node) => node?.id === cutId);
  const cutterIndex = nodes.findIndex((node) => node?.id === cutterId);
  const cutter = nodes[cutterIndex];
  const params = record(cutter?.parameters);
  if (cut?.operation !== 'cut' || !Array.isArray(cut.inputs) || !cut.inputs.slice(1).includes(cutterId)
    || cutter?.operation !== 'cylinder' || !params || sizeField !== (params.radius == null ? 'diameter' : 'radius')) return null;
  const named = record(ir.parameters) ?? {};
  const raw = params[sizeField];
  const parameterName = typeof raw === 'string' ? raw.trim() : undefined;
  const size = parameterName && Object.hasOwn(named, parameterName) ? record(named[parameterName])?.value : raw;
  const fieldPath = parameterName ? `parameters.${parameterName}.value` : `nodes[${cutterIndex}].parameters.${sizeField}`;
  if (!positive(size) || (sizeField === 'radius' ? size * 2 : size) !== diameter || region.field_path !== fieldPath) return null;
  const outputs = result.analysis?.output_metrics;
  const output = Array.isArray(outputs) ? outputs.map(record).find((entry) => entry?.node === cutId) : undefined;
  const metrics = boreMetrics(output?.metrics);
  if (!metrics) return null;
  return { modelId: result.model_id, ir, cutId, cutterId, cutterIndex, mouth: [mouth[0], mouth[1], mouth[2]], sizeField, parameterName, fieldPath, diameter, metrics };
}

export function findThroughHoles(result: ModelResult): { holes: ThroughHole[]; reason?: string } {
  const inspection = record(result.analysis?.studio_holes);
  if (!result.artifacts?.glb || !inspection) return { holes: [] };
  if (typeof inspection.reason === 'string') return { holes: [], reason: inspection.reason };
  const nodes = result.design_ir?.nodes;
  if (Array.isArray(inspection.targets) && inspection.targets.length > 0 && Array.isArray(nodes)
    && inspection.targets.length === nodes.length - 2) {
    const holes = inspection.targets.map((target) => resolveRegion(result, target));
    if (holes.every((hole) => hole !== null) && new Set(holes.map((hole) => hole.cutterId)).size === holes.length) return { holes };
  }
  return { holes: [], reason: '无法确认当前版本的孔口与切削节点，请改选。' };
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
  if (hole.modelId !== base.model_id || compiled?.valid !== true || compiled.output_node !== hole.cutId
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

  const measured = boreMetrics(compiled.metrics);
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
  const result = {
    model_id,
    title: base.title,
    parameters: { ...base.parameters, width: measured.bbox.x, depth: measured.bbox.y, height: measured.bbox.z },
    process: base.process,
    checks: { valid_brep: true, bbox_mm: compiled.metrics.bbox_mm },
    analysis: { output_metrics: [{ node: hole.cutId, metrics: compiled.metrics }], studio_holes: compiled.studio_holes },
    artifacts,
    design_ir: compiled.design_ir,
  };
  const previous = findThroughHoles(base).holes;
  const revised = new Map(findThroughHoles(result).holes.map((target) => [target.cutterId, target]));
  if (!previous.some((target) => target.cutterId === hole.cutterId) || revised.size !== previous.length
    || !previous.every((target) => {
      const candidate = revised.get(target.cutterId);
      return candidate && candidate.fieldPath === target.fieldPath && candidate.cutId === target.cutId
        && candidate.mouth.every((coordinate, index) => Math.abs(coordinate - target.mouth[index]) <= 1e-5)
        && near(candidate.diameter, target.cutterId === hole.cutterId ? diameter : target.diameter);
    })) {
    throw new Error('重编译未能复核所选孔和其余孔的位置与直径。');
  }
  return result;
}
