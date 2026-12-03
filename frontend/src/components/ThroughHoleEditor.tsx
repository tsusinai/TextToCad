import { useId, useState } from 'react';
import type { FormEvent } from 'react';
import type { ThroughHole } from '../lib/throughHole';

interface Props {
  hole: ThroughHole;
  onApply: (diameter: number) => Promise<void>;
  onRestore?: () => void;
}

export default function ThroughHoleEditor({ hole, onApply, onRestore }: Props) {
  const id = useId();
  const [selected, setSelected] = useState(false);
  const [draft, setDraft] = useState(String(hole.diameter));
  const [compiling, setCompiling] = useState(false);
  const [error, setError] = useState('');
  const diameter = Number(draft);
  const valid = Number.isFinite(diameter) && diameter > 0;
  const changed = valid && diameter !== hole.diameter;
  const factor = hole.sizeField === 'radius' ? 2 : 1;

  const apply = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!selected || !changed || compiling) return;
    setCompiling(true);
    setError('');
    try {
      await onApply(diameter);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : '通孔重编译失败。');
    } finally {
      setCompiling(false);
    }
  };

  return (
    <section className="hole-editor" aria-labelledby={`${id}-title`}>
      <div className="hole-editor-heading">
        <h3 id={`${id}-title`}>轴向通孔</h3>
        <span>当前 Ø{hole.diameter} mm · Z 轴</span>
      </div>
      <label htmlFor={`${id}-node`}>切削节点</label>
      <select id={`${id}-node`} value={selected ? hole.cutterId : ''} disabled={compiling}
        onChange={(event) => {
          setSelected(Boolean(event.target.value));
          setDraft(String(hole.diameter));
          setError('');
        }}>
        <option value="">选择通孔</option>
        <option value={hole.cutterId}>{hole.cutterId} → {hole.cutId}</option>
      </select>
      {selected && (
        <form onSubmit={apply} noValidate aria-busy={compiling}>
          <label htmlFor={`${id}-diameter`}>新直径（mm）</label>
          <input id={`${id}-diameter`} type="number" step="any" value={draft} disabled={compiling}
            aria-invalid={!valid} aria-describedby={`${id}-preview`}
            onChange={(event) => { setDraft(event.target.value); setError(''); }} />
          <div id={`${id}-preview`} className="hole-editor-preview" aria-live="polite">
            {!valid && <p className="hole-editor-error">请输入大于 0 的有限数值。</p>}
            {changed && <><p>Ø{hole.diameter} mm → Ø{diameter} mm</p><code>{hole.fieldPath} · {hole.diameter / factor} → {diameter / factor}</code></>}
          </div>
          {error && <p className="hole-editor-error" role="alert">原版本仍为当前版本。{error}</p>}
          <button className="hole-editor-apply" type="submit" disabled={!changed || compiling}>
            {compiling ? '正在编译与校验…' : '编译并应用'}
          </button>
        </form>
      )}
      <div className="hole-editor-footer">
        <small>版本可在本次页面会话恢复。</small>
        {onRestore && <button type="button" onClick={onRestore}>恢复上一版</button>}
      </div>
    </section>
  );
}
