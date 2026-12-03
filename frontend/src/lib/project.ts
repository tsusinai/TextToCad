import { fetchReopenManifest } from './api';
import { findThroughHoles, throughHoleRevision } from './throughHole';
import type { HistoryItem, IrCompileResult, MaterialType, ModelParameters, ModelResult, ProcessType, StudioRevision } from '../types';

export interface ProjectLocation {
  headId: string;
  activeId: string;
}

type JsonObject = Record<string, unknown>;

const PROJECT_FORMATS = ['glb', 'stl', 'step', '3mf'] as const;
const MAX_PROJECT_VERSIONS = 64;

export function isModelId(value: unknown): value is string {
  return typeof value === 'string' && /^[0-9a-f]{32}$/.test(value);
}

export function readProjectLocation(): ProjectLocation | null {
  const params = new URLSearchParams(window.location.search);
  const headId = params.get('project');
  return headId === null ? null : { headId, activeId: params.get('version') ?? headId };
}

export function writeProjectLocation(project: ProjectLocation | null) {
  const url = new URL(window.location.href);
  url.searchParams.delete('project');
  url.searchParams.delete('version');
  if (project) {
    url.searchParams.set('project', project.headId);
    if (project.activeId !== project.headId) url.searchParams.set('version', project.activeId);
  }
  window.history.replaceState(window.history.state, '', url);
}

function record(value: unknown): JsonObject | undefined {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as JsonObject : undefined;
}

function parseManifest(payload: unknown, modelId: string) {
  const manifest = record(payload);
  const ir = record(manifest?.design_ir);
  const metrics = record(manifest?.geometry_metrics);
  const files = record(manifest?.artifacts);
  if (!manifest || manifest.model_id !== modelId || manifest.units !== 'mm'
    || !ir || (ir.schema_version !== '0.2' && ir.schema_version !== '0.3') || ir.units !== 'mm'
    || metrics?.valid_brep !== true || !files) {
    throw new Error('存档缺少兼容的 IR、几何量测或工件记录。');
  }
  const artifacts: Record<string, string> = {};
  for (const format of PROJECT_FORMATS) {
    if (!Object.hasOwn(files, format)) continue;
    const path = `/v1/models/${modelId}/download?format=${format}`;
    if (files[format] !== path) throw new Error('存档包含无效的工件地址。');
    artifacts[format] = path;
  }
  if (!artifacts.glb) throw new Error('存档缺少 GLB 工件。');

  let revision: StudioRevision | undefined;
  if (Object.hasOwn(manifest, 'studio_revision')) {
    const metadata = record(manifest.studio_revision);
    if (metadata?.schema_version !== 1 || metadata.kind !== 'through_hole' || !isModelId(metadata.parent_id)
      || typeof metadata.cutter_id !== 'string' || typeof metadata.field_path !== 'string'
      || typeof metadata.diameter_mm !== 'number' || !Number.isFinite(metadata.diameter_mm) || metadata.diameter_mm <= 0
      || !artifacts.stl) throw new Error('不兼容的通孔修订记录。');
    revision = {
      schema_version: 1, kind: 'through_hole', parent_id: metadata.parent_id, cutter_id: metadata.cutter_id,
      field_path: metadata.field_path, diameter_mm: metadata.diameter_mm,
    };
  }
  return { modelId, manifest, ir, metrics, artifacts, revision };
}

type ArchivedModel = ReturnType<typeof parseManifest>;

function originalItem({ modelId, manifest, ir, metrics, artifacts }: ArchivedModel): HistoryItem {
  const parameters = record(manifest.parameters);
  const bbox = record(metrics.bbox_mm);
  const process = manifest.process as ProcessType;
  const material = parameters?.material as MaterialType;
  if (!parameters || !['fdm', 'sla', 'cnc', 'injection'].includes(process)
    || !['pla', 'petg', 'abs', 'resin', 'aluminum'].includes(material)
    || ![bbox?.x, bbox?.y, bbox?.z].every((value) => typeof value === 'number' && Number.isFinite(value) && value > 0)) {
    throw new Error('原版存档缺少有效的模型参数。');
  }
  const title = typeof manifest.title === 'string' && manifest.title ? manifest.title : '原版模型';
  const intent = record(ir.document)?.intent;
  const result: ModelResult = {
    model_id: modelId, title, process, artifacts, design_ir: ir,
    parameters: { ...parameters, width: bbox!.x, depth: bbox!.y, height: bbox!.z } as unknown as ModelParameters,
    checks: record(manifest.checks) ?? {},
    analysis: { ...record(manifest.analysis), studio_holes: manifest.studio_holes },
  };
  return { id: modelId, title, prompt: typeof intent === 'string' ? intent : title, createdAt: 0, process, material, result };
}

export function revisedItem(base: HistoryItem, result: ModelResult, diameter: number, createdAt = Date.now()): HistoryItem {
  return { ...base, id: result.model_id, title: `${result.title} · Ø${diameter} mm`, createdAt, parentId: base.id, result };
}

export async function loadStudioProject(project: ProjectLocation, signal: AbortSignal) {
  if (!isModelId(project.headId) || !isModelId(project.activeId)) throw new Error('请输入 32 位十六进制项目版本 ID。');

  const chain: ArchivedModel[] = [];
  const seen = new Set<string>();
  let id: string | undefined = project.headId;
  while (id) {
    if (seen.has(id) || chain.length >= MAX_PROJECT_VERSIONS) throw new Error('版本链存在循环或超过可读取长度。');
    seen.add(id);
    const version = parseManifest(await fetchReopenManifest(id, signal), id);
    chain.push(version);
    id = version.revision?.parent_id;
  }
  if (!seen.has(project.activeId)) throw new Error('所选版本不属于此项目。');

  const root = chain.pop()!;
  let base = originalItem(root);
  const items = [base];
  for (const { modelId, ir, metrics, manifest, artifacts, revision } of chain.reverse()) {
    const previous = base.result!;
    const hole = findThroughHoles(previous).holes.find((candidate) => candidate.cutterId === revision?.cutter_id);
    const validation = record(manifest.compile_validation);
    if (!revision || !hole || !Array.isArray(validation?.trace)) throw new Error('存档缺少可复核的通孔编译证据。');
    const compiled = {
      ...validation, model_id: modelId, design_ir: ir, metrics, artifacts, studio_revision: revision,
      studio_holes: record(manifest.studio_holes),
    } as IrCompileResult;
    const result = throughHoleRevision(previous, hole, revision.diameter_mm, compiled);
    base = revisedItem(base, result, revision.diameter_mm, 0);
    items.push(base);
  }
  return items.reverse();
}
