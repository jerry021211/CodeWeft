import type { ApprovalMode } from "@/types/api";
import { Fragment, memo, useEffect, useMemo, useRef, useState } from "react";
import { Bot, CircleStop, Menu, Monitor, Moon, PanelRight, Plug, Sparkles, Sun, Wifi, WifiOff } from "lucide-react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import type { Approval, ApprovalDecision, Message, PlanDocument, PlanningSnapshot, RunEvent, TeamSnapshot } from "@/types/api";
import type { RunViewState } from "@/store/runStore";
import { cx, formatTime, isRunActive, statusLabel } from "@/lib/utils";
import { getRunAnswer } from "@/lib/runAnswer";
import { ThinkingProcess } from "@/components/ThinkingProcess";
import { processAnchors } from "@/lib/conversationProcess";
import { conversationPlans } from "@/lib/conversationPlans";
import { PlanMessage } from "@/components/PlanMessage";
import { TeamConversation } from "@/components/TeamConversation";
import { NativeCollaboration } from "@/features/multiagent/NativeCollaboration";
import { rootProcessRun, type CollaborationSync } from "@/features/multiagent/presentation";
import { isTeamActive, teamStatusLabel, teamExecutionState } from "@/lib/teamPresentation";
import { ApprovalTimeline } from "@/components/ApprovalBanner";
import { EmptyPanel, IconButton, Spinner, StatusDot } from "@/components/ui";
import { UserQuestions } from "@/components/UserQuestions";
import { ComposerToolbar } from "@/components/ComposerToolbar";
import { ComposerTeamStatus } from "@/components/ComposerTeamStatus";
import { AttachmentPicker, type AttachmentPickerHandle } from "@/components/AttachmentPicker";
import type { Attachment } from "@/types/api";
import { MessageActions } from "@/components/MessageActions";
import { quoteMessage } from "@/lib/messageActions";

type Props = {
  approvalMode?: ApprovalMode; approvalSaving?: boolean; onApprovalModeChange?: (mode: ApprovalMode) => void;
  messageActionBusy?: boolean;
  onForkMessage?: (message: Message, regenerate: boolean) => void;
  collaborationSync?: CollaborationSync;
  teams?: TeamSnapshot[];
  team?: TeamSnapshot;
  teamBusy?: boolean;
  teamError?: string;
  onTeamPlanDecision?: (revision: number, decision: "approve" | "reject", reason: string) => void;
  onPauseTeam?: () => void;
  onResumeTeam?: () => void;
  onResumeAttempt?: (id: string, reason: string, acknowledge: boolean) => void;
  onResolveIntegration?: import("@/components/TeamDeliveryProgress").ResolveIntegration;
  planningSnapshot?: PlanningSnapshot;
  planBusy?: boolean;
  planError?: string;
  onPlanDecision?: (plan: PlanDocument, decision: "approve" | "reject" | "restore") => void;
  planPanel?: import("react").ReactNode;
  todoPanel?: import("react").ReactNode;
  planMode?: boolean;
  planLocked?: boolean;
  onPlanModeChange?: (enabled: boolean) => void;
  attachments?: Attachment[];
  onAttachments?: (value: Attachment[]) => void;
  title?: string;
  messages: Message[];
  loading?: boolean;
  run?: RunViewState;
  historyRuns?: Record<string, RunViewState>;
  historyLoading?: boolean;
  historyError?: boolean;
  draft: string;
  sending?: boolean;
  cancelling?: boolean;
  approvals?: Approval[];
  approvalBusyIds?: string[];
  approvalErrors?: Record<string, string>;
  runtimeModel?: string | null;
  teamLeadActive?: boolean;
  teamEnabled?: boolean;
  useTeam?: boolean;
  onTeamChange?: (enabled: boolean) => void;
  readOnly?: boolean;
  webSearch?: boolean;
  webSearchAvailable?: boolean;
  reasoningEffort?: string;
  reasoningOptions?: string[];
  reasoningDefault?: string | null;
  onReasoningChange?: (effort: string) => void;
  onWebSearchChange?: (enabled: boolean) => void;
  onReadOnlyChange: (enabled: boolean) => void;
  workspace?: string;
  theme: "system" | "light" | "dark";
  onDraft: (value: string) => void;
  onSend: () => void;
  onCancel: () => void;
  onApprovalDecision: (approval: Approval, decision: ApprovalDecision) => void;
  onOpenLeft: () => void;
  onOpenRight: () => void;
  onOpenMcp: () => void;
  onOpenSettings?: () => void;
  onToggleTheme: () => void;
};

