import type { IrCompileResult, ModelResult } from '../types';

type RecordValue = Record<string, unknown>;
type BoreMetrics = { bbox: { x: number; y: number; z: number }; volume: number };

export interface ThroughHole {
  modelId: string;
  ir: RecordValue;
  cutId: string;
  cutterId: string;
  nodeIndex: number;
  mouth: [number, number, number];
  sizeField: 'radius' | 'diameter';
  parameterName?: string;
  pattern?: { id: string; index: number; count: number };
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

function namedSize(raw: unknown, ir: RecordValue): unknown {
  const named = record(ir.parameters);
  return typeof raw === 'string' && named && Object.hasOwn(named, raw.trim())
    ? record(named[raw.trim()])?.value : raw;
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
  const patternId = region.pattern_id;
  const nodeIndex = nodes.findIndex((node) => node?.id === (patternId ?? cutterId));
  const cutter = nodes[nodeIndex];
  const params = record(cutter?.parameters);
  const outputs = result.analysis?.output_metrics;
  const output = Array.isArray(outputs) ? outputs.map(record).find((entry) => entry?.node === cutId) : undefined;
  const metrics = boreMetrics(output?.metrics);
  if (!params || !metrics) return null;
  const base = { modelId: result.model_id, ir, cutId, cutterId, nodeIndex, diameter, metrics,
    mouth: [mouth[0], mouth[1], mouth[2]] as [number, number, number] };

  if (typeof patternId === 'string') {
    const index = region.instance_index;
    const count = params.count ?? 2;
    const patternInputs = cutter?.inputs;
    if (cutter?.operation !== 'polar_pattern' || !Array.isArray(patternInputs) || patternInputs.length !== 1
      || typeof index !== 'number' || !Number.isInteger(index) || typeof count !== 'number' || !Number.isInteger(count)
      || count < 2 || index < 0 || index >= count || cutterId !== `instance_${index + 1}` || sizeField !== 'diameter') return null;
    if (patternId === cutId ? typeof params.pattern_of !== 'string'
      : cut?.operation !== 'cut' || !Array.isArray(cut.inputs) || cut.inputs.length !== 2
        || cut.inputs[1] !== patternId || params.pattern_of != null) return null;
    const source = nodes.find((node) => node?.id === (params.pattern_of ?? patternInputs[0]));
    const seedId = source?.operation === 'translate' && Array.isArray(source.inputs) ? source.inputs[0] : undefined;
    const seed = seedId === undefined ? source : nodes.find((node) => node?.id === seedId);
    const seedParams = record(seed?.parameters);
    if (seed?.operation !== 'cylinder' || !seedParams) return null;
    const nominal = namedSize(seedParams.radius ?? seedParams.diameter, ir);
    const overrides = record(params.instance_diameters);
    const expected = overrides && Object.hasOwn(overrides, index) ? overrides[index]
      : positive(nominal) ? nominal * (seedParams.radius == null ? 1 : 2) : undefined;
    const fieldPath = `nodes[${nodeIndex}].parameters.instance_diameters[${index}]`;
    if (expected !== diameter || region.field_path !== fieldPath) return null;
    return { ...base, sizeField, fieldPath, pattern: { id: patternId, index, count } };
  }

  if (cut?.operation !== 'cut' || !Array.isArray(cut.inputs) || !cut.inputs.slice(1).includes(cutterId)
    || cutter?.operation !== 'cylinder' || sizeField !== (params.radius == null ? 'diameter' : 'radius')) return null;
  const raw = params[sizeField];
  const parameterName = typeof raw === 'string' ? raw.trim() : undefined;
  const size = namedSize(raw, ir);
  const fieldPath = parameterName ? `parameters.${parameterName}.value` : `nodes[${nodeIndex}].parameters.${sizeField}`;
  if (!positive(size) || (sizeField === 'radius' ? size * 2 : size) !== diameter || region.field_path !== fieldPath) return null;
  return { ...base, sizeField, parameterName, fieldPath };
}

export function findThroughHoles(result: ModelResult): { holes: ThroughHole[]; reason?: string } {
  const inspection = record(result.analysis?.studio_holes);
  if (!result.artifacts?.glb || !inspection) return { holes: [] };
  if (typeof inspection.reason === 'string') return { holes: [], reason: inspection.reason };
  const nodes = result.design_ir?.nodes;
  if (Array.isArray(inspection.targets) && inspection.targets.length > 0 && Array.isArray(nodes)) {
    const holes = inspection.targets.map((target) => resolveRegion(result, target));
    if (holes.every((hole) => hole !== null) && new Set(holes.map((hole) => hole.cutterId)).size === holes.length) {
      const pattern = holes[0].pattern;
      const count = pattern?.count ?? nodes.length - 2;
      if (holes.length === count && holes.every((hole) => hole.pattern?.id === pattern?.id)) return { holes };
    }
  }
  return { holes: [], reason: '无法确认当前版本的孔口与切削节点，请改选。' };
}

export function patchThroughHole(hole: ThroughHole, diameter: number) {
  if (!positive(diameter) || diameter === hole.diameter) throw new Error('请输入与当前值不同的正数直径。');
  const ir = structuredClone(hole.ir);
  const size = hole.sizeField === 'radius' ? diameter / 2 : diameter;
  if (hole.pattern) {
    const { parameters } = (ir.nodes as Array<{ parameters: RecordValue }>)[hole.nodeIndex];
    parameters.instance_diameters = { ...record(parameters.instance_diameters), [hole.pattern.index]: size };
  } else if (hole.parameterName) {
    const parameters = ir.parameters as Record<string, { value: number }>;
    parameters[hole.parameterName].value = size;
  } else {
    const nodes = ir.nodes as Array<{ parameters: RecordValue }>;
    nodes[hole.nodeIndex].parameters[hole.sizeField] = size;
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
