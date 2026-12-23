import { memo, useState } from 'react';
import { ChevronDown, ChevronRight, Terminal } from 'lucide-react';
import { looksLikeUnifiedDiff, parseDiffLines } from '../lib/markdown';

export interface TimelineStep {
  id: string;
  name: string;
  summary: string;
  body: string;
  isError?: boolean;
}

interface ExecutionTimelineProps {
  steps: TimelineStep[];
  defaultOpen?: boolean;
}

export const ExecutionTimeline = memo(function ExecutionTimeline({ steps, defaultOpen = false }: ExecutionTimelineProps) {
  const [groupOpen, setGroupOpen] = useState(defaultOpen);
  const [openSteps, setOpenSteps] = useState<Record<string, boolean>>({});

  if (steps.length === 0) return null;

  const lastStep = steps[steps.length - 1];
  const toggleStep = (id: string) => {
    setOpenSteps((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  return (
    <div className="timeline-box">
      <button
        type="button"
        className="timeline-summary-btn"
        aria-expanded={groupOpen}
        onClick={() => setGroupOpen((v) => !v)}
      >
        {groupOpen ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
        <Terminal size={14} />
        <span className="tabular">
          执行 {steps.length} 步 · {lastStep.name}
        </span>
      </button>

      {groupOpen ? (
        <div className="timeline-list">
          {steps.map((st) => {
            const expanded = Boolean(openSteps[st.id]);
            const isDiff = looksLikeUnifiedDiff(st.body);
            return (
              <div key={st.id} className="timeline-step">
                <button
                  type="button"
                  className="timeline-step-head"
                  aria-expanded={expanded}
                  onClick={() => toggleStep(st.id)}
                >
                  {expanded ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                  <span
                    className="timeline-step-name"
                    style={st.isError ? { color: 'var(--danger)' } : undefined}
                  >
                    {st.name}
                  </span>
                  <span className="timeline-step-preview">{st.summary}</span>
                </button>

                {expanded && st.body ? (
                  isDiff ? (
                    <div className="diff-code" style={{ marginTop: 6, borderRadius: 7 }}>
                      {parseDiffLines(st.body).map((dl, i) => (
                        <div key={i} className={`diff-line ${dl.kind}`}>
                          {dl.text || ' '}
                        </div>
                      ))}
                    </div>
                  ) : (
                    <pre className="timeline-step-body">{st.body}</pre>
                  )
                ) : null}
              </div>
            );
          })}
        </div>
      ) : null}
    </div>
  );
});
