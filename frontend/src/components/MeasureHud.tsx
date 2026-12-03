import { useEffect, useState } from 'react';
import { X, Ruler, ShieldCheck, ShieldAlert } from 'lucide-react';
import { fetchMeasure } from '../lib/api';
import type { MeasureResult } from '../types';

interface Props {
  isOpen: boolean;
  onClose: () => void;
  modelId: string | null;
}

function ModelMeasurements({ modelId }: { modelId: string }) {
  const [reading, setReading] = useState<MeasureResult | { error: string } | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    fetchMeasure(modelId, controller.signal)
      .then((data) => {
        if (controller.signal.aborted) return;
        const dimensions = data?.dimensions;
        const measurements = [dimensions?.width, dimensions?.depth, dimensions?.height, data?.volume_mm3, data?.surface_area_mm2, data?.face_count];
        if (data?.model_id !== modelId || data.units !== 'mm' || typeof data.valid_brep !== 'boolean'
          || !measurements.every((value) => typeof value === 'number' && Number.isFinite(value) && value > 0)) {
          throw new Error('量测响应缺少当前版本的几何数据。');
        }
        setReading(data);
      })
      .catch((error) => {
        if (!controller.signal.aborted) setReading({ error: error instanceof Error ? error.message : '无法读取当前版本的量测结果。' });
      });
    return () => controller.abort();
  }, [modelId]);

  if (!reading) return <p role="status" className="py-4 text-center text-xs text-slate-400">正在读取 B-Rep 量测…</p>;
  if ('error' in reading) return <p role="alert" className="py-2 text-xs text-rose-300">量测失败。{reading.error}</p>;
  const { width, depth, height } = reading.dimensions;

  const TopologyIcon = reading.valid_brep ? ShieldCheck : ShieldAlert;
  return (
    <div className="space-y-2">
      <div className="p-2 rounded-lg bg-slate-800/50 border border-slate-700/40">
        <span className="text-[10px] text-slate-400 font-medium tracking-wide block mb-0.5">包络尺寸 (W × D × H)</span>
        <span className="font-mono text-xs font-bold text-white">
          {width.toFixed(1)} × {depth.toFixed(1)} × {height.toFixed(1)} mm
        </span>
      </div>
      <div className="grid grid-cols-2 gap-2">
        <div className="p-2 rounded-lg bg-slate-800/50 border border-slate-700/40">
          <span className="text-[10px] text-slate-400 font-medium tracking-wide block mb-0.5">零件体积</span>
          <span className="font-mono text-xs font-semibold text-lime-300">
            {Math.round(reading.volume_mm3).toLocaleString()} mm³
          </span>
        </div>
        <div className="p-2 rounded-lg bg-slate-800/50 border border-slate-700/40">
          <span className="text-[10px] text-slate-400 font-medium tracking-wide block mb-0.5">总表面积</span>
          <span className="font-mono text-xs font-semibold text-sky-300">
            {Math.round(reading.surface_area_mm2).toLocaleString()} mm²
          </span>
        </div>
      </div>
      <div className="flex items-center justify-between p-2 rounded-lg bg-slate-800/50 border border-slate-700/40 text-xs">
        <div className="flex items-center gap-1.5 text-slate-300">
          <TopologyIcon className={`w-3.5 h-3.5 shrink-0 ${reading.valid_brep ? 'text-lime-400' : 'text-rose-300'}`} />
          <span className="text-[11px]">{reading.valid_brep ? 'B-Rep 有效' : 'B-Rep 无效'}</span>
        </div>
        <span className="font-mono text-[11px] text-slate-400">{reading.face_count} 个面</span>
      </div>
    </div>
  );
}

export default function MeasureHud({ isOpen, onClose, modelId }: Props) {
  if (!isOpen) return null;

  return (
    <aside aria-label="CAD Metrology and Metrics" className="absolute top-14 right-4 z-20 w-72 rounded-xl bg-slate-900/90 backdrop-blur-md border border-lime-400/30 p-3.5 shadow-2xl text-slate-200 animate-in fade-in slide-in-from-top-2 duration-200">
      <div className="flex items-center justify-between border-b border-slate-700/60 pb-2 mb-2.5">
        <div className="flex items-center gap-1.5 text-lime-400 font-mono text-xs font-bold tracking-wider">
          <Ruler className="w-3.5 h-3.5" />
          <span>CAD METROLOGY</span>
        </div>
        <button
          type="button"
          onClick={onClose}
          className="w-5 h-5 rounded-full grid place-items-center bg-slate-800 hover:bg-rose-500/20 hover:text-rose-400 text-slate-400 text-xs transition"
          title="关闭量测面板"
        >
          <X className="w-3 h-3" />
        </button>
      </div>
      {modelId ? <ModelMeasurements key={modelId} modelId={modelId} /> : <p className="py-2 text-xs text-slate-400">生成模型后可读取内核量测。</p>}
    </aside>
  );
}