const compactionReasons: Record<string, string> = {
  auto_compact: "达到压缩阈值",
  hard_limit: "请求超出窗口预算",
  reactive_compact: "模型上下文超限",
  manual_compact: "Agent 请求压缩",
};

function CompactionNotice({ event }: { event: RunEvent }) {
  const reason = event.payload.reason ?? event.payload.generation_reason;
  const label = typeof reason === "string" ? compactionReasons[reason] : undefined;
  const folded = event.payload.folded_messages;
  return <p className="flex flex-wrap items-baseline justify-center gap-x-2 text-xs text-ink-muted">
    <time dateTime={event.occurred_at}>{formatTime(event.occurred_at)}</time>
    <span className="font-medium">上下文已压缩</span>
    {label && <span>· {label}</span>}
    {typeof folded === "number" && <span>· 折叠 {folded} 条消息</span>}
  </p>;
}

export function ChatWorkspace(props: Props) {
  const attachmentRef = useRef<AttachmentPickerHandle>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const [following, setFollowing] = useState(true);
  const [attachmentsReading, setAttachmentsReading] = useState(false);
  const active = isRunActive(props.run?.status);
  const busy = Boolean(active || props.sending || props.loading || props.approvalSaving);
  const attachmentDisabled = Boolean(busy || props.useTeam || props.teamLeadActive);
  const historyOnly = (props.team?.history_only && props.teamLeadActive) ||
    (props.teamEnabled === false && props.planningSnapshot?.state.mode === "planning" && props.planningSnapshot.state.target === "team");
  const teamPaused = ["pausing", "paused"].includes(props.team?.team.state ?? "");
  const teamProgress = teamExecutionState(props.team);
  const canSend = Boolean(!historyOnly && !busy && !teamPaused && !props.teamBusy && !attachmentsReading && (props.draft.trim() || props.attachments?.length));
  const runs = useMemo(() => ({ ...props.historyRuns, ...(props.run ? { [props.run.runId]: props.run } : {}) }), [props.historyRuns, props.run]);
  const compactionCount = Object.values(runs).reduce((count, run) => count + run.compactions.length, 0);
  const rootRuns = useMemo(() => Object.fromEntries(Object.entries(runs).map(([id, run]) => [id, rootProcessRun(run)])), [runs]);
  const plansByRun = useMemo(() => conversationPlans(props.planningSnapshot?.plans), [props.planningSnapshot?.plans]);
  const teamsByRun = useMemo(() => {
    const result: Record<string, TeamSnapshot[]> = {};
    for (const team of props.teams ?? []) (result[team.team.root_run_id] ??= []).push(team);
    return result;
  }, [props.teams]);
  const anchors = useMemo(() => processAnchors(props.messages, [...new Set([...Object.keys(runs), ...Object.keys(plansByRun), ...Object.keys(teamsByRun)])]), [props.messages, runs, plansByRun, teamsByRun]);
  const process = (id: string) => <Fragment key={id}>
    {rootRuns[id] && <ThinkingProcess run={rootRuns[id]} />}
    {runs[id]?.compactions.map(event => <CompactionNotice key={event.seq} event={event} />)}
    {runs[id] && <NativeCollaboration run={runs[id]} relatedRuns={runs} sync={props.collaborationSync} onContinue={text => { props.onDraft(text); inputRef.current?.focus(); }} />}
    {plansByRun[id]?.map(plan => <PlanMessage key={plan.id} plan={plan}
      current={plan.id === props.planningSnapshot?.state.active_plan_id} busy={busy || props.planBusy}
      error={props.planError} onDecision={historyOnly ? undefined : props.onPlanDecision} />)}
    {teamsByRun[id]?.map(team => <TeamConversation key={team.team.id} team={team} busy={props.teamBusy}
      error={team.team.id === props.team?.team.id ? props.teamError : undefined}
      onPlanDecision={team.team.id === props.team?.team.id ? props.onTeamPlanDecision : undefined}
      onPause={team.team.id === props.team?.team.id ? props.onPauseTeam : undefined}
      onResume={team.team.id === props.team?.team.id ? props.onResumeTeam : undefined}
      onResolveIntegration={team.team.id === props.team?.team.id ? props.onResolveIntegration : undefined}
      onResumeAttempt={team.team.id === props.team?.team.id ? props.onResumeAttempt : undefined} />)}
  </Fragment>;
  const hasPlans = Object.keys(plansByRun).length > 0 || Object.keys(teamsByRun).length > 0 || Boolean(props.approvals?.length);
  const pendingApprovals = props.approvals?.filter(a => a.status === "pending") ?? [];
  const approvalKey = props.approvals?.map(a => `${a.id}:${a.status}`).join("|");
  const displayedTeam = props.team && (isTeamActive(props.team) || props.team.team.root_run_id === props.run?.runId) ? props.team : undefined;
  const teamPresentationKey = props.teams?.map(team => `${team.team.id}:${team.team.state}:${team.sessions.length}`).join("|");
  const awaitingPlan = props.planningSnapshot?.plans.some(plan => plan.id === props.planningSnapshot?.state.active_plan_id
    && plan.run_id === props.run?.runId && plan.status === "submitted");
  const planPresentationKey = props.planningSnapshot?.plans.map(plan => `${plan.id}:${plan.status}`).join("|");
  const answer = useMemo(() => props.run ? getRunAnswer(props.run, props.messages) : undefined, [props.run?.runId, props.run?.events, props.run?.status, props.messages]);

  useEffect(() => {
    if (!following) return;
    scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight, behavior: "smooth" });
  }, [props.messages, answer?.text, props.run?.actionOrder.length, compactionCount, following, planPresentationKey, teamPresentationKey, approvalKey]);

  useEffect(() => {
    const input = inputRef.current;
    if (!input) return;
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, 160)}px`;
  }, [props.draft]);

  const onKeyDown = (event: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing && !window.matchMedia("(pointer: coarse)").matches) {
      event.preventDefault();
      if (canSend) props.onSend();
    }
  };

  return (
    <main className="flex min-h-0 min-w-0 flex-1 flex-col bg-canvas">
      <header className="flex h-16 shrink-0 items-center gap-3 border-b border-line bg-surface/85 px-3 backdrop-blur-xl sm:px-5">
        <IconButton label="打开会话列表" onClick={props.onOpenLeft} className="lg:hidden"><Menu className="size-4" /></IconButton>
        <div className="min-w-0 flex-1">
          <h1 className="truncate text-sm font-semibold text-ink">{props.title || "CodeWeft"}</h1>
          <div className="mt-0.5 flex min-w-0 items-center gap-2 text-[10px] text-ink-muted">
            {displayedTeam?.history_only ? <span>旧版团队记录 · 只读</span> : displayedTeam ? <>
              <StatusDot status={displayedTeam.team.state === "failed" ? "error" : displayedTeam.team.state === "completed" ? "success" : displayedTeam.team.state === "running" && !teamProgress.waitingRecovery ? "running" : "warning"}
                pulse={displayedTeam.team.state === "running" && !teamProgress.waitingRecovery} />
              <span>{teamStatusLabel(displayedTeam)}</span>
            </> : props.run ? (
              <>
                <StatusDot status={active ? props.run.status === "waiting_approval" ? "warning" : "running" : props.run.status === "failed" || props.run.status === "interrupted" ? "error" : props.run.status === "completed" ? "success" : "idle"} pulse={active} />
                <span>{awaitingPlan && !active ? "方案已完成，等待确认" : statusLabel[props.run.status]}</span>
                {active && <><span aria-hidden>·</span>{props.run.connection === "live" ? <Wifi className="size-3 text-success" /> : props.run.connection === "reconnecting" ? <><Spinner className="size-3" /><span>重连中</span></> : <WifiOff className="size-3" />}</>}
              </>
            ) : (
              <><span className="size-1.5 rounded-full bg-success" /><span className="truncate">{props.runtimeModel || "本地 Agent"}</span></>
            )}
            {compactionCount > 0 && <span>· 已记录 {compactionCount} 次上下文压缩</span>}
          </div>
        </div>
        {props.workspace && <div className="hidden max-w-52 truncate rounded-lg border border-line bg-surface-muted px-2.5 py-1 font-mono text-[9px] text-ink-muted md:block" title={props.workspace}>{props.workspace}</div>}
        <IconButton label="配置 MCP 插件" onClick={props.onOpenMcp}><Plug className="size-4" /></IconButton>
        <IconButton label={`当前主题：${props.theme === "system" ? "跟随系统" : props.theme === "light" ? "浅色" : "深色"}，点击切换`} onClick={props.onToggleTheme}>
          {props.theme === "system" ? <Monitor className="size-4" /> : props.theme === "light" ? <Sun className="size-4" /> : <Moon className="size-4" />}
        </IconButton>
        <IconButton label="打开运行面板" onClick={props.onOpenRight} className="xl:hidden"><PanelRight className="size-4" /></IconButton>
      </header>

      <div
        ref={scrollRef}
        onScroll={(event) => {
          const target = event.currentTarget;
          setFollowing(target.scrollHeight - target.scrollTop - target.clientHeight < 120);
        }}
        className="scrollbar-thin min-h-0 flex-1 overflow-y-auto"
      >
        {!props.loading && props.messages.length === 0 && !props.run && !hasPlans && (
          <div className="grid min-h-full place-items-center">
            <EmptyPanel icon={<Sparkles className="size-5" />} title="有什么可以帮你？" body="提问、讨论、创作或描述你希望完成的工作。" />
          </div>
        )}
        {props.loading && <div className="flex min-h-full items-center justify-center gap-2 text-xs text-ink-muted"><Spinner /> 加载会话…</div>}
        {!props.loading && (props.messages.length > 0 || props.run || hasPlans) && (
          <div className="mx-auto w-full max-w-4xl px-4 py-6 sm:px-7 sm:py-8">
            <div className="space-y-6">
              {props.messages.map((message) => (
                <Fragment key={message.id}>
                  {anchors.before[message.id]?.map(process)}
                  <ChatMessage message={message} actionBusy={busy || props.messageActionBusy}
                    onQuote={() => { props.onDraft(quoteMessage(props.draft, message.content)); inputRef.current?.focus(); }}
                    onFork={props.onForkMessage && message.run_id ? regenerate => props.onForkMessage?.(message, regenerate) : undefined} />
                  {anchors.after[message.id]?.map(process)}
                </Fragment>
              ))}
              {anchors.trailing.map(process)}
              {props.historyLoading && <div className="text-xs text-ink-muted">加载历史执行记录…</div>}
              {props.historyError && <div className="text-xs text-danger">历史执行记录加载失败，请刷新重试。</div>}
              {answer && (
                <ChatMessage
                  message={{ id: `${props.run?.runId}:stream`, conversation_id: "", role: "assistant", content: answer.text, created_at: props.run?.events.at(-1)?.occurred_at ?? "", status: answer.streaming ? "streaming" : "complete" }}
                />
              )}
              <ApprovalTimeline approvals={props.approvals ?? []} teams={props.teams} busyIds={props.approvalBusyIds} errors={props.approvalErrors} onDecision={props.onApprovalDecision} />
              {props.run?.error && <div className="rounded-xl border border-danger/25 bg-danger/5 px-4 py-3 text-xs text-danger">{props.run.error}</div>}
              {props.teamError && <div role="alert" className="rounded-xl border border-warning/25 bg-warning/5 px-4 py-3 text-xs text-warning">团队状态暂时无法更新：{props.teamError}</div>}
            </div>
          </div>
        )}
      </div>

      <div className="shrink-0 bg-gradient-to-t from-canvas via-canvas to-transparent px-3 pb-3 pt-2 sm:px-5 sm:pb-5">
        {!following && (
          <button type="button" onClick={() => scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight, behavior: "smooth" })} className="mx-auto mb-2 block rounded-full border border-line bg-surface px-3 py-1 text-[10px] text-ink-muted shadow-sm hover:text-ink">回到最新消息</button>
        )}
        {historyOnly && <p role="status" className="mx-auto max-w-4xl rounded-xl border border-line bg-surface p-4 text-center text-sm text-ink-muted">
          旧版 Team 已停止执行，历史记录仅供查看。请新建普通会话使用原生协作。
        </p>}
        <div className="mx-auto max-w-4xl space-y-2">
          {props.planPanel}
          {props.todoPanel}
          {props.run && <UserQuestions key={props.run.runId} runId={props.run.runId} active={active && props.run.status !== "cancelling"} />}
          {pendingApprovals.length > 0 && <button type="button" onClick={() => document.getElementById(`approval-${pendingApprovals[0]?.id}`)?.scrollIntoView({ behavior: "smooth", block: "center" })} className="flex w-full items-center justify-between rounded-xl border border-warning/25 bg-surface px-4 py-2.5 text-xs text-ink-muted"><span role="status" aria-live="polite">有 {pendingApprovals.length} 项操作等待你的确认</span><span className="text-accent">查看授权请求 ↑</span></button>}
          {!historyOnly && <div className="rounded-[22px] border border-line-strong/70 bg-surface shadow-[0_2px_12px_rgb(0_0_0/0.025)] transition-colors focus-within:border-ink-faint/50">
          <ComposerTeamStatus team={props.team} busy={props.teamBusy} error={props.teamError} onPause={props.onPauseTeam} onResume={props.onResumeTeam} />
          {props.onAttachments && <AttachmentPicker ref={attachmentRef} hideTrigger value={props.attachments ?? []} onChange={props.onAttachments} onBusyChange={setAttachmentsReading} disabled={attachmentDisabled} />}
          <textarea
            ref={inputRef}
            value={props.draft}
            onChange={(event) => props.onDraft(event.target.value)}
            onKeyDown={onKeyDown}
            rows={1}
            disabled={busy}
            placeholder={props.team?.team.state === "pausing" ? "团队正在暂停，等待当前操作退出…" : teamPaused ? "团队已暂停，点击“继续执行”后可发送指令…" : props.cancelling || props.run?.status === "cancelling" ? "正在停止当前运行…" : active ? "Agent 正在工作…" : teamProgress.waitingRecovery ? "团队等待恢复，请先查看恢复事项；也可向 Lead 补充说明…" : props.team?.team.state === "running" ? "团队正在执行，可向 Lead 补充指令…" : props.teamLeadActive ? "向 Root / Lead 发送团队指令…" : props.useTeam ? "描述团队任务，Lead 将拆分任务并提交方案…" : "告诉 CodeWeft 你想做什么…"}
            aria-label="发送消息"
            className="scrollbar-thin min-h-[52px] w-full resize-none bg-transparent px-4 pb-2 pt-4 text-base leading-6 text-ink outline-none placeholder:text-ink-faint disabled:cursor-not-allowed disabled:opacity-60 sm:min-h-[76px] sm:text-sm"
          />
          <ComposerToolbar approvalMode={props.approvalMode} approvalSaving={props.approvalSaving} onApprovalModeChange={props.onApprovalModeChange} planMode={props.planMode} planLocked={props.planLocked} onPlanModeChange={props.onPlanModeChange} busy={busy} active={active} cancelling={Boolean(props.cancelling || props.run?.status === "cancelling")}
            sending={props.sending} canSend={canSend} readOnly={props.readOnly} useTeam={props.useTeam} teamEnabled={props.teamEnabled} teamLeadActive={props.teamLeadActive} teamState={teamProgress.waitingRecovery ? "recovery_waiting" : props.team?.team.state}
            runtimeModel={props.runtimeModel} reasoningEffort={props.reasoningEffort} reasoningOptions={props.reasoningOptions} reasoningDefault={props.reasoningDefault}
            webSearch={props.webSearch} webSearchAvailable={props.webSearchAvailable} attachmentDisabled={attachmentDisabled} attachmentsReading={attachmentsReading}
            onReadOnlyChange={props.onReadOnlyChange} onTeamChange={props.onTeamChange} onReasoningChange={props.onReasoningChange} onWebSearchChange={props.onWebSearchChange}
            onOpenSettings={props.onOpenSettings} onAttach={props.onAttachments ? () => attachmentRef.current?.open() : undefined} onSend={props.onSend} onCancel={props.onCancel} />
          </div>}
        </div>
        {!historyOnly && <p className="mx-auto mt-2 hidden max-w-4xl px-1 text-right text-[10px] text-ink-faint sm:block">Enter 发送 · Shift + Enter 换行</p>}
        {props.run?.status === "cancelling" && <div className="mt-2 flex items-center justify-center gap-1.5 text-[10px] text-ink-muted"><CircleStop className="size-3" /> 已请求停止，正在等待当前操作退出</div>}
      </div>
    </main>
  );
}

export const ChatMessage = memo(function ChatMessage({ message, onQuote, onFork, actionBusy }: {
  message: Message; onQuote?: () => void; onFork?: (regenerate: boolean) => void; actionBusy?: boolean;
}) {
  const user = message.role === "user";
  const attachments = Array.isArray(message.metadata?.attachments) ? message.metadata.attachments as { name: string }[] : [];
  // Action callbacks change with the draft; do not reparse long replies on each keystroke.
  const answer = useMemo(() => message.role === "assistant" ? (
    <div className="markdown answer-markdown text-ink"><ReactMarkdown remarkPlugins={[remarkGfm]}>{message.content}</ReactMarkdown>{message.status === "streaming" && <span className="ml-1 inline-block h-4 w-0.5 animate-pulse bg-accent align-middle motion-reduce:animate-none" />}</div>
  ) : null, [message.role, message.content, message.status]);
  if (message.role === "system") return <div className="mx-auto max-w-lg rounded-full border border-line bg-surface-muted px-3 py-1 text-center text-[10px] text-ink-muted">{message.content}</div>;
  return (
    <article className={cx("flex gap-3", user && "justify-end")}>
      {!user && <div className="mt-0.5 grid size-8 shrink-0 place-items-center rounded-xl border border-accent/20 bg-accent/10 text-accent"><Bot className="size-4" /></div>}
      <div className={cx("min-w-0", user ? "max-w-[88%] rounded-2xl rounded-br-md bg-user-bubble px-4 py-2.5 text-user-bubble-ink shadow-sm sm:max-w-[82%]" : "flex-1")}>
        {user ? (
          <><p className="whitespace-pre-wrap break-words text-sm leading-6">{message.content}</p>
            {attachments.length > 0 && <p className="mt-1 text-xs opacity-70">附件：{attachments.map(item => item.name).join("、")}</p>}</>
        ) : answer}
        <div className={cx("mt-1 text-[9px]", user ? "text-user-bubble-ink/55" : "text-ink-faint")}>{formatTime(message.created_at)}</div>
        {!user && message.content.trim() && message.status !== "streaming" && <MessageActions content={message.content} onQuote={onQuote} onFork={onFork} busy={actionBusy} />}
      </div>
    </article>
  );
});
