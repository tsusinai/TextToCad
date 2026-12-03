import { useId, useState } from 'react';
import type { FormEvent } from 'react';
import type { ThroughHole } from '../lib/throughHole';

interface Props {
  holes: ThroughHole[];
  selected: ThroughHole | null;
  reason?: string;
  selectionMessage: string;
  disabled: boolean;
  compiling: boolean;
  onSelect: (cutterId: string | null) => void;
  onApply: (hole: ThroughHole, diameter: number) => Promise<void>;
  onRestore?: () => void;
}

function DiameterForm({ hole, onApply, disabled, compiling }: {
  hole: ThroughHole;
  onApply: Props['onApply'];
  disabled: boolean;
  compiling: boolean;
}) {
  const id = useId();
  const [draft, setDraft] = useState(String(hole.diameter));
  const [error, setError] = useState('');
  const diameter = Number(draft);
  const valid = Number.isFinite(diameter) && diameter > 0;
  const changed = valid && diameter !== hole.diameter;
  const factor = hole.sizeField === 'radius' ? 2 : 1;

  const apply = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!changed || disabled) return;
    setError('');
    try {
      await onApply(hole, diameter);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : '通孔重编译失败。');
    }
  };

  return (
    <form onSubmit={apply} noValidate aria-busy={compiling}>
      <label htmlFor={`${id}-diameter`}>新直径（mm）</label>
      <input id={`${id}-diameter`} type="number" step="any" value={draft} disabled={disabled}
        aria-invalid={!valid} aria-describedby={`${id}-preview`}
        onChange={(event) => { setDraft(event.target.value); setError(''); }} />
      <div id={`${id}-preview`} className="hole-editor-preview" aria-live="polite">
        <p>版本 {hole.modelId.slice(0, 8).toUpperCase()} · {hole.cutterId}</p>
        {hole.pattern && <p>{hole.pattern.id} · 第 {hole.pattern.index + 1}/{hole.pattern.count} 孔 · 只改此孔</p>}
        {!valid && <p className="hole-editor-error">请输入大于 0 的有限数值。</p>}
        {changed && <><p>Ø{hole.diameter} mm → Ø{diameter} mm</p><code>{hole.fieldPath} · {hole.diameter / factor} → {diameter / factor}</code></>}
      </div>
      {error && <p className="hole-editor-error" role="alert">原版本仍为当前版本。{error}</p>}
      <button className="hole-editor-apply" type="submit" disabled={!changed || disabled}>
        {compiling ? '正在编译与校验…' : '编译并应用'}
      </button>
    </form>
  );
}

export default function ThroughHoleEditor({ holes, selected, reason, selectionMessage, disabled, compiling, onSelect, onApply, onRestore }: Props) {
  const id = useId();
  const summary = selected ?? (holes.length === 1 ? holes[0] : undefined);

  return (
    <section className="hole-editor" aria-labelledby={`${id}-title`}>
      <div className="hole-editor-heading">
        <h3 id={`${id}-title`}>轴向通孔</h3>
        {summary && <span>当前 Ø{summary.diameter} mm · Z 轴</span>}
      </div>
      {reason && <p className="hole-editor-preview" role="status">{reason}</p>}
      {holes.length > 0 && (
        <>
          {!selected && !selectionMessage && <p className="hole-editor-preview">点选视口孔口标记，或从列表选择。</p>}
          <label htmlFor={`${id}-node`}>切削节点</label>
          <select id={`${id}-node`} value={selected?.cutterId ?? ''} disabled={disabled}
            onChange={(event) => onSelect(event.target.value || null)}>
            <option value="">选择通孔</option>
            {holes.map((hole) => <option key={hole.cutterId} value={hole.cutterId}>{hole.cutterId} · Ø{hole.diameter} mm</option>)}
          </select>
          {selectionMessage && <p className="hole-editor-error" role="status">{selectionMessage}</p>}
        </>
      )}
      {selected && <DiameterForm key={`${selected.modelId}:${selected.cutterId}`} hole={selected}
        onApply={onApply} compiling={compiling} disabled={disabled} />}
      {(selected || onRestore) && <div className="hole-editor-footer">
        {selected && <button type="button" onClick={() => onSelect(null)} disabled={disabled}>清除选择</button>}
        {onRestore && <button type="button" onClick={onRestore}>恢复上一版</button>}
      </div>}
    </section>
  );
}
