"""Composition root for an isolated web-run Agent instance."""

from __future__ import annotations

import json
import threading
from dataclasses import fields, replace
from pathlib import Path
from typing import Any
from uuid import uuid4
from weakref import WeakSet

from codeagent import (
    Agent,
    ContextManager,
    EnvironmentConfig,
    MemoryManager,
    MemoryStore,
    PromptMode,
    PromptRuntime,
    PlanningBackend,
    RecoveryRuntime,
    SkillLoader,
    TodoStore,
    create_default_hooks,
    create_default_registry,
)
from codeagent.context import RuntimeState
from codeagent.events import EventEmitter, UsageTracker
from codeagent.mcp import McpRouter
from codeagent.mcp.browser import BrowserSessions
from codeagent.browser.tools import BrowserSessions as BuiltinBrowserSessions
from codeagent.mcp.approval import is_bundled_browser
from codeagent.mcp.config import load_mcp_servers
from codeagent.mcp.trust import McpTrustStore
from codeagent.messages import reconcile_tool_history
from codeagent.model_metadata import supports_images
from codeagent.memory import MemoryAccessController, MemoryWriteBlocked
from codeagent.permissions import PermissionPolicy, WaitingPermissionBroker
from codeagent.runtime import CancellationToken, RuntimeDataPaths
from codeagent.runtime.activity import ExecutionActivity
from codeagent.runtime.execution import RunBudget
from codeagent.runtime.parallel import Admission
from codeagent.tools import LoadContextHistoryTool, LoadToolOutputTool, TodoWriteTool, WorkspaceGuard
from codeagent.web.artifacts import RegisterArtifactTool
from codeagent.web.questions import WebUserQuestions
from codeagent.tools.search_code import SearchCodeTool


