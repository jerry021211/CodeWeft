import type { TokenUsage } from "@/types/api";
import type { RunViewState } from "@/store/runStore";
import { formatNumber, tokenTotal } from "@/lib/utils";

export function TokenUsagePanel({ run, model }: { run?: RunViewState; model?: string | null }) {
  const usage = run?.usage ?? {};
  const modelLabel = usage.model || model || "—";
  const calls = run?.usageByCall.length || usage.model_calls || 0;
  return <div className="overflow-hidden rounded-2xl border border-line">
    <div className="bg-surface-muted px-3.5 py-3">
      <div className="text-[9px] uppercase tracking-wider text-ink-faint">本轮累计 · Run total</div>
      <div className="mt-1 flex items-end justify-between gap-2">
        <div className="text-xl font-semibold tracking-tight text-ink">{formatNumber(tokenTotal(usage))}</div>
        <span className="max-w-36 truncate font-mono text-[9px] text-ink-muted" title={modelLabel}>{modelLabel}</span>
      </div>
    </div>
    <UsageMetrics usage={usage} />
    <div className="border-t border-line px-3 py-2 text-[9px] text-ink-muted">
      已记录 {calls} 次模型调用{usage.estimated ? " · 含估算值" : ""}
      {!!usage.unavailable_calls && <div className="mt-1 text-warning">{usage.unavailable_calls} 次调用尚无 usage，总量暂不完整。</div>}
    </div>
  </div>;
}

function UsageMetrics({ usage }: { usage: TokenUsage }) {
  const metrics = [
    ["未缓存输入", usage.input_tokens], ["缓存读取", usage.cache_read_input_tokens],
    ["缓存命中率", usage.cache_hit_ratio == null ? null : `${(usage.cache_hit_ratio * 100).toFixed(1)}%`],
    ["输出", usage.output_tokens],
    ...(usage.cache_creation_input_tokens ? [["缓存写入", usage.cache_creation_input_tokens]] : []),
  ];
  return <div className="grid grid-cols-2 divide-x divide-y divide-line border-t border-line">
    {metrics.map(([label, value]) => <div key={label} className="px-3 py-2">
      <div className="text-[9px] text-ink-faint">{label}</div>
      <div className="mt-0.5 font-mono text-[11px] text-ink">{typeof value === "number" ? formatNumber(value) : value ?? "不可用"}</div>
    </div>)}
  </div>;
}
