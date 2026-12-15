"""Multi-workspace FIFO run scheduler for the local web application."""

from __future__ import annotations

import logging
import hashlib
import json
import queue
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from codeagent.events import (
    EventEmitter,
    ExecutionContext,
    RecordingEventSink,
)
from codeagent.permissions import PermissionRequest, WaitingPermissionBroker
from codeagent.prompts import PromptMode
from codeagent.reasoning import environment_capabilities, validate_effort
from codeagent.runtime import CancellationToken, CancelledError
from codeagent.runtime.activity import ExecutionActivity
from codeagent.runtime.cancellation import ModelCallTimeout
from codeagent.runtime.execution import is_execution_failure
from codeagent.legacy.teams import (
    retirement,
    AgentSessionRunner,
    AgentSessionState,
    MessageBus,
    TeamAgentRole,
)
from codeagent.web.factory import serialize_runtime_state
from codeagent.worktrees.errors import WorktreeError
from codeagent.web.models import ApprovalRecord, RunRecord
from codeagent.web.storage import (
    ACTIVE_RUN_STATUSES,
    RecordNotFoundError,
    SQLiteRepository,
    StorageConflictError,
)

logger = logging.getLogger(__name__)


class AgentFactory(Protocol):
    def for_workspace(self, workspace: str) -> "AgentFactory": ...

    def create(
        self,
        *,
        event_emitter: EventEmitter,
        cancellation: CancellationToken,
        permission_broker: WaitingPermissionBroker,
        checkpoint: Any | None = None,
        root_prompt_mode: PromptMode | None = None,
        read_only: bool = False,
        plan_mode: bool = False,
        approval_mode: str | None = None,
        web_search_enabled: bool = False,
        reasoning_effort: str | None = None,
    ) -> Any: ...


@dataclass(slots=True)
class _RunJob:
    run_id: str
    conversation_id: str
    workspace: str
    prompt: str
    use_team: bool
    read_only: bool
    emitter: EventEmitter
    cancellation: CancellationToken
    broker: WaitingPermissionBroker
    web_search_enabled: bool = False
    reasoning_effort: str | None = None
    agent: Any = None
    attachments: list[dict] | None = None
    plan_mode: bool = False
    approval_mode: str | None = None