class WebAgentFactory:
    """Build fresh, non-shared mutable runtime objects for one workspace."""

    supports_native_collaboration = True

    def __init__(
        self,
        env: EnvironmentConfig,
        workspace: str | Path,
        task_service: Any,
        *,
        project_workspace: str | Path | None = None,
        data_paths: RuntimeDataPaths | None = None,
        memory_access: MemoryAccessController | None = None,
    ) -> None:
        self.env = env
        self.workspace = Path(workspace).resolve()
        self.project_workspace = Path(project_workspace or workspace).resolve()
        self.workspace_guard = WorkspaceGuard(self.workspace)
        self.task_service = task_service
        self.data_paths = data_paths or RuntimeDataPaths(env.data_dir)
        self.memory_access = memory_access or MemoryAccessController()
        self._mcp_routers: dict[tuple[Path, Path, bool], McpRouter] = {}
        self._mcp_lock = threading.RLock()
        self._retired_mcp_routers: WeakSet[McpRouter] = WeakSet()
        self.browser_sessions = (BuiltinBrowserSessions(channel=env.browser_channel, headless=env.browser_headless)
                                 if env.browser_backend == 'builtin' else BrowserSessions())

    def create(
        self,
        *,
        event_emitter: EventEmitter,
        cancellation: CancellationToken,
        permission_broker: WaitingPermissionBroker,
        checkpoint: Any | None = None,
        root_prompt_mode: PromptMode | None = None,
        approval_mode: str | None = None,
        read_only: bool = False,
        plan_mode: bool = False,
        web_search_enabled: bool = False,
        reasoning_effort: str | None = None,
        native_collaboration: bool = False,
        native_worker: bool = False,
        execution_budget: RunBudget | None = None,
        tool_admission: Admission | None = None,
    ) -> Agent:
        root_mode = root_prompt_mode or PromptMode.NORMAL
        web_search_config = replace(
            self.env.web_search_config,
            enabled=web_search_enabled,
        )
        self._import_legacy_context()
        state = RuntimeState()
        messages: list[dict[str, Any]] = []
        if checkpoint is not None:
            messages = [dict(item) for item in checkpoint.messages]
            messages, repaired = reconcile_tool_history(
                messages,
                repair_missing=not getattr(checkpoint, "metadata", {}).get("tool_history_version"),
            )
            if repaired:
                event_emitter.emit("history.repaired", {"tool_use_ids": repaired, "status": "unknown"})
            state = _restore_runtime_state(checkpoint.context)

        execution = event_emitter.context
        task_list = self.task_service.ensure_conversation_task_list(
            execution.conversation_id
        )
        # Keep existing standalone task lists operable, including their dependency
        # checks. New personal sessions use separate checklists.
        legacy_tasks = (
            not native_collaboration and not native_worker
            and bool(self.task_service.list_task_resources(task_list.id))
        )
        personal_plan = not legacy_tasks
        planning_backend = PlanningBackend.TODO if personal_plan else PlanningBackend.TASKS
        todo_store = TodoStore() if personal_plan else None
        todo_owner = execution.agent_id
        if todo_store is not None:
            saved_todos = self.task_service.get_personal_todos(execution.conversation_id, todo_owner)
            if saved_todos is not None:
                todo_store.replace(saved_todos["todos"])
            elif checkpoint is not None:
                todo_store.replace([dict(item) for item in getattr(checkpoint, "todos", ())])

        def task_state() -> str:
            resources = self.task_service.list_task_resources(task_list.id)
            return json.dumps(
                [resource.to_dict(camel_case=True) for resource in resources],
                ensure_ascii=False,
                indent=2,
            )

        changed_files = set(state.files_changed)
        context_root = self.data_paths.context_dir(
            self.project_workspace,
            conversation_id=execution.conversation_id,
            agent_id=execution.agent_id,
        )
        context_config = replace(
            self.env.context_config,
            transcript_dir=context_root / "transcripts",
            tool_output_dir=context_root / "tool-results",
        )
        context = ContextManager(
            config=context_config,
            state=state,
            todo_store=todo_store,
            task_state_provider=task_state if not personal_plan or native_collaboration else None,
        )
        skill_loader = self._skill_loader()
        memory_store = self._memory_store(
            always_read_only=read_only or plan_mode or native_worker
        )
        recovery = RecoveryRuntime(self.env.recovery_config)
        memory_manager = (
            MemoryManager(
                memory_store,
                self.env.memory_config,
                recovery_runtime=recovery,
            )
            if memory_store is not None
            else None
        )
        usage_tracker = UsageTracker()

        def tools_for():
            registry = create_default_registry(
                web_search_config=web_search_config,
                lsp_config=self.env.lsp_config,
                code_search_tool=(SearchCodeTool(
                    self.workspace, self.data_paths.code_index_dir(self.workspace),
                    client=client, model=self.env.model_id, event_emitter=event_emitter,
                    embedding_config=self.env.embedding_config,
                )),
                ask_user_fn=(
                    WebUserQuestions(self.task_service, event_emitter, cancellation).ask
                ),
                skill_loader=skill_loader,
                memory_store=memory_store,
                allow_memory_write=not plan_mode and not native_worker,
                memory_max_items=self.env.memory_config.max_loaded_items,
                workspace_guard=self.workspace_guard,
                vision_supported=lambda: supports_images(client, self.env.model_id, self.env.input_modalities),
                browser_channel=self.env.browser_channel,
                changed_files=changed_files,
                planning_backend=planning_backend,
                todo_store=todo_store,
                task_service=self.task_service,
                task_list_id=task_list.id,
                conversation_id=execution.conversation_id,
                run_id=execution.run_id,
                agent_id=execution.agent_id,
            )
            if personal_plan:
                registry = registry.copy_without({"TaskCreate", "TaskUpdate", "todo_write"})
                registry.register(TodoWriteTool(store=todo_store, owner_id=todo_owner))
            registry.register(LoadToolOutputTool(context_config.tool_output_dir))
            registry.register(LoadContextHistoryTool(context_config.transcript_dir))
            if (root_mode is PromptMode.NORMAL and execution.agent_id == "agent_root"
                    and not (plan_mode or native_worker)):
                registry.register(RegisterArtifactTool(self.task_service, self.workspace_guard, event_emitter))
            router = self._mcp_router()
            if self.env.browser_backend == 'builtin':
                router.register_tools(registry, cancellation_check=cancellation.raise_if_cancelled)
                self.browser_sessions.register_tools(registry, execution.conversation_id, self.workspace)
            else:
                router.register_tools(registry, cancellation_check=cancellation.raise_if_cancelled,
                    adapt=lambda tool: self.browser_sessions.adapt(tool, execution.conversation_id))
            return registry

        if approval_mode is None and not native_worker:
            mode_run = self.task_service.get_run(execution.run_id)
            approval_mode = mode_run.metadata.get("approval_mode") if mode_run else None
        policy = PermissionPolicy(
            approval_mode=approval_mode,
            mcp_read_only=self._mcp_router().read_only_approval,
            on_decision=lambda decision: event_emitter.emit("permission.decided", decision),
            workspace=self.workspace,
            broker=permission_broker,
            cancellation=cancellation,
        )
        hooks = create_default_hooks(
            permission_policy=policy,
            workspace=self.workspace,
            log=lambda _message: None,
            planning_backend=PlanningBackend.TASKS if plan_mode or read_only else planning_backend,
            todo_store=todo_store,
            task_state_provider=(
                task_state if legacy_tasks and not plan_mode and not read_only else None
            ),
        )
        client = self.env.create_model_client(
            stream=self.env.stream,
            event_emitter=event_emitter,
            usage_tracker=usage_tracker,
            reasoning_effort=reasoning_effort,
        )

        def subagent_environment():
            sub_todos = TodoStore()
            subagent_root = context_root / "subagents" / uuid4().hex
            subagent_context_config = replace(
                context_config,
                transcript_dir=subagent_root / "transcripts",
                tool_output_dir=subagent_root / "tool-results",
            )
            subagent_tools = create_default_registry(
                web_search_config=web_search_config,
                lsp_config=self.env.lsp_config,
                code_search_tool=SearchCodeTool(self.workspace, self.data_paths.code_index_dir(self.workspace),
                                                embedding_config=self.env.embedding_config),
                todo_store=sub_todos,
                skill_loader=skill_loader,
                memory_store=memory_store,
                allow_memory_write=self.env.memory_config.allow_subagent_write,
                memory_max_items=self.env.memory_config.max_loaded_items,
                workspace_guard=self.workspace_guard,
                vision_supported=lambda: supports_images(client, self.env.model_id, self.env.input_modalities),
                browser_channel=self.env.browser_channel,
                changed_files=changed_files,
                planning_backend=PlanningBackend.TODO,
            )
            subagent_tools.register(
                LoadToolOutputTool(subagent_context_config.tool_output_dir)
            )
            subagent_tools.register(
                LoadContextHistoryTool(subagent_context_config.transcript_dir)
            )
            return (
                subagent_tools,
                create_default_hooks(
                    permission_policy=policy,
                    workspace=self.workspace,
                    todo_store=sub_todos,
                    log=lambda _message: None,
                    planning_backend=PlanningBackend.TODO,
                ),
                ContextManager(config=subagent_context_config, todo_store=sub_todos),
            )

        agent_config = self.env.to_agent_config(planning_backend=planning_backend)
        if native_worker:
            # A worker has a bounded objective, not the root's whole approved plan.
            # Preserve ordinary loop guards and keep this config instance private.
            agent_config = replace(agent_config,
                cvm=replace(agent_config.cvm, contract="off", evidence="off", verification="off"))
        agent = Agent(
            client=client,
            tools=tools_for(),
            config=agent_config,
            hooks=hooks,
            context=context,
            memory_manager=memory_manager,
            prompt_runtime=PromptRuntime(
                workspace=self.workspace,
                config=self.env.prompt_config,
            ),
            recovery_runtime=recovery,
            event_emitter=event_emitter,
            usage_tracker=usage_tracker,
            cancellation=cancellation,
            messages=messages,
            subagent_environment_factory=subagent_environment,
            skill_catalog=(skill_loader.catalog_prompt() if skill_loader else ""),
            memory_catalog=(memory_manager.catalog_prompt() if memory_manager else ""),
            allow_subagents=True,
            prompt_mode=root_mode,
            read_only=read_only,
            plan_mode=plan_mode,
            cvm_task_refs=(task_list.id,),
            execution_budget=execution_budget,
            tool_admission=tool_admission,
        )
        if checkpoint is not None:
            guard_state = getattr(checkpoint, "metadata", {}).get("execution_guard")
            if guard_state is not None:
                agent.restore_execution_state(guard_state)
        saved_cvm = getattr(checkpoint, "metadata", {}).get("cvm") if checkpoint is not None else None
        if saved_cvm is not None or agent.config.cvm.contract != "off":
            agent.restore_cvm_state(saved_cvm)
        if agent.config.cvm.contract != "off":
            run = self.task_service.get_run(execution.run_id)
            plan_id = run.metadata.get("approved_plan_id") if run is not None else None
            if plan_id:
                from codeagent.cvm.contract import ApprovedPlan
                plan = self.task_service.get_planning_revision(plan_id)
                if (plan['conversation_id'] != execution.conversation_id
                        or plan['status'] not in {'approved', 'starting', 'started', 'blocked'}
                        or plan['read_only'] or plan_mode or read_only
                        or execution.run_id not in {'run_' + plan_id, plan.get('execution_run_id')}):
                    raise ValueError("CVM plan binding requires the matching approved execution")
                agent.bind_approved_plan(ApprovedPlan(plan['id'], plan['revision'], plan['content_hash'],
                                                     plan['markdown'], json.dumps(plan['payload'], ensure_ascii=False)),
                                         task_refs=(task_list.id,))
        if native_collaboration and root_mode is PromptMode.NORMAL:
            from codeagent.multiagent.adapter import install
            install(agent, self, event_emitter, cancellation, permission_broker,
                    read_only=read_only or plan_mode, reasoning_effort=reasoning_effort, approval_mode=approval_mode)
        agent.permission_broker = permission_broker
        if agent.execution_activity is not None:
            permission_broker.execution_activity = agent.execution_activity
        if plan_mode:
            from codeagent.plan_mode import (PLAN_REMINDER, NATIVE_PLAN_REMINDER, NATIVE_RESEARCH_REMINDER, InspectProjectTool, ProjectDiffTool,
                                            PlanTool, PlanModeGate)
            plan_tool = PlanTool(self.task_service, execution.conversation_id, execution.run_id,
                                 read_only=read_only, emitter=event_emitter)
            plan_tool.on_submit = lambda: agent.request_yield("plan_approval")
            from codeagent.plan_mode import source_fingerprints
            plan_tool.source_files = lambda: source_fingerprints(self.workspace,
                [item['path'] for item in agent.context.state.files_read.values() if item.get('path')])
            registry = agent.tools
            registry.register(plan_tool)
            registry.register(InspectProjectTool(self.workspace))
            registry.register(ProjectDiffTool(self.workspace))
            gate = PlanModeGate(self.task_service, execution.conversation_id, native=native_collaboration)
            agent.tools = gate.wrap(gate.filter(registry))
            agent.tools.bind_runtime(agent._check_execution, lambda: 120.0)
            agent.hooks.register("PreToolUse", gate.guard, first=True)
            reminder = NATIVE_RESEARCH_REMINDER if native_worker else NATIVE_PLAN_REMINDER if native_collaboration else PLAN_REMINDER
            agent._sync_runtime_reminder("plan_mode", reminder, agent.messages)
            if agent.execution_activity is None:
                agent.set_execution_activity(ExecutionActivity(cancellation,
                    response_timeout=self.env.team_model_response_timeout,
                    model_timeout=self.env.team_model_call_timeout))
                permission_broker.execution_activity = agent.execution_activity
        elif agent.context.state.runtime_reminders.get("plan_mode", {}).get("active"):
            agent._sync_runtime_reminder("plan_mode", "[Plan Mode 已结束] 以当前用户授权、基础权限和已批准方案为准继续。", agent.messages)
        return agent

    def for_workspace(self, workspace: str | Path) -> "WebAgentFactory":
        """Return an isolated factory while reusing immutable environment config."""

        factory = type(self)(
            self.env,
            workspace,
            self.task_service,
            project_workspace=workspace,
            data_paths=self.data_paths,
            memory_access=self.memory_access,
        )
        factory._mcp_routers = self._mcp_routers
        factory._mcp_lock = self._mcp_lock
        factory._retired_mcp_routers = self._retired_mcp_routers
        factory.browser_sessions = self.browser_sessions
        return factory

    def for_execution_workspace(
        self, workspace: str | Path, *, project_workspace: str | Path
    ) -> "WebAgentFactory":
        """Bind tools to a Worktree while retaining the original project identity."""

        factory = type(self)(
            self.env,
            workspace,
            self.task_service,
            project_workspace=project_workspace,
            data_paths=self.data_paths,
            memory_access=self.memory_access,
        )
        factory._mcp_routers = self._mcp_routers
        factory._mcp_lock = self._mcp_lock
        factory._retired_mcp_routers = self._retired_mcp_routers
        factory.browser_sessions = self.browser_sessions
        return factory

    def close(self) -> None:
        # Called after workers have exited.
        self.browser_sessions.close()
        with self._mcp_lock:
            routers = [*self._mcp_routers.values(), *self._retired_mcp_routers]
            self._mcp_routers.clear()
            self._retired_mcp_routers.clear()
        for router in routers:
            router.close()

    def reload_mcp(self, workspace: str | Path) -> None:
        config_path = self._mcp_config_path(Path(workspace).resolve())
        retired = []
        with self._mcp_lock:
            for key in [item for item in self._mcp_routers if item[0] == config_path]:
                router = self._mcp_routers.pop(key)
                self._retired_mcp_routers.add(router)
                router.retire()
                retired.append(router)
        for router in retired:
            self.browser_sessions.retire(router)

    def _mcp_router(self, *, force_workspace_cwd: bool = False) -> McpRouter:
        config_path = self._mcp_config_path(self.workspace)
        key = (config_path, self.workspace, force_workspace_cwd)
        with self._mcp_lock:
            router = self._mcp_routers.get(key)
            if router is None:
                trust = McpTrustStore(self.data_paths.root / 'state' / 'mcp-trust.db')
                router = McpRouter(
                    config_path,
                    servers=([server for server in load_mcp_servers(config_path) if not is_bundled_browser(server)]
                             if self.env.browser_backend == 'builtin' else None),
                    workspace_root=self.workspace,
                    session_workspace=self.project_workspace,
                    force_workspace_cwd=force_workspace_cwd,
                    trust_checker=lambda server: trust.is_trusted(self.project_workspace, server),
                )
                self._mcp_routers[key] = router
            return router

    def mcp_states(self, workspace: str | Path) -> dict:
        workspace = Path(workspace).resolve()
        key = (self._mcp_config_path(workspace), workspace, False)
        with self._mcp_lock:
            router = self._mcp_routers.get(key)
        return router.states() if router else {}

    def connect_mcp(self, workspace: str | Path, name: str) -> None:
        if self.env.browser_backend == 'builtin' and any(
            server.name == name and is_bundled_browser(server)
            for server in load_mcp_servers(self._mcp_config_path(Path(workspace).resolve()))
        ):
            raise ValueError('已启用内置浏览器，直接在对话中要求打开网页即可，无需连接此旧 MCP 预设。')
        self.for_workspace(workspace)._mcp_router().connect_server(name)

    def _mcp_config_path(self, workspace: Path) -> Path:
        configured = self.env.mcp_config_path
        return configured if configured.is_absolute() else workspace / configured

    def _skill_loader(self) -> SkillLoader | None:
        if not self.env.enable_skills:
            return None
        roots = [
            self.data_paths.skill_root(root)
            for root in self.env.skill_roots
        ]
        return SkillLoader(roots=roots)

    def _memory_store(self, *, always_read_only: bool) -> MemoryStore | None:
        if not self.env.memory_config.enabled:
            return None
        root = self.data_paths.memory_dir(self.project_workspace)
        policy = self.memory_access.policy(
            self.project_workspace,
            always_read_only=always_read_only,
        )
        legacy = self.data_paths.legacy_path(
            self.project_workspace, self.env.memory_config.memory_dir
        )
        try:
            with policy.writing():
                self.data_paths.import_legacy_directory(legacy, root)
        except MemoryWriteBlocked:
            pass
        return MemoryStore(
            root=root,
            max_memory_bytes=self.env.memory_config.max_memory_bytes,
            access_policy=policy,
        )

    def _import_legacy_context(self) -> None:
        configured = self.env.context_config
        for name, legacy_value in (
            ("transcripts", configured.transcript_dir),
            ("tool-results", configured.tool_output_dir),
        ):
            legacy = self.data_paths.legacy_path(
                self.project_workspace, legacy_value
            )
            destination = self.data_paths.legacy_context_dir(
                self.project_workspace, name
            )
            self.data_paths.import_legacy_directory(legacy, destination)


def serialize_runtime_state(state: RuntimeState) -> dict[str, Any]:
    return {item.name: getattr(state, item.name) for item in fields(RuntimeState)}


def _restore_runtime_state(payload: dict[str, Any]) -> RuntimeState:
    allowed = {item.name for item in fields(RuntimeState)}
    values = {key: value for key, value in dict(payload or {}).items() if key in allowed}
    return RuntimeState(**values)


__all__ = ["WebAgentFactory", "serialize_runtime_state"]
