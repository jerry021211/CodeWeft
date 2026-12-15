import { RecoveryCard } from "@/components/TeamRecoveryCard";
import { TeamDeliveryProgress, type ResolveIntegration } from "@/components/TeamDeliveryProgress";
import { useMemo, useState } from "react";
import { Bot, ChevronDown, CircleAlert, Users } from "lucide-react";
import type { TeamSnapshot } from "@/types/api";
import { useTeamActivity } from "@/hooks/useTeamActivity";
import { isTeamActive, teamMembers, teamStatusLabel, waitingReasonLabel } from "@/lib/teamPresentation";
import { cx } from "@/lib/utils";
import { Spinner, StatusDot } from "@/components/ui";
import { ProcessStep } from "@/components/ThinkingProcess";

export function TeamConversation({ team, busy, error, onPause, onResume, onResolveIntegration, onResumeAttempt, onPlanDecision }: { team: TeamSnapshot; busy?: boolean; error?: string; onPause?: () => void; onResume?: () => void; onResolveIntegration?: ResolveIntegration; onResumeAttempt?: (id: string, reason: string, acknowledge: boolean) => void; onPlanDecision?: (revision: number, decision: "approve" | "reject", reason: string) => void }) {
  const active = !team.history_only && isTeamActive(team);
  const activity = useTeamActivity(team.team.id, team.team.root_run_id, active);
  const members = useMemo(() => teamMembers(team, activity.events), [team, activity.events]);
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [earlier, setEarlier] = useState<Record<string, boolean>>({});
  const working = members.filter(member => member.working).length;
  const delivered = team.tasks.filter(({ task }) => task.status === "completed").length;
  const integrated = new Set(team.candidates.filter(candidate => candidate.integrated_at || candidate.team_integrated_revision != null).map(candidate => candidate.task_id)).size;
  const pending = team.tasks.filter(({ task }) => task.status === "pending");
  const attention = team.recoveries.length > 0 || team.candidates.some(candidate => candidate.user_approval_required && candidate.status === "accepted" && !candidate.user_decision);
  return <section aria-label="团队执行进度" className="min-w-0 rounded-2xl border border-line bg-surface">
    <header className="flex flex-wrap items-center gap-3 border-b border-line px-4 py-4 sm:px-5">
      <Users className="size-4 text-accent" aria-hidden="true" />
      <div className="min-w-0 flex-1">
        <h2 className="text-sm font-semibold text-ink">{team.history_only ? "旧版团队记录 · 只读" : teamStatusLabel(team)}</h2>
        <p className="mt-1 text-xs text-ink-muted">{active ? `${working} 位成员工作中 · ` : ""}已交付 {delivered}/{team.tasks.length} 项任务{team.team.integration_mode === "managed" ? ` · ${integrated} 项代码成果已集成` : ""}</p>
      </div>
      {!team.history_only && team.team.state === "running" && onPause && <button type="button" disabled={busy} onClick={onPause}
        className="rounded-lg px-2.5 py-1.5 text-xs text-ink-muted hover:bg-surface-strong focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40 disabled:opacity-50">{busy ? "正在请求暂停…" : "暂停团队"}</button>}
      {!team.history_only && ["paused", "cancelled"].includes(team.team.state) && onResume && <button type="button" disabled={busy} onClick={onResume}
        className="rounded-lg bg-ink px-3 py-2 text-xs text-surface focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40 disabled:opacity-50">{busy ? "正在检查工作现场…" : team.team.state === "paused" ? "继续执行" : "检查并恢复"}</button>}
    </header>
    <div className="space-y-2 p-3 sm:p-4">
      {error && <p role="alert" className="rounded-lg bg-danger/10 px-3 py-2 text-xs text-danger">操作未完成：{error}</p>}
      {!team.history_only && team.team.state === "pausing" && <p role="status" className="px-2 text-xs text-warning">已停止分配新任务，正在等待模型、工具和验证退出。完成后可继续执行。</p>}
      {!team.history_only && team.team.state === "paused" && <p role="status" className="px-2 text-xs text-ink-muted">工作目录和任务进度已保留。继续执行前会检查现场，已完成任务不会重新分配。</p>}
      {activity.error && <p role="alert" className="rounded-lg bg-warning/10 px-3 py-2 text-xs text-warning">工作记录暂时无法更新，正在重连：{activity.error}</p>}
      {activity.loading && <p className="px-2 text-xs text-ink-muted">正在读取成员工作记录…</p>}
      {!members.length && <p className="px-2 py-3 text-xs text-ink-muted">{active ? "团队已启动，等待成员领取任务。" : "没有成员执行记录。"}</p>}
      {members.map(member => {
        const open = Boolean(expanded[member.agent.id]);
        const entries = member.presentation.entries;
        const visible = earlier[member.agent.id] ? entries : entries.slice(-8);
        const waiting = member.progress.reason;
        return <div key={member.agent.id} className="rounded-xl border border-line/70">
          <button type="button" aria-expanded={open} onClick={() => setExpanded(value => ({ ...value, [member.agent.id]: !open }))}
            className="flex w-full items-start gap-3 rounded-xl p-3 text-left hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40">
            <div className="mt-0.5">{member.working ? <Spinner className="size-4 text-accent" /> : member.failed ? <CircleAlert className="size-4 text-danger" /> : <Bot className="size-4 text-ink-muted" />}</div>
            <div className="min-w-0 flex-1">
              <div className="flex flex-wrap items-center gap-x-2 gap-y-1"><span className="text-xs font-semibold text-ink">{member.agent.name}</span>
                <span className={cx("text-[11px]", member.working ? "text-accent" : member.failed ? "text-danger" : member.waiting ? "text-warning" : "text-ink-muted")}>{member.label}</span></div>
              <p className="mt-1 break-words text-xs text-ink">{member.task ? `${member.task.subject} · ${member.taskStatus}` : member.agent.role === "lead" ? "任务协调与成果审查" : "等待任务分配"}</p>
              <p className="mt-1 truncate text-[11px] text-ink-muted" title={member.activity}>{member.activity}</p>
              {member.progress.phase && <p className="mt-1 text-[11px] text-ink-muted">{member.progress.phase}</p>}
              {waiting && <p className="mt-1 text-[11px] text-warning">{waiting.startsWith("waiting_for_lead_answer:") ? "等待 Lead 回答" : waiting === "team_plan_change_required" ? "等待用户决定方案调整" : "等待协调或恢复，展开查看原因"}</p>}
            </div>
            <ChevronDown className={cx("mt-1 size-3.5 shrink-0 text-ink-faint transition-transform", open && "rotate-180")} aria-hidden="true" />
          </button>
          {open && <div className="border-t border-line px-3 py-4 sm:px-5">
            {waiting && <p className="mb-3 break-words text-xs text-warning">等待原因：{waitingReasonLabel(waiting)}</p>}
            {member.summary && <p className="mb-4 whitespace-pre-wrap break-words text-xs text-ink-muted">交付说明：{member.summary}</p>}
            {entries.length > 8 && <button type="button" className="mb-3 text-xs text-accent" onClick={() => setEarlier(value => ({ ...value, [member.agent.id]: !value[member.agent.id] }))}>{earlier[member.agent.id] ? "仅显示最近活动" : `展开全部 ${entries.length} 项活动`}</button>}
            <ol className="process-trace space-y-3">{visible.map(entry => <ProcessStep key={entry.id} entry={{ ...entry, agentLabel: undefined }} active={member.working || member.waiting} />)}</ol>
            {!entries.length && <p className="text-xs text-ink-muted">{activity.loading ? "正在读取执行明细…" : "暂无工具执行记录"}</p>}
          </div>}
        </div>;
      })}
      {pending.length > 0 && <details className="px-2 py-2 text-xs text-ink-muted"><summary className="cursor-pointer">待执行任务 · {pending.length}</summary>
        <ul className="mt-2 space-y-2">{pending.map(({ task }) => {
          const scheduling = team.scheduling.find(item => item.task_id === task.id);
          const dependencies = task.blockedBy.map(id => team.tasks.find(item => item.task.id === id)?.task.subject ?? id);
          return <li key={task.id}><span className="text-ink">{task.subject}</span><p className="mt-0.5 text-[11px]">{scheduling?.schedulable ? "等待空闲成员领取" : scheduling?.reasons.length ? scheduling.reasons.join("；") : dependencies.length ? `等待依赖：${dependencies.join("、")}` : "正在核对调度条件"}</p></li>;
        })}</ul>
      </details>}
      {(team.plans ?? []).filter(plan => plan.status === "pending_user_approval" && !plan.plan.preview_plan_id).map(plan => (
        <section key={plan.revision} className="rounded-xl border border-accent/30 bg-accent/5 p-4 text-sm">
          <h3 className="font-semibold">团队方案修订 · 第 {plan.revision} 版 · 等待你确认</h3>
          <p className="mt-2 text-ink-muted">确认后采用新的任务安排。已执行的成果会保留，未受影响的成员继续原任务。</p>
          {typeof plan.plan.shared_context === "string" && <p className="mt-3 whitespace-pre-wrap">{plan.plan.shared_context}</p>}
          <ul className="mt-3 space-y-3">{(Array.isArray(plan.plan.tasks) ? plan.plan.tasks : []).map((item: Record<string, unknown>) => {
            const task = team.tasks.find(t => t.task.id === String(item.task_id))?.task;
            const paths = Array.isArray(item.write_scopes) ? item.write_scopes.map(String) : [];
            const limits = Array.isArray(item.strict_write_scopes) ? item.strict_write_scopes.map(String) : [];
            return <li key={String(item.task_id)} className="rounded-lg border border-line bg-surface p-3">
              <p className="font-medium">任务 #{String(item.task_id)} · {task?.subject ?? "任务详情待同步"}</p>
              {task && <p className="mt-1 whitespace-pre-wrap text-xs text-ink-muted">{task.description}</p>}
              <p className="mt-1 text-xs text-ink-muted">预计分工：{paths.join("、") || "只读分析"}</p>
              {limits.length > 0 && <p className="mt-1 text-xs text-warning">必须遵守的文件限制：{limits.join("、")}</p>}
            </li>;
          })}</ul>
          {Array.isArray(plan.plan.continue_attempts) && plan.plan.continue_attempts.length > 0 && <p className="mt-3 text-xs text-warning">本次还将解除以下成员的方案等待；原文件授权不扩大，继续前仍检查现场：{plan.plan.continue_attempts.map(id => {
            const attempt = team.attempts.find(a => a.id === String(id));
            return attempt ? `任务 #${attempt.task_id}` : String(id);
          }).join("、")}</p>}
          <details className="mt-3"><summary className="cursor-pointer">查看验证配置及完整记录</summary><pre className="mt-2 max-h-96 overflow-auto whitespace-pre-wrap break-words text-xs">{JSON.stringify(plan.plan, null, 2)}</pre></details>
          {!team.history_only && onPlanDecision && <div className="mt-4 flex gap-3">
            <button disabled={busy} onClick={() => onPlanDecision(plan.revision, "approve", "用户确认对话中的方案修订")} className="rounded-lg bg-accent px-3 py-2 text-white disabled:opacity-40">确认修订</button>
            <button disabled={busy} onClick={() => onPlanDecision(plan.revision, "reject", "用户保留当前方案")} className="rounded-lg border border-line px-3 py-2 disabled:opacity-40">保留当前方案</button>
          </div>}
        </section>
      ))}
      <TeamDeliveryProgress team={team} busy={busy} onResolve={team.history_only ? undefined : onResolveIntegration} />
      {(team.coordination_issues ?? []).filter(issue => issue.status === "open" && !issue.id.startsWith("integration:") && (!team.recoveries.some(r => r.attempt_id === issue.subject_id) || issue.owner !== "user")).map(issue => (
        <div key={issue.id} role="status" className="rounded-xl border border-warning/30 bg-warning/5 p-4 text-sm">
          <div className="font-semibold">任务 #{issue.evidence.task_id} · {issue.evidence.summary}</div>
          <p className="mt-2 text-ink-muted">处理人：{({ lead: "主 Agent", runtime: "系统", user: "你", external: "外部服务" } as Record<string, string>)[issue.owner] ?? issue.owner}</p>
          <p className="mt-1 text-ink-muted">下一步：{issue.evidence.next_step}</p>
          {issue.evidence.error != null && <details className="mt-2"><summary className="cursor-pointer text-xs">查看具体原因</summary><pre className="mt-2 whitespace-pre-wrap break-words text-xs">{typeof issue.evidence.error === "string" ? issue.evidence.error : JSON.stringify(issue.evidence.error, null, 2)}</pre></details>}
          {!team.history_only && issue.owner !== "user" && <p className="mt-1 text-ink-faint">当前不需要你审批，可在下方补充说明。</p>}
        </div>
      ))}
      {(team.recoveries ?? []).filter(recovery => !(team.coordination_issues ?? []).some(issue => issue.status === "open" && issue.subject_id === recovery.attempt_id && issue.owner !== "user")).map(recovery => !team.history_only && onResumeAttempt ? <RecoveryCard key={recovery.attempt_id} recovery={recovery}
        taskName={team.tasks.find(t => t.task.id === recovery.task_id)?.task.subject}
        teammateName={team.agents.find(a => a.id === recovery.agent_id)?.name} busy={busy} onResume={onResumeAttempt} />
        : <p key={recovery.attempt_id} role="status" className="rounded-lg bg-warning/10 p-3 text-xs">{recovery.summary}</p>)}
      {!team.history_only && attention && !(team.recoveries ?? []).length && <p className="text-xs text-warning">团队配置了人工成果确认，请在团队面板查看成果说明后继续。</p>}
      {team.team.integration_mode === "managed" && <p className="flex items-center gap-2 px-2 pt-1 text-[11px] text-ink-faint"><StatusDot status={team.team.state === "completed" ? "success" : "idle"} />集成版本 C{team.team.integration_revision ?? 0} · 任务交付后仍需经过审查、集成与验证</p>}
    </div>
  </section>;
}