class RunScheduler:
    """Run independent conversations in a bounded pool of FIFO workers."""

    def __init__(
        self,
        repository: SQLiteRepository,
        agent_factory: AgentFactory,
        *,
        approval_timeout: float | None = 600.0,
        max_concurrent_runs: int = 4,
    ) -> None:
        if type(max_concurrent_runs) is not int or max_concurrent_runs < 1:
            raise ValueError("max_concurrent_runs must be a positive integer")
        self.repository = repository
        self.agent_factory = agent_factory
        self.approval_timeout = approval_timeout
        self.max_concurrent_runs = max_concurrent_runs
        self._jobs: queue.Queue[_RunJob | None] = queue.Queue()
        self._controls: dict[str, _RunJob] = {}
        self._team_approval_brokers: dict[str, WaitingPermissionBroker] = {}
        self._team_worktrees: Any | None = None
        self._lead_locks: dict[str, threading.Lock] = {}
        self._lead_activities: dict[str, ExecutionActivity] = {}
        self._lock = threading.RLock()
        self._threads: list[threading.Thread] = []
        self._stopping = threading.Event()
        self._stop_lock = threading.Lock()
        self._closed = False

    @contextmanager
    def model_settings_guard(self):
        """Serialize configuration changes against root admission and queued work."""
        with self._lock:
            if self._controls or self.repository.list_runs(statuses=list(ACTIVE_RUN_STATUSES), limit=1):
                raise StorageConflictError("有任务正在运行或排队，请待任务结束后再保存模型配置。")
            terminal = {"completed", "closed_with_unmerged_candidates", "failed", "cancelled"}
            if any(team.state.value not in terminal for team in self.repository.list_team_runs()):
                raise StorageConflictError("存在未结束的 Team，请结束团队任务后再保存模型配置。")
            if self._stopping.is_set():
                raise StorageConflictError("服务正在关闭，暂时无法保存配置。")
            yield

    def cancel_subagent(self, run_id: str, subagent_id: str) -> dict[str, Any]:
        record = self.repository.get_subagent_run(run_id, subagent_id)
        with self._lock:
            job = self._controls.get(run_id)
            runtime = getattr(job.agent, "_subagent_runtime", None) if job else None
        if runtime is not None:
            runtime.cancel(subagent_id)
            return self.repository.get_subagent_run(run_id, subagent_id)
        if record["status"] not in {"completed", "failed", "cancelled", "interrupted"}:
            raise StorageConflictError("Subagent worker is not available")
        return record

    def start(self) -> None:
        with self._lock:
            if self._stopping.is_set():
                raise StorageConflictError("Web runtime is shutting down")
            if self._threads:
                return
            for index in range(self.max_concurrent_runs):
                thread = threading.Thread(
                    target=self._worker,
                    name=f"codeagent-run-{index + 1}",
                    daemon=True,
                )
                self._threads.append(thread)
                thread.start()

    def stop(self, timeout: float | None = None) -> None:
        with self._stop_lock:
            if self._closed:
                return
            with self._lock:
                if not self._stopping.is_set():
                    self._stopping.set()
                    for job in self._controls.values():
                        job.cancellation.cancel("Web runtime is shutting down")
                    for _ in self._threads:
                        self._jobs.put(None)
            deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
            for thread in self._threads:
                thread.join(timeout=None if deadline is None else max(0.0, deadline - time.monotonic()))
            if any(thread.is_alive() for thread in self._threads):
                # Workers still own the factory and repository. A later stop may retry.
                raise TimeoutError("Run workers have not stopped; runtime resources remain open")
            close_factory = getattr(self.agent_factory, "close", None)
            if callable(close_factory):
                close_factory()
            self._closed = True

    def submit(
        self, conversation_id: str, content: str, *, use_team: bool = False,
        read_only: bool = False,
        web_search_enabled: bool | None = None,
        reasoning_effort: str | None = None,
        attachments: list[dict] | None = None,
        plan_mode: bool | None = None,
        approval_mode: str | None = None,
        admission_key: str | None = None,
    ) -> RunRecord:
        # Admission, queue order and shutdown share one short critical section.
        with self._lock:
            self.start()
            submission_id = self.submission_run_id(admission_key) if admission_key is not None else None
            digest = hashlib.sha256(json.dumps([
                conversation_id, str(content).strip(), use_team, read_only, web_search_enabled,
                reasoning_effort, attachments, plan_mode, approval_mode,
            ], sort_keys=True, ensure_ascii=False).encode()).hexdigest() if admission_key is not None else None
            previous = self.repository.get_run(submission_id) if submission_id else None
            if previous is not None:
                if previous.conversation_id != conversation_id or previous.metadata.get("admission_digest") != digest:
                    raise StorageConflictError("Submission key was already used for a different request")
                return previous
            return self._submit(conversation_id, content, use_team=use_team, read_only=read_only,
                                web_search_enabled=web_search_enabled, reasoning_effort=reasoning_effort, attachments=attachments,
                                plan_mode=plan_mode, approval_mode=approval_mode,
                                submission_id=submission_id, admission_digest=digest)

    @staticmethod
    def submission_run_id(key: str) -> str:
        if not isinstance(key, str) or not key or len(key) > 256:
            raise ValueError("Invalid submission key")
        return "run_external_" + hashlib.sha256(key.encode()).hexdigest()

    def _submit(
        self, conversation_id: str, content: str, *, use_team: bool,
        read_only: bool,
        web_search_enabled: bool | None = None,
        reasoning_effort: str | None = None,
        attachments: list[dict] | None = None,
        plan_mode: bool | None = None,
        approval_mode: str | None = None,
        approved_plan_id: str | None = None,
        submission_id: str | None = None,
        admission_digest: str | None = None,
    ) -> RunRecord:
        from codeagent.permissions.policy import validate_approval_mode
        validate_approval_mode(approval_mode)
        if use_team and retirement.HISTORY_ONLY:
            raise ValueError(retirement.NOTICE)
        active_team = self.repository.get_active_team_run_for_conversation(conversation_id)
        planning = self.repository.planning_state(conversation_id)
        if retirement.HISTORY_ONLY and (active_team is not None or retirement.team_planning(planning)):
            raise StorageConflictError(retirement.NOTICE)
        if approved_plan_id:
            plan_mode = False
        elif active_team is not None:
            if plan_mode:
                raise StorageConflictError('团队正在运行，请先结束执行再开启新的 Plan Mode')
            plan_mode = False
        else:
            if planning['mode'] == 'planning':
                plan_mode = True
                use_team = planning['target'] == 'team'
            plan_mode = bool(plan_mode or use_team)
            if plan_mode:
                if self.repository.list_runs(conversation_id=conversation_id, statuses=list(ACTIVE_RUN_STATUSES), limit=1):
                    raise StorageConflictError('请先停止当前执行，再进入或修改方案')
                current_plan = self.repository.get_planning_revision(planning['active_plan_id']) if planning['active_plan_id'] else None
                if current_plan and current_plan['status'] in {'approved', 'starting', 'blocked'}:
                    raise StorageConflictError('方案已批准，请重试启动或撤回后重新规划')
        env = getattr(self.agent_factory, "env", None)
        if env is not None and hasattr(env, "model_id") and not env.model_id:
            raise ValueError("请先在模型设置页面配置对话模型。")
        if attachments:
            from codeagent.multimodal import validate_attachments
            from codeagent.speech import validate_input
            attachments = validate_attachments(attachments)
            validate_input(content, attachments, env)
            if use_team or self.repository.get_active_team_run_for_conversation(conversation_id):
                raise ValueError("附件目前仅支持普通会话")
        if reasoning_effort is None:
            reasoning_effort = getattr(env, "reasoning_effort", None)
        if reasoning_effort not in {None, "default"}:
            validate_effort(reasoning_effort, environment_capabilities(env))
        search_config = getattr(getattr(self.agent_factory, "env", None), "web_search_config", None)
        if web_search_enabled is None:
            web_search_enabled = bool(search_config and search_config.enabled)
        if use_team or self.repository.get_active_team_run_for_conversation(conversation_id):
            if web_search_enabled:
                raise ValueError("联网搜索目前仅支持普通会话。")
        if read_only and (
            use_team or self.repository.get_active_team_run_for_conversation(conversation_id)
        ):
            raise ValueError("Read-only permissions cannot start or control a Team")
        prompt = str(content).strip()
        if not prompt and not attachments:
            raise ValueError("Message content cannot be empty")
        if not prompt:
            prompt = "请分析这些附件。"
        conversation = self.repository.get_conversation(conversation_id)
        if conversation is None:
            raise RecordNotFoundError(f"Conversation not found: {conversation_id}")
        if conversation.title in {"New conversation", "新会话", "新对话"}:
            self.repository.update_conversation(
                conversation_id,
                title=_conversation_title(prompt),
            )
        requested_mode = "team" if use_team else "single"
        if plan_mode:
            self.repository.set_planning_mode(conversation_id, 'planning', 'team' if use_team else 'single')
        # Persist the accepted Run and its user message together. If the process
        # stops before publishing the in-memory job, recovery marks it interrupted;
        # the admission key still prevents a second execution.
        with self.repository._transaction(immediate=True):
            run = self.repository.create_run(
                conversation_id,
                **({'run_id': submission_id} if submission_id else
                   {'run_id': 'run_' + approved_plan_id} if approved_plan_id else {}),
                metadata={
                "requested_mode": requested_mode,
                **({"admission_digest": admission_digest} if submission_id else {}),
                "approval_mode": approval_mode,
                "read_only": read_only,
                **({'plan_mode': True} if plan_mode else {}),
                **({'approved_plan_id': approved_plan_id} if approved_plan_id else {}),
                "web_search_enabled": web_search_enabled,
                "reasoning_effort": reasoning_effort or "default",
                "agent_profile": (
                    PromptMode.TEAM_PLANNER.value
                    if use_team
                    else PromptMode.NORMAL.value
                ),
                },
            )
            self.repository.create_message(
                conversation_id,
                role="user",
                content=prompt,
                run_id=run.id,
                metadata={"status": "complete", "approval_mode": approval_mode, "read_only": read_only, "web_search_enabled": web_search_enabled,
                          "reasoning_effort": reasoning_effort or "default",
                          "attachments": [{"name": item["name"], "media_type": item["media_type"]} for item in attachments or []]},
            )
        emitter = EventEmitter(
            RecordingEventSink(self.repository),
            context=ExecutionContext(
                conversation_id=conversation_id,
                run_id=run.id,
                turn_id=f"turn_{uuid4().hex}",
            ),
        )
        cancellation = CancellationToken()

        def on_permission(request: PermissionRequest) -> None:
            public_input = _public_approval_input(request.tool_name, request.tool_input)
            persisted = self.repository.create_approval(
                run.id,
                approval_id=request.id,
                tool_name=request.tool_name,
                tool_input=public_input,
                reason=request.reason,
                expires_at=_approval_expiry(request.timeout),
                tool_call_id=request.tool_use_id,
                metadata={"summary": _approval_summary(request.tool_name, public_input),
                          "agent_id": request.agent_id or emitter.context.agent_id},
            )
            approval_emitter = emitter.with_agent(agent_id=request.agent_id,
                parent_agent_id=emitter.context.agent_id if request.agent_id != emitter.context.agent_id else None) if request.agent_id else emitter
            approval_emitter.emit(
                "approval.requested",
                {
                    "approval_id": persisted.id,
                    "agent_id": request.agent_id,
                    "tool_use_id": request.tool_use_id,
                    "tool_name": persisted.tool_name,
                    "input": public_input,
                    "reason": persisted.reason,
                    "summary": _approval_summary(persisted.tool_name, persisted.tool_input),
                },
            )

        def on_permission_timeout(request: PermissionRequest, reason: str = "approval timeout") -> None:
            approval = self.repository.get_approval(request.id)
            if approval is not None and approval.status == "pending":
                self.repository.expire_pending_approvals(approval_id=request.id)
            emitter.emit(
                "approval.expired",
                {
                    "approval_id": request.id,
                    "tool_name": request.tool_name,
                    "reason": reason,
                },
            )

        broker = WaitingPermissionBroker(
            default_timeout=self.approval_timeout,
            on_request=on_permission,
            on_timeout=on_permission_timeout,
            on_abandon=lambda request: on_permission_timeout(request, "approval wait cancelled"),
        )
        job = _RunJob(
            run_id=run.id,
            conversation_id=conversation_id,
            workspace=conversation.workspace,
            prompt=prompt,
            attachments=attachments,
            plan_mode=plan_mode,
            approval_mode=approval_mode,
            use_team=bool(use_team),
            read_only=read_only,
            emitter=emitter,
            cancellation=cancellation,
            broker=broker,
            web_search_enabled=web_search_enabled,
            reasoning_effort=reasoning_effort,
        )
        with self._lock:
            try:
                emitter.emit("run.queued", {"status": "queued", "queue_position": run.queue_position})
                self._controls[run.id] = job
                self._jobs.put(job)
            except Exception:
                self._controls.pop(run.id, None)
                self.repository.update_run_status(run.id, "failed", error="Run dispatch failed")
                raise
        return self.repository.get_run(run.id) or run

    def reload_mcp(self, workspace: str) -> bool:
        reload_factory = getattr(self.agent_factory, "reload_mcp", None)
        if not callable(reload_factory):
            return False
        reload_factory(workspace)
        return True

    def mcp_states(self, workspace: str) -> dict:
        return self.agent_factory.mcp_states(workspace)

    def connect_mcp(self, workspace: str, name: str) -> None:
        self.agent_factory.connect_mcp(workspace, name)

    def browser_states(self, conversation_id: str) -> list[dict]:
        sessions = getattr(self.agent_factory, 'browser_sessions', None)
        return sessions.list(conversation_id) if sessions else []

    def browser_action(self, conversation_id: str, session_id: str, action: str) -> dict:
        sessions = getattr(self.agent_factory, 'browser_sessions', None)
        if sessions is None:
            raise ValueError('当前运行环境不支持浏览器接管。')
        return sessions.action(conversation_id, session_id, action)

    def close_browser_conversation(self, conversation_id: str) -> None:
        sessions = getattr(self.agent_factory, 'browser_sessions', None)
        if sessions:
            sessions.close_conversation(conversation_id)

    def decide_plan(self, plan_id, content_hash, decision):
        """UI-only authority; model tools cannot call this transition."""
        with self._lock:
            plan = self.repository.get_planning_revision(plan_id)
            if retirement.HISTORY_ONLY and retirement.team_plan(self.repository, plan):
                raise StorageConflictError(retirement.NOTICE)
            if decision == 'approve' and plan['status'] == 'started':
                return self.repository.decide_planning_revision(plan_id, content_hash, decision)
            if self.repository.list_runs(conversation_id=plan['conversation_id'], statuses=list(ACTIVE_RUN_STATUSES), limit=1):
                raise StorageConflictError('请等待本轮结束或先停止，再决定方案')
            plan = self.repository.decide_planning_revision(plan_id, content_hash, decision)
            if decision == 'withdraw' and plan.get('team_run_id'):
                team = self.repository.get_team_run(plan['team_run_id'])
                if team and team.state.value in {'planning', 'waiting_approval'}:
                    self.repository.cancel_team_run(team.id, cancelled_by='user',
                        reason='撤回尚未开始执行的方案', command_id='plan-withdraw:' + plan_id)
            if decision == 'approve' and plan['status'] != 'started':
                return self._launch_plan(plan)
            return plan

    def recover_plan_launches(self):
        with self._lock:
            for plan in self.repository.pending_plan_launches():
                if retirement.HISTORY_ONLY and retirement.team_plan(self.repository, plan):
                    continue
                self._launch_plan(plan)

    def exit_planning(self, conversation_id):
        with self._lock:
            if retirement.HISTORY_ONLY and retirement.team_conversation(self.repository, conversation_id):
                raise StorageConflictError(retirement.NOTICE)
            if self.repository.list_runs(conversation_id=conversation_id, statuses=list(ACTIVE_RUN_STATUSES), limit=1):
                raise StorageConflictError('请先停止当前执行')
            state = self.repository.planning_state(conversation_id)
            if state['active_plan_id']:
                plan = self.repository.get_planning_revision(state['active_plan_id'])
                if plan['status'] not in {'started', 'withdrawn', 'superseded'}:
                    self.decide_plan(plan['id'], plan['content_hash'], 'withdraw')
            return self.repository.set_planning_mode(conversation_id, 'off', state['target'])

    def _launch_plan(self, plan):
        import json
        from codeagent.plan_mode import task_snapshot, source_fingerprints
        from codeagent.legacy.teams.lead import LeadTeamPlanTool
        repo = self.repository
        repo.update_plan_execution(plan['id'], status='starting')
        try:
            payload = plan['payload']
            if payload.get('target') == 'team':
                linked_teams = [repo.get_team_run(plan['team_run_id'])] if plan.get('team_run_id') else [
                    t for t in repo.list_team_runs() if t.root_run_id == plan['run_id']]
                for linked in linked_teams:
                    if linked and linked.active_plan_revision:
                        linked_plan = repo.get_team_plan_revision(linked.id, linked.active_plan_revision)
                        if linked_plan.plan.get('preview_plan_id') == plan['id']:
                            return repo.update_plan_execution(plan['id'], status='started', team_run_id=linked.id)
            expected_files = payload.get('source_files', {})
            conversation = repo.get_conversation(plan['conversation_id'])
            # Started runs are never replayed, even when they have already changed files.
            already_started = repo.get_run('run_' + plan['id']) if payload.get('target') != 'team' else None
            source_workspace = conversation.workspace
            if expected_files and payload.get('existing_team_id') and self._team_worktrees:
                source_team = repo.get_team_run(payload['existing_team_id'])
                source_workspace = self._team_worktrees.read_view(source_team.id, source_team.integration_head)
            if not already_started and source_fingerprints(source_workspace, expected_files) != expected_files:
                raise StorageConflictError('规划时调查的文件已变化，请撤回并核对新版本后重新提交方案')
            if payload.get('target') == 'team':
                if self._team_worktrees is None or not getattr(getattr(self.agent_factory, 'env', None), 'team_runtime_enabled', False):
                    raise ValueError('Agent Team 当前不可用')
                active = repo.get_active_team_run_for_conversation(plan['conversation_id'])
                # Root run identifies this exact submitted revision, including crash recovery.
                if active and active.root_run_id != plan['run_id'] and active.id not in {plan.get('team_run_id'), payload.get('existing_team_id')}:
                    raise StorageConflictError('会话已关联其他 Team，不能启动旧方案')
                if active and active.state.value == 'running':
                    revision = repo.get_team_plan_revision(active.id, active.active_plan_revision)
                    if revision.plan.get('preview_plan_id') == plan['id']:
                        return repo.update_plan_execution(plan['id'], status='started', team_run_id=active.id)
                    raise StorageConflictError('团队已按其他版本执行，不能重复启动')
                if task_snapshot(repo, payload['task_list_id'], payload['team_input']['plan']) != payload['task_snapshot']:
                    raise StorageConflictError('任务内容已变化，请撤回方案并重新提交后再批准')
                kwargs = dict(payload['team_input'])
                kwargs['plan'] = {**kwargs['plan'], 'preview_plan_id': plan['id']}
                kwargs['baseCommit'] = active.base_commit if active else kwargs.get('baseCommit', 'HEAD')
                if not active and kwargs['baseCommit'] == 'HEAD':
                    self._team_worktrees.prepare_local_repository(conversation.workspace)
                tool = LeadTeamPlanTool(repo, self._team_worktrees, plan['conversation_id'], plan['run_id'],
                                       payload['task_list_id'], getattr(self.agent_factory, 'memory_access', None))
                result = json.loads(tool.run(**kwargs))
                team_id, revision = result['team_run_id'], result['plan_revision']
                repo.update_plan_execution(plan['id'], status='starting', team_run_id=team_id)
                self._team_worktrees.ensure_baseline_ready(team_id)
                repo.decide_team_plan_revision(team_id, revision, decision='approve', decided_by='user',
                    reason='批准统一方案 ' + plan['id'], command_id='plan-approve:' + plan['id'])
                return repo.update_plan_execution(plan['id'], status='started', team_run_id=team_id)
            run_id = 'run_' + plan['id']
            existing = repo.get_run(run_id)
            if existing is None:
                self.start()
                source = repo.get_run(plan['run_id'])
                prompt = '执行用户已批准的方案（版本 ' + str(plan['revision']) + '）：\n\n' + plan['markdown']
                self._submit(plan['conversation_id'], prompt, use_team=False, read_only=False,
                    plan_mode=False, approved_plan_id=plan['id'],
                    approval_mode=source.metadata.get('approval_mode') if source else None,
                    web_search_enabled=bool(source and source.metadata.get('web_search_enabled')),
                    reasoning_effort=source.metadata.get('reasoning_effort') if source else None)
            return repo.update_plan_execution(plan['id'], status='started', execution_run_id=run_id)
        except Exception as exc:
            return repo.update_plan_execution(plan['id'], status='blocked', error=str(exc))

    def configure_team_runtime(self, worktree_manager: Any) -> None:
        """Attach the Runtime-owned Worktree registry used by Team Agents."""

        self._team_worktrees = worktree_manager

    def cancel(self, run_id: str) -> RunRecord:
        activities = []
        with self._lock:
            run = self.repository.request_run_cancel(run_id)
            job = self._controls.get(run_id)
            if job is not None and run.status in {*ACTIVE_RUN_STATUSES, "cancelled"}:
                job.cancellation.cancel("Cancelled by user")
                activity = getattr(job.agent, "execution_activity", None)
                if activity is not None:
                    activities.append(activity)
                activities.extend(
                    activity for activity in self._lead_activities.values()
                    if activity.cancellation is job.cancellation and activity not in activities
                )
                event_type = "run.cancelled" if run.status == "cancelled" else "run.cancelling"
                job.emitter.emit(event_type, {"status": "cancelled" if run.status == "cancelled" else "cancelling"})
                if run.status == "cancelled":
                    # The queue retains a harmless tombstone; replay need not wait
                    # for busy workers to dequeue an already cancelled Run.
                    self._release(run_id)
        # Closing a response can call transport code; never hold the scheduler
        # lock while interrupting it, and never close the shared HTTP client.
        for activity in activities:
            activity.interrupt_request()
        if run.status in {*ACTIVE_RUN_STATUSES, 'cancelled'}:
            self.close_browser_conversation(run.conversation_id)
        return self.repository.get_run(run_id) or run

    def is_run_pending(self, run_id: str) -> bool:
        """Include final event persistence, not just the database Run status."""
        with self._lock:
            return run_id in self._controls

    def list_pending_approvals(self, conversation_id: str) -> list[ApprovalRecord]:
        """Approval lifetime follows its waiter, not the planning Run or SSE."""
        with self._lock:
            approvals = self.repository.list_approvals(conversation_id=conversation_id, status="pending")
            result = []
            for approval in approvals:
                job = self._controls.get(approval.run_id)
                broker = self._team_approval_brokers.get(approval.id) or (job.broker if job else None)
                if broker is not None and any(request.id == approval.id for request in broker.pending):
                    result.append(approval)
                else:
                    # Cancelled/restarted workers cannot consume old approvals.
                    self.repository.expire_pending_approvals(approval_id=approval.id)
                    self._team_approval_brokers.pop(approval.id, None)
            return result

    def resolve_approval(
        self,
        run_id: str,
        approval_id: str,
        decision: str,
    ) -> ApprovalRecord:
        approval = self.repository.get_approval(approval_id)
        if approval is None or approval.run_id != run_id:
            raise RecordNotFoundError(f"Approval not found for run: {approval_id}")
        if approval.status != "pending":
            if approval.decision != decision:
                raise ValueError(
                    f"Approval already resolved as {approval.decision}: {approval_id}"
                )
            return approval
        with self._lock:
            job = self._controls.get(run_id)
            broker = self._team_approval_brokers.get(approval_id) or (job.broker if job else None)

            def persist_decision() -> None:
                resolved = self.repository.resolve_approval(approval_id, decision)
                if resolved.status != ("allowed" if decision == "allow" else "denied"):
                    raise StorageConflictError("审批已失效，请等待新的审批请求。")

            # Persist before waking the exact waiter; an unrelated live Lead Run
            # must never intercept a Teammate's permission decision.
            accepted = broker is not None and broker.resolve(approval_id, decision == "allow", before_resolve=persist_decision)
            self._team_approval_brokers.pop(approval_id, None)
            if not accepted:
                self.repository.expire_pending_approvals(approval_id=approval_id)
                raise StorageConflictError("审批已失效，原操作已停止，请等待新的审批请求。")
        EventEmitter(RecordingEventSink(self.repository), context=ExecutionContext(
            conversation_id=approval.conversation_id, run_id=run_id,
        )).emit("approval.allowed" if decision == "allow" else "approval.denied", {
            "approval_id": approval_id, "decision": decision, "tool_name": approval.tool_name,
        })
        return self.repository.get_approval(approval_id)

    def _team_permission_broker(self, emitter: EventEmitter, team_id: str, attempt_id: str | None = None) -> WaitingPermissionBroker:
        """Publish permission requests for both foreground and background Team agents."""
        def on_permission(request: PermissionRequest) -> None:
            public_input = _public_approval_input(request.tool_name, request.tool_input)
            with self._lock:
                persisted = self.repository.create_approval(
                    emitter.context.run_id,
                    approval_id=request.id,
                    tool_name=request.tool_name,
                    tool_input=public_input,
                    reason=request.reason,
                    expires_at=_approval_expiry(request.timeout),
                    tool_call_id=request.tool_use_id,
                    metadata={"summary": _approval_summary(request.tool_name, public_input),
                              "agent_id": request.agent_id or emitter.context.agent_id,
                              "team_run_id": team_id, "attempt_id": attempt_id},
                )
                self._team_approval_brokers[persisted.id] = broker
            emitter.emit(
                "approval.requested",
                {
                    "approval_id": persisted.id,
                    "tool_name": persisted.tool_name,
                    "input": public_input,
                    "reason": persisted.reason,
                    "summary": _approval_summary(
                        persisted.tool_name, persisted.tool_input
                    ),
                    "team_run_id": team_id,
                    "attempt_id": attempt_id,
                },
            )

        def on_timeout(request: PermissionRequest, reason: str = "approval timeout") -> None:
            with self._lock:
                self._team_approval_brokers.pop(request.id, None)
            approval = self.repository.get_approval(request.id)
            if approval is not None and approval.status == "pending":
                self.repository.expire_pending_approvals(approval_id=request.id)
            emitter.emit(
                "approval.expired",
                {
                    "approval_id": request.id,
                    "tool_name": request.tool_name,
                    "team_run_id": team_id,
                    "attempt_id": attempt_id,
                    "reason": reason,
                },
            )

        broker = WaitingPermissionBroker(
            default_timeout=self.approval_timeout,
            on_request=on_permission,
            on_timeout=on_timeout,
            on_abandon=lambda request: on_timeout(request, "approval wait cancelled"),
        )
        return broker

    def authorize_team_validation(self, team_id, attempt_id, cwd, command, cancellation):
        """Runtime checks use the same approval channel as member tool calls."""
        from codeagent.permissions import PermissionPolicy
        from codeagent.runtime.validation import permission_input
        team = self.repository.get_team_run(team_id)
        emitter = EventEmitter(RecordingEventSink(self.repository), context=ExecutionContext(
            conversation_id=team.conversation_id, run_id=team.root_run_id,
            turn_id=f"validation_{uuid4().hex}", agent_id=team.lead_agent_id))
        root_run = self.repository.get_run(team.root_run_id)
        policy = PermissionPolicy(workspace=Path(cwd), cancellation=cancellation,
            approval_mode=root_run.metadata.get("approval_mode") if root_run else None,
            broker=self._team_permission_broker(emitter, team_id, attempt_id), approval_timeout=self.approval_timeout)
        return policy.check("bash", permission_input(Path(cwd), command))

    def create_team_agent(
        self,
        session: Any,
        attempt: Any,
        cancellation: CancellationToken,
        worktree_manager: Any,
    ) -> Any:
        """Build one independent Teammate Agent rooted at its bound Worktree."""

        team = self.repository.get_team_run(attempt.team_run_id)
        if team is None:
            raise RecordNotFoundError(f"TeamRun not found: {attempt.team_run_id}")
        conversation = self.repository.get_conversation(team.conversation_id)
        if conversation is None:
            raise RecordNotFoundError(
                f"Conversation not found: {team.conversation_id}"
            )
        task = self.repository.get_task_resource(attempt.task_list_id, attempt.task_id)
        task_kind = str(task.task.metadata.get("kind") or "analysis").lower()
        binding = self.repository.get_attempt_worktree_binding(attempt.id)
        if task_kind == "code":
            if binding is None:
                raise RuntimeError("Code Teammate has no Worktree binding")
            binding = worktree_manager.validate_binding(binding.id)
            execution_workspace = binding.path
        else:
            if binding is not None:
                raise RuntimeError("Analysis Teammate must not have a Worktree binding")
            execution_workspace = conversation.workspace
            if team.integration_mode == "managed":
                manager = worktree_manager.for_team(team.id) if hasattr(worktree_manager, "for_team") else worktree_manager
                execution_workspace = manager.read_view(attempt.attempt_base_commit)
        emitter = EventEmitter(
            RecordingEventSink(self.repository),
            context=ExecutionContext(
                conversation_id=team.conversation_id,
                run_id=team.root_run_id,
                turn_id=f"teamturn_{uuid4().hex}",
                agent_id=attempt.agent_id,
                parent_agent_id=team.lead_agent_id,
            ),
        )

        broker = self._team_permission_broker(emitter, team.id, attempt.id)
        team_factory_method = getattr(self.agent_factory, "for_execution_workspace", None)
        if callable(team_factory_method):
            workspace_factory = team_factory_method(
                execution_workspace,
                project_workspace=conversation.workspace,
            )
        else:
            factory_method = getattr(self.agent_factory, "for_workspace", None)
            workspace_factory = (
                factory_method(execution_workspace)
                if callable(factory_method)
                else self.agent_factory
            )
        return workspace_factory.create(
            event_emitter=emitter,
            cancellation=cancellation,
            permission_broker=broker,
            checkpoint=None,
            team_session=session,
            team_attempt=attempt,
            worktree_manager=worktree_manager,
        )

    def team_lead_activities(self) -> tuple[ExecutionActivity, ...]:
        """Expose active foreground Lead calls to the existing Team watchdog."""
        with self._lock:
            return tuple(self._lead_activities.values())

    def control_team_lead(self, team_id: str, interrupt: bool) -> bool:
        with self._lock:
            activity = self._lead_activities.get(team_id)
            if activity is not None and interrupt:
                activity.cancellation.cancel("Team execution stopped")
                activity.interrupt_request()
            return activity is not None

    def _lead_plan_options(self, team):
        if team.state.value == 'planning' and any(
            p.get('team_run_id') == team.id for p in self.repository.list_planning_revisions(team.conversation_id)
        ):
            self.repository.set_planning_mode(team.conversation_id, 'planning', 'team')
            return {'plan_mode': True}
        return {}

    def run_team_lead_cycle(
        self,
        team_run_id: str,
        *,
        run_id: str | None = None,
        cancellation: CancellationToken | None = None,
        execution_activity: ExecutionActivity | None = None,
    ) -> Any:
        """Run one serialized Root/Lead turn from its durable Team inbox."""

        if self._team_worktrees is None:
            raise RuntimeError("Team Worktree registry is not configured")
        team = self.repository.get_team_run(team_run_id)
        if team is None:
            raise RecordNotFoundError(f"TeamRun not found: {team_run_id}")
        conversation = self.repository.get_conversation(team.conversation_id)
        if conversation is None:
            raise RecordNotFoundError(f"Conversation not found: {team.conversation_id}")
        sessions = [
            session
            for session in self.repository.list_agent_sessions(
                team.id, role=TeamAgentRole.LEAD.value
            )
            if session.state
            not in {
                AgentSessionState.FAILED,
                AgentSessionState.LOST,
                AgentSessionState.SHUTDOWN,
            }
        ]
        if len(sessions) != 1:
            raise RuntimeError("TeamRun must have exactly one active Lead Session")
        session = sessions[0]
        with self._lock:
            lead_lock = self._lead_locks.setdefault(team.id, threading.Lock())
        with lead_lock:
            session = self.repository.get_agent_session(session.id)
            if session.state in {
                AgentSessionState.FAILED,
                AgentSessionState.LOST,
                AgentSessionState.SHUTDOWN,
            }:
                raise RuntimeError(f"Lead Session is terminal: {session.state.value}")
            if session.state is not AgentSessionState.WORK:
                session = self.repository.transition_agent_session(
                    session.id, AgentSessionState.WORK.value
                )
            all_pending = self.repository.fetch_unacked_team_messages(session.id)
            pending = [
                message
                for message in all_pending
                if message.type != "USER_INSTRUCTION"
                or (
                    run_id is not None
                    and str(message.payload.get("run_id") or "") == run_id
                )
            ]
            if not pending:
                self.repository.transition_agent_session(
                    session.id, AgentSessionState.IDLE.value
                )
                return None
            token = cancellation or CancellationToken()
            emitter = EventEmitter(
                RecordingEventSink(self.repository),
                context=ExecutionContext(
                    conversation_id=team.conversation_id,
                    run_id=run_id or team.root_run_id,
                    turn_id=f"leadturn_{uuid4().hex}",
                    agent_id=team.lead_agent_id,
                ),
            )
            factory_method = getattr(self.agent_factory, "for_workspace", None)
            lead_workspace = conversation.workspace
            team = self.repository.get_team_run(team.id)
            if team.integration_mode == "managed":
                manager = self._team_worktrees.for_team(team.id)
                lead_workspace = manager.read_view(team.integration_head)
            workspace_factory = (
                factory_method(lead_workspace)
                if callable(factory_method)
                else self.agent_factory
            )
            team_factory_method = getattr(self.agent_factory, "for_execution_workspace", None)
            if team.integration_mode == "managed" and callable(team_factory_method):
                workspace_factory = team_factory_method(lead_workspace, project_workspace=conversation.workspace)
            agent = workspace_factory.create(
                event_emitter=emitter,
                cancellation=token,
                permission_broker=self._team_permission_broker(emitter, team.id),
                checkpoint=None,
                team_session=session,
                worktree_manager=self._team_worktrees,
                **self._lead_plan_options(team),
            )
            activity = execution_activity or agent.execution_activity or ExecutionActivity(token)
            agent.set_execution_activity(activity)
            with self._lock:
                if self.repository.get_team_run(team.id).state.value in {"pausing", "paused", "cancelled"}:
                    raise CancelledError("团队已暂停或结束，请先恢复团队")
                self._lead_activities[team.id] = activity
            try:
                result = AgentSessionRunner(self.repository).run(
                    agent, session.id,
                    prompt=(f"本轮只读代码目录固定在团队版本 C{team.integration_revision}，commit {team.integration_head}。"
                            "审查候选时使用对应候选快照；运行中的集成不会改变本轮目录。"
                            if team.integration_mode == "managed" else None),
                    included_message_ids=frozenset(message.id for message in pending),
                )
            except ModelCallTimeout as exc:
                self.repository.transition_agent_session(
                    session.id, AgentSessionState.WAITING.value,
                    waiting_reason=exc.reason_code,
                )
                raise
            finally:
                with self._lock:
                    self._lead_activities.pop(team.id, None)
            unresolved = _unresolved_lead_actions(self.repository, team.id, pending)
            if unresolved:
                reason = "Lead did not persist required decision(s): " + ", ".join(
                    unresolved
                )
                self.repository.transition_agent_session(
                    session.id,
                    AgentSessionState.WAITING.value,
                    waiting_reason="lead_decision_not_recorded",
                )
                result.stop_reason = "runtime_contract:lead_decision_not_recorded"
                result.final_text = "\n\n".join(
                    item for item in (result.final_text, f"Runtime: {reason}") if item
                )
            return result

    def _execute_team_lead(self, job: _RunJob, team: Any) -> None:
        lead_profile = (
            PromptMode.TEAM_PLANNER
            if getattr(team.state, "value", team.state) == "planning"
            else PromptMode.TEAM_LEAD
        )
        job.emitter.emit(
            "agent.profile.selected",
            {
                "profile": lead_profile.value,
                "requested_mode": "active_team",
                "team_run_id": team.id,
            },
        )
        sessions = [
            session
            for session in self.repository.list_agent_sessions(
                team.id, role=TeamAgentRole.LEAD.value
            )
            if session.state
            not in {
                AgentSessionState.FAILED,
                AgentSessionState.LOST,
                AgentSessionState.SHUTDOWN,
            }
        ]
        if len(sessions) != 1:
            raise RuntimeError("TeamRun must have exactly one active Lead Session")
        session = sessions[0]
        MessageBus(self.repository).send(
            team.id,
            sender_type="runtime",
            recipient_type="lead",
            recipient_agent_id=team.lead_agent_id,
            recipient_generation=session.generation,
            message_type="USER_INSTRUCTION",
            payload={"content": job.prompt, "run_id": job.run_id},
            dedupe_key=f"user-instruction:{job.run_id}",
            priority="control",
        )
        result = self.run_team_lead_cycle(
            team.id, run_id=job.run_id, cancellation=job.cancellation
        )
        if result is None:
            raise RuntimeError("Lead USER_INSTRUCTION was not available to its Session")
        job.cancellation.raise_if_cancelled()
        terminal_status = (
            "failed"
            if result.stop_reason.startswith(
                ("recovery_failed", "max_iterations", "runtime_contract")
            )
            else "completed"
        )
        if result.final_text:
            self.repository.create_message(
                job.conversation_id,
                role="assistant",
                content=result.final_text,
                run_id=job.run_id,
                metadata={
                    "status": "complete" if terminal_status == "completed" else "failed",
                    "team_run_id": team.id,
                    "agent_role": "lead",
                },
            )
            job.emitter.emit(
                "message.completed",
                {
                    "role": "assistant",
                    "content": result.final_text,
                    "chars": len(result.final_text),
                    "team_run_id": team.id,
                    "agent_role": "lead",
                },
            )
        current_run = self.repository.get_run(job.run_id)
        self.repository.update_run_status(
            job.run_id,
            terminal_status,
            error=result.final_text if terminal_status == "failed" else None,
            metadata={
                **(current_run.metadata if current_run is not None else {}),
                "stop_reason": result.stop_reason,
                "usage": result.usage.to_dict(),
                "team_run_id": team.id,
                "agent_role": "lead",
                "agent_profile": lead_profile.value,
            },
        )
        job.emitter.emit(
            "run.completed" if terminal_status == "completed" else "run.failed",
            {
                "status": terminal_status,
                "stop_reason": result.stop_reason,
                "usage": result.usage.to_dict(),
                "modified_files": [],
                "team_run_id": team.id,
                "agent_role": "lead",
            },
        )

    def _worker(self) -> None:
        while True:
            job = self._jobs.get()
            try:
                if job is None:
                    return
                if self._stopping.is_set():
                    current = self.repository.get_run(job.run_id)
                    if current is not None and current.status == "queued":
                        self.repository.update_run_status(
                            job.run_id,
                            "interrupted",
                            error={"message": "Web runtime stopped before execution"},
                        )
                        job.emitter.emit(
                            "run.interrupted",
                            {"status": "interrupted", "reason": "runtime shutdown"},
                        )
                else:
                    self._execute(job)
            except Exception as exc:
                # A failed checkpoint/event write must not permanently lose a worker.
                logger.exception("Run worker failed for %s", job.run_id if job else None)
                if job is not None:
                    try:
                        current = self.repository.get_run(job.run_id)
                        if current is not None and current.status in ACTIVE_RUN_STATUSES:
                            error = {"type": type(exc).__name__, "message": str(exc)}
                            self.repository.update_run_status(job.run_id, "failed", error=error)
                            job.emitter.emit("run.failed", {"status": "failed", "error": error})
                    except Exception:
                        logger.exception("Could not persist failed Run %s", job.run_id)
            finally:
                if job is not None:
                    self._release(job.run_id)
                self._jobs.task_done()

    def _execute(self, job: _RunJob) -> None:
        agent = None
        try:
            with self._lock:
                current = self.repository.get_run(job.run_id)
                if current is None or current.status not in ACTIVE_RUN_STATUSES:
                    return
                job.cancellation.raise_if_cancelled()
                self.repository.start_run(job.run_id)
                job.emitter.emit("run.started", {"status": "running"})
            active_team = self.repository.get_active_team_run_for_conversation(
                job.conversation_id
            )
            if retirement.HISTORY_ONLY and (job.use_team or active_team is not None):
                raise StorageConflictError(retirement.NOTICE)
            if active_team is not None:
                if job.read_only:
                    raise ValueError("A Team became active after this read-only request was queued")
                self._execute_team_lead(job, active_team)
                return
            if job.use_team and not job.plan_mode and self._team_worktrees is not None:
                try:
                    self._team_worktrees.for_workspace(job.workspace).inspect_baseline("HEAD")
                except WorktreeError as exc:
                    raise ValueError(
                        "Agent Team 启动检查失败：当前 Worktree 模式需要 Git 仓库根目录，"
                        "并且已有至少一次本地提交。新项目请先初始化本地 Git 仓库和初始提交，"
                        "或使用普通模式创建项目后再启用 Team；不需要推送 GitHub。"
                        f"具体原因：{exc}"
                    ) from exc
            if not job.use_team:
                missing = self.repository.get_uncheckpointed_tool_run(job.conversation_id, exclude_run_id=job.run_id)
                if missing is not None and getattr(self.agent_factory, "supports_native_collaboration", False):
                    from codeagent.multiagent.adapter import recover_root
                    recovery_factory = self.agent_factory.for_workspace(job.workspace)
                    if recover_root(recovery_factory, self.repository, missing):
                        missing = self.repository.get_uncheckpointed_tool_run(job.conversation_id, exclude_run_id=job.run_id)
                if missing is not None:
                    raise RuntimeError(f"上次运行 {missing.id} 未能保存完整上下文，已暂停继续执行，以免重复产生副作用。请先恢复该运行的检查点，或核实实际状态后新建会话。")
            checkpoint = self.repository.get_latest_checkpoint(job.conversation_id)
            factory_method = getattr(self.agent_factory, "for_workspace", None)
            workspace_factory = (
                factory_method(job.workspace)
                if job.workspace and callable(factory_method)
                else self.agent_factory
            )
            profile = (
                PromptMode.TEAM_PLANNER
                if job.use_team
                else PromptMode.NORMAL
            )
            job.emitter.emit(
                "agent.profile.selected",
                {
                    "profile": profile.value,
                    "requested_mode": "team" if job.use_team else "single",
                },
            )
            create_kwargs = {
                "event_emitter": job.emitter,
                "cancellation": job.cancellation,
                "permission_broker": job.broker,
                "checkpoint": checkpoint,
            }
            if job.use_team:
                create_kwargs["root_prompt_mode"] = profile
            if job.approval_mode is not None:
                create_kwargs["approval_mode"] = job.approval_mode
            if job.read_only:
                create_kwargs["read_only"] = True
            if job.plan_mode:
                create_kwargs['plan_mode'] = True
            if job.web_search_enabled:
                create_kwargs["web_search_enabled"] = True
            if job.reasoning_effort is not None:
                create_kwargs["reasoning_effort"] = job.reasoning_effort
            if not job.use_team and getattr(workspace_factory, "supports_native_collaboration", False):
                # Pin tool schema generation to the conversation checkpoint. Existing
                # ordinary conversations keep their prefix; new ones gain delegation.
                create_kwargs["native_collaboration"] = checkpoint is None or bool(
                    checkpoint.metadata.get("native_collaboration", False))
            agent = workspace_factory.create(**create_kwargs)
            with self._lock:
                job.agent = agent
            if not job.use_team:
                with self._lock:
                    job.cancellation.raise_if_cancelled()
                    current = self.repository.get_run(job.run_id) or current
                    current = self.repository.update_run_status(
                        job.run_id, current.status,
                        metadata={**current.metadata, "tool_checkpoint_required": True,
                                  **({"cvm_config": agent.config.cvm.snapshot()}
                                     if getattr(getattr(agent, "config", None), "cvm", None) is not None
                                     and agent.config.cvm.contract != "off" else {})},
                    )
            prompt = job.prompt
            if job.attachments:
                from codeagent.speech import prepare_input
                prompt = prepare_input(job.prompt, job.attachments, getattr(workspace_factory, "env", None),
                                       check=job.cancellation.raise_if_cancelled, emitter=job.emitter)
            result = agent.run(prompt)
            job.cancellation.raise_if_cancelled()
            terminal_status = (
                "failed" if is_execution_failure(result.stop_reason)
                else "completed"
            )
            active_team = self.repository.get_active_team_run_for_conversation(
                job.conversation_id
            )
            contract_error = None
            if job.use_team and active_team is None and not job.plan_mode:
                terminal_status = "failed"
                contract_error = (
                    "Explicit Team mode ended without submitting a Team Plan. "
                    "No TeamRun, Attempt, or Worktree was created."
                )
                job.emitter.emit(
                    "team.plan.not_submitted",
                    {"status": "failed", "reason": contract_error},
                )
            final_text = result.final_text
            if contract_error:
                final_text = "\n\n".join(
                    item for item in (result.final_text, f"Runtime: {contract_error}") if item
                )
            if final_text:
                self.repository.create_message(
                    job.conversation_id,
                    role="assistant",
                    content=final_text,
                    run_id=job.run_id,
                    metadata={"status": "complete" if terminal_status == "completed" else "failed"},
                )
                job.emitter.emit(
                    "message.completed",
                    {
                        "role": "assistant",
                        "content": final_text,
                        "chars": len(final_text),
                    },
                )
            self._finish(
                job,
                agent,
                terminal_status,
                error=(final_text if terminal_status == "failed" else None),
                metadata={
                    **current.metadata,
                    "stop_reason": result.stop_reason,
                    "usage": result.usage.to_dict(),
                    **(
                        {"team_run_id": active_team.id}
                        if active_team is not None
                        else {}
                    ),
                },
            )
            job.emitter.emit(
                "run.completed" if terminal_status == "completed" else "run.failed",
                {
                    "status": terminal_status,
                    "stop_reason": result.stop_reason,
                    "usage": result.usage.to_dict(),
                    "modified_files": list(agent.context.state.files_changed),
                },
            )
        except ModelCallTimeout as exc:
            error = {"type": exc.reason_code, "message": exc.reason}
            if agent is not None:
                self._finish(job, agent, "failed", error=error)
            else:
                self.repository.update_run_status(job.run_id, "failed", error=error)
            job.emitter.emit("run.failed", {"status": "failed", "error": error})
        except CancelledError as exc:
            latest = self.repository.get_run(job.run_id)
            if latest is not None and latest.status not in {"cancelled", "completed", "failed", "interrupted"}:
                if agent is not None:
                    self._finish(job, agent, "cancelled", error={"message": exc.reason})
                else:
                    self.repository.update_run_status(job.run_id, "cancelled", error={"message": exc.reason})
            job.emitter.emit("run.cancelled", {"status": "cancelled", "reason": exc.reason})
        except Exception as exc:
            error = {"type": type(exc).__name__, "message": str(exc)}
            if agent is not None:
                self._finish(job, agent, "failed", error=error)
            else:
                self.repository.update_run_status(job.run_id, "failed", error=error)
            job.emitter.emit("run.failed", {"status": "failed", "error": error})

    def _finish(
        self,
        job: _RunJob,
        agent: Any,
        status: str,
        *,
        error: Any | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        from codeagent.messages import validate_tool_history

        validate_tool_history(agent.messages)
        checkpoint_metadata = {
            "tool_history_version": 1,
            "todo_revision": (
                agent.context.todo_store.revision if agent.context.todo_store else 0
            ),
        }
        if "execute_plan" in getattr(agent, "tools", ()):
            checkpoint_metadata["native_collaboration"] = True
            checkpoint_metadata["native_tools_version"] = 2
        export_state = getattr(agent, "export_execution_state", None)
        if not job.use_team and callable(export_state):
            checkpoint_metadata["execution_guard"] = export_state()
        export_cvm = getattr(agent, "export_cvm_state", None)
        if not job.use_team and callable(export_cvm):
            cvm = export_cvm()
            if cvm is not None:
                checkpoint_metadata["cvm"] = cvm
        self.repository.finish_run_with_checkpoint(
            job.run_id,
            status=status,
            messages=agent.messages,
            todos=agent.context.todo_store.todos if agent.context.todo_store else [],
            context=serialize_runtime_state(agent.context.state),
            error=error,
            metadata=metadata,
            checkpoint_metadata=checkpoint_metadata,
        )

    def _release(self, run_id: str) -> None:
        with self._lock:
            self._controls.pop(run_id, None)


def _approval_summary(tool_name: str, tool_input: dict[str, Any]) -> str:
    if tool_name == "bash":
        return str(tool_input.get("command") or "执行命令")
    path = tool_input.get("file_path") or tool_input.get("path")
    return f"{tool_name}: {path}" if path else tool_name


def _unresolved_lead_actions(
    repository: Any, team_run_id: str, messages: list[Any]
) -> list[str]:
    unresolved: list[str] = []
    team_messages = None
    for message in messages:
        if message.type == "ATTEMPT_PLAN_SUBMITTED" and message.attempt_id:
            revision = int(message.payload.get("attempt_plan_revision") or 0)
            plans = repository.list_attempt_plans(message.attempt_id)
            plan = next((item for item in plans if item.revision == revision), None)
            if plan is not None and plan.status.value == "submitted":
                unresolved.append(f"Attempt {message.attempt_id} plan p{revision}")
        elif message.type == "CANDIDATE_SUBMITTED":
            candidate_id = str(message.payload.get("candidate_id") or "")
            if candidate_id:
                candidate = repository.get_candidate(candidate_id)
                if candidate.status.value == "submitted":
                    unresolved.append(f"Candidate {candidate_id}")
        elif message.type == "QUESTION":
            if team_messages is None:
                team_messages = repository.list_team_messages(team_run_id)
            if not any(
                item.type == "ANSWER" and item.correlation_id == message.id
                for item in team_messages
            ):
                unresolved.append(f"Question {message.id}")
    return unresolved


def _conversation_title(prompt: str, limit: int = 36) -> str:
    one_line = " ".join(prompt.split())
    return one_line if len(one_line) <= limit else one_line[:limit].rstrip() + "…"


def _public_approval_input(tool_name: str, value: dict[str, Any]) -> dict[str, Any]:
    if tool_name not in {"write_file", "edit_file"}:
        return dict(value)
    public = dict(value)
    for key in ("content", "old_string", "new_string"):
        if key in public:
            public[f"{key}_chars"] = len(str(public.pop(key)))
    return public


def _approval_expiry(timeout: float | None) -> str | None:
    if timeout is None:
        return None
    return (datetime.now(UTC) + timedelta(seconds=max(0.0, timeout))).isoformat()


__all__ = ["AgentFactory", "RunScheduler"]
