"""FastAPI transport for the local CodeWeft coding cockpit.

This module contains HTTP/SSE concerns only.  The scheduler owns execution and
the repository owns persistence, so either can be replaced by tests or future
adapters without changing the public API.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import threading
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from codeagent.runtime.execution import MAX_EXECUTION_ROUNDS

try:  # Keep the core/CLI package importable without optional web dependencies.
    from fastapi import FastAPI, Header, HTTPException, Query, Request, status
    from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

    from codeagent.web.schemas import (
        AnswerQuestionRequest,
        UserQuestionResponse,
        ApprovalDecisionRequest,
        ApprovalResponse,
        AttemptPlanDecisionRequest,
        AttemptResumeRequest,
        BindTaskListRequest,
        CandidateReviewRequest,
        CandidateUserApprovalRequest,
        ConversationResponse,
        CreateConversationRequest,
        ForkConversationRequest,
        CreateRunRequest,
        PlanDecisionRequest,
        CreateRunResponse,
        CreateTeamPlanRevisionRequest,
        CreateTeamRunRequest,
        CreateTaskListRequest,
        CreateTaskRequest,
        HealthResponse,
        McpConfigResponse,
        McpServerResponse,
        McpServerActionRequest,
        ManualIntegrationRequest,
        IntegrationResolutionRequest,
        MessageResponse,
        RunResponse,
        RuntimeConfigResponse,
        SaveMcpServerRequest,
        SaveModelSettingsRequest,
        DiscoverModelsRequest,
        TaskActivityResponse,
        TaskListResponse,
        TaskResourceResponse,
        TeamCancelRequest,
        TeamDecisionRequest,
        UpdateConversationRequest,
        UpdateTaskListRequest,
        UpdateTaskRequest,
        WorkspaceListingResponse,
        WorktreeDispositionRequest,
    )
except ImportError as exc:  # pragma: no cover - exercised only in a core-only install.
    FastAPI = None  # type: ignore[assignment,misc]
    _WEB_IMPORT_ERROR: ImportError | None = exc
else:
    _WEB_IMPORT_ERROR = None

from codeagent.web.models import (
    ApprovalRecord,
    ConversationRecord,
    MessageRecord,
    RunRecord,
)
from codeagent.mcp import delete_mcp_server, load_mcp_document, save_mcp_server
from codeagent.mcp.config import load_mcp_servers, parse_mcp_server
from codeagent.mcp.approval import is_bundled_browser
from codeagent.mcp.trust import McpTrustStore, server_fingerprint
from codeagent.memory import MemoryAccessController
from codeagent.web.storage import (
    ACTIVE_RUN_STATUSES,
    TERMINAL_RUN_STATUSES,
    InvalidStateTransitionError,
    RecordNotFoundError,
    SQLiteRepository,
    StorageConflictError,
)
from codeagent.web.workspaces import WorkspaceCatalog
from codeagent.tasks import TaskActivityRecord, TaskListRecord, TaskResource
from codeagent.runtime import RuntimeDataPaths
from codeagent.legacy.teams.supervisor import TeamSupervisor
from codeagent.legacy.teams import ManualIntegrationVerifier, retirement
from codeagent.legacy.teams.models import integration_summary
from codeagent.legacy.teams.worktrees import WorktreeError, WorktreeManagerRegistry


_SESSION_COOKIE = "codeagent_session"
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "testserver"})
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_HEARTBEAT_SECONDS = 10.0


def create_app(
    *,
    repository: SQLiteRepository | None = None,
    scheduler: Any | None = None,
    workspace: str | Path | None = None,
    env: Any | None = None,
    static_dir: str | Path | None = None,
    team_supervisor: Any | None = None,
) -> Any:
    """Build the local-only application with injectable runtime boundaries.

    When ``repository`` and ``scheduler`` are supplied no model configuration
    is loaded, making transport tests deterministic and credential-free.
    """

    if _WEB_IMPORT_ERROR is not None:
        raise RuntimeError(
            "The web UI dependencies are not installed. "
            "Install the project with `pip install -e .[web]`."
        ) from _WEB_IMPORT_ERROR

    workspace_path = Path(workspace or Path.cwd()).expanduser().resolve()
    workspace_catalog = WorkspaceCatalog(workspace_path)
    owns_repository = repository is None
    runtime_env = env
    repo = repository
    try:
        if scheduler is None:
            from codeagent.config import EnvironmentConfig
            from codeagent.web.factory import WebAgentFactory
            from codeagent.web.scheduler import RunScheduler

            runtime_env = runtime_env or EnvironmentConfig.from_env(allow_unconfigured=True)
        configured_data_dir = getattr(runtime_env, "data_dir", None)
        data_paths = (
            RuntimeDataPaths(configured_data_dir)
            if configured_data_dir is not None
            else RuntimeDataPaths.default()
        )
        repo = repo or SQLiteRepository.for_workspace(
            workspace_path,
            data_dir=data_paths.root,
        )
        repo.bind_unassigned_workspaces(str(workspace_path))
        memory_access = MemoryAccessController(
            repo.has_active_team_run_for_workspace
        )
        if scheduler is None:
            scheduler = RunScheduler(
                repo,
                WebAgentFactory(
                    runtime_env,
                    workspace_path,
                    repo,
                    data_paths=data_paths,
                    memory_access=memory_access,
                ),
                max_concurrent_runs=runtime_env.web_max_concurrent_runs,
            )
    except (ImportError, RuntimeError) as exc:
        if owns_repository and repo is not None:
            repo.close()
        raise RuntimeError(
            "Unable to initialize the web runtime. Check MODEL_ID/API_KEY "
            "and install the optional web dependencies."
        ) from exc
    assert repo is not None
    assert scheduler is not None
    mcp_trust = McpTrustStore(data_paths.root / 'state' / 'mcp-trust.db')
    mcp_config_lock = threading.RLock()

    static_root = _static_root(static_dir)
    session_token = secrets.token_urlsafe(32)
    team_enabled = not retirement.HISTORY_ONLY and bool(getattr(runtime_env, "team_runtime_enabled", False))
    team_write_enabled = team_enabled and bool(getattr(runtime_env, "team_write_enabled", False))
    if retirement.HISTORY_ONLY:
        team_supervisor = None
    configured_worktree_root = getattr(
        runtime_env, "team_worktree_root", Path(".codeagent-worktrees")
    )
    worktrees = WorktreeManagerRegistry(
        repo, data_paths.worktree_root(configured_worktree_root)
    )
    configure_team = getattr(scheduler, "configure_team_runtime", None)
    if callable(configure_team):
        configure_team(worktrees)
    if team_supervisor is None and team_enabled:
        builder = getattr(scheduler, "create_team_agent", None)
        lead_runner = getattr(scheduler, "run_team_lead_cycle", None)
        if callable(builder):
            team_supervisor = TeamSupervisor(
                repo,
                lambda session, attempt, cancellation: builder(
                    session, attempt, cancellation, worktrees
                ),
                enabled=True,
                write_enabled=team_write_enabled,
                max_workers=4,
                model_response_timeout=getattr(runtime_env, "team_model_response_timeout", 300.0),
                model_call_timeout=getattr(runtime_env, "team_model_call_timeout", 600.0),
                worktree_manager=worktrees,
                lead_runner=lead_runner if callable(lead_runner) else None,
                lead_activity_provider=getattr(scheduler, "team_lead_activities", None),
                team_lead_control=getattr(scheduler, "control_team_lead", None),
                validation_permission_check=getattr(scheduler, "authorize_team_validation", None),
            )

    from codeagent.web.timed_scheduler import TimedScheduler
    from codeagent.web.schedule_api import schedule_router
    timed_scheduler = TimedScheduler(repo, scheduler, workspace_catalog)

    @asynccontextmanager
    async def lifespan(application: Any) -> AsyncIterator[None]:
        application.state.repository = repo
        application.state.scheduler = scheduler
        application.state.workspace = workspace_path
        application.state.environment = runtime_env
        application.state.team_supervisor = team_supervisor
        application.state.team_worktrees = worktrees
        scheduler.start()
        recover_plans = getattr(scheduler, 'recover_plan_launches', None)
        if callable(recover_plans):
            recover_plans()
        if team_supervisor is not None:
            team_supervisor.start()
        timed_scheduler.start()
        try:
            await full_workbench.start_on_wifi()
            yield
        finally:
            await full_workbench.stop()
            mobile_link.pairing.close()
            timed_scheduler.stop()
            try:
                if team_supervisor is not None:
                    team_supervisor.stop()
            finally:
                try:
                    scheduler.stop()
                finally:
                    if owns_repository:
                        repo.close()

    app = FastAPI(
        title="CodeWeft Coding Workbench",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )
    # State is also populated immediately for ASGI users that do not run
    # lifespan (useful for introspection); execution still starts in lifespan.
    app.state.repository = repo
    app.state.scheduler = scheduler
    app.state.timed_scheduler = timed_scheduler
    from codeagent.web.mobile_link import MobileLink, mobile_router
    from codeagent.web.mobile_workbench import FullWorkbench, workbench_router
    mobile_link = MobileLink(repo, scheduler, workspace_catalog, pairing_dir=data_paths.root / "mobile-link")
    full_workbench = FullWorkbench(mobile_link, app, data_paths.root, session_token)
    mobile_link.workbench = full_workbench
    app.include_router(mobile_router(mobile_link))
    app.include_router(workbench_router(full_workbench))
    app.include_router(schedule_router(repo, workspace_catalog))
    app.state.workspace = workspace_path
    app.state.environment = runtime_env
    app.state.team_supervisor = team_supervisor
    app.state.team_worktrees = worktrees

    from codeagent.model_settings import (
        apply_settings, discover_models, public_settings, read_settings,
        resolve_keys, write_settings, SettingsConflict,
    )
    from codeagent.config import EnvironmentConfig
    saved_models = read_settings(data_paths.root) if isinstance(runtime_env, EnvironmentConfig) else None
    settings_revision = saved_models["revision"] if saved_models else "environment"
    settings_lock = threading.RLock()

    def require_settings_environment():
        from codeagent.config import EnvironmentConfig
        if not isinstance(runtime_env, EnvironmentConfig):
            raise HTTPException(status_code=503, detail="当前运行时未开放模型设置。")

    @app.get("/api/settings/models")
    def get_model_settings():
        require_settings_environment()
        with settings_lock:
            return public_settings(runtime_env, settings_revision)

    @app.put("/api/settings/models")
    def save_model_settings(body: SaveModelSettingsRequest):
        nonlocal runtime_env, settings_revision
        require_settings_environment()
        guard = getattr(scheduler, "model_settings_guard", None)
        if not callable(guard):
            raise HTTPException(status_code=503, detail="当前调度器不支持在线更新模型配置。")
        with settings_lock, guard():
            if body.revision != settings_revision:
                raise HTTPException(status_code=409, detail="配置已更新，请重新读取后再保存。")
            services = resolve_keys(body.services.model_dump(), runtime_env)
            candidate = apply_settings(runtime_env, services)
            try:
                revision = write_settings(data_paths.root, services, expected_revision=settings_revision)
            except SettingsConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except OSError as exc:
                raise HTTPException(status_code=503, detail="模型配置写入失败，请检查数据目录权限。") from exc
            scheduler.agent_factory.env = candidate
            runtime_env = candidate
            settings_revision = revision
            app.state.environment = candidate
            return public_settings(candidate, revision)

    @app.post("/api/settings/models/discover")
    def list_service_models(body: DiscoverModelsRequest):
        require_settings_environment()
        with settings_lock:
            if body.revision != settings_revision:
                raise HTTPException(status_code=409, detail="配置已更新，请重新读取后再测试连接。")
            service = resolve_keys({body.service: body.services.model_dump()[body.service]}, runtime_env)[body.service]
        protocol = service.get("protocol", "openai_chat")
        models = discover_models(service, protocol=protocol)
        return {"models": models, "message": "连接成功，已获取模型列表。" if models else "连接成功，但服务未返回可选模型，请手动填写。"}

    @app.post("/api/settings/models/test")
    def test_service_model(body: DiscoverModelsRequest):
        from codeagent.model_probe import probe_model
        require_settings_environment()
        with settings_lock:
            if body.revision != settings_revision:
                raise HTTPException(status_code=409, detail="配置已更新，请重新读取后再测试连接。")
            service = resolve_keys({body.service: body.services.model_dump()[body.service]}, runtime_env)[body.service]
        return probe_model(body.service, service)

    @app.middleware("http")
    async def local_security(request: Request, call_next: Any) -> Response:
        host = (request.url.hostname or "").casefold()
        if host not in _LOOPBACK_HOSTS:
            response: Response = JSONResponse(
                {"detail": "CodeWeft Web only accepts loopback hosts."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        elif not _origin_is_allowed(request.headers.get("origin")):
            response = JSONResponse(
                {"detail": "Cross-origin requests are not allowed."},
                status_code=status.HTTP_403_FORBIDDEN,
            )
        elif (
            request.url.path.startswith("/api/")
            and request.method.upper() == "GET"
            and request.cookies.get(_SESSION_COOKIE) not in {None, session_token}
        ):
            response = JSONResponse(
                {"detail": "Invalid local session cookie."},
                status_code=status.HTTP_403_FORBIDDEN,
            )
        elif (
            request.url.path.startswith("/api/")
            and request.method.upper() in _UNSAFE_METHODS
            and request.cookies.get(_SESSION_COOKIE) != session_token
        ):
            response = JSONResponse(
                {"detail": "Missing or invalid local session cookie."},
                status_code=status.HTTP_403_FORBIDDEN,
            )
        elif (
            request.url.path.startswith("/api/")
            and request.method.upper() in _UNSAFE_METHODS
            and not _is_json_request(request)
        ):
            response = JSONResponse(
                {"detail": "Mutation endpoints require application/json."},
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            )
        else:
            response = await call_next(request)

        if request.cookies.get(_SESSION_COOKIE) != session_token:
            response.set_cookie(
                _SESSION_COOKIE,
                session_token,
                httponly=True,
                samesite="strict",
                secure=False,
                path="/",
            )
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
        return response

    @app.exception_handler(RecordNotFoundError)
    async def not_found_handler(_request: Request, exc: RecordNotFoundError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=status.HTTP_404_NOT_FOUND)

    @app.exception_handler(StorageConflictError)
    @app.exception_handler(InvalidStateTransitionError)
    @app.exception_handler(WorktreeError)
    async def conflict_handler(_request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=status.HTTP_409_CONFLICT)

    @app.exception_handler(ValueError)
    async def validation_handler(_request: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse(
            {"detail": str(exc)},
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )

    @app.exception_handler(RuntimeError)
    async def runtime_handler(_request: Request, exc: RuntimeError) -> JSONResponse:
        return JSONResponse(
            {"detail": str(exc)},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    @app.get("/api/health", response_model=HealthResponse)
    @app.get("/healthz", response_model=HealthResponse, include_in_schema=False)
    def health() -> HealthResponse:
        if not repo.health_check():
            raise HTTPException(status_code=503, detail="Database health check failed.")
        return HealthResponse()

    @app.get("/api/conversations", response_model=list[ConversationResponse])
    def list_conversations(
        archived: bool = Query(default=False),
        archived_only: bool = Query(default=False),
        search: str | None = Query(default=None, max_length=200),
        limit: int = Query(default=100, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
    ) -> list[ConversationResponse]:
        records = repo.list_conversations(
            include_archived=archived,
            archived_only=archived_only,
            query=search,
            limit=limit,
            offset=offset,
        )
        return [_conversation_response(repo, record) for record in records]

    @app.post(
        "/api/conversations",
        response_model=ConversationResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def create_conversation(body: CreateConversationRequest) -> ConversationResponse:
        selected_workspace = workspace_catalog.resolve(
            body.workspace or workspace_path
        )
        record = repo.create_conversation(
            title=body.title.strip(),
            workspace=str(selected_workspace),
        )
        return _conversation_response(repo, record)

    @app.get("/api/workspaces", response_model=WorkspaceListingResponse)
    def list_workspaces(
        path: str | None = Query(default=None, max_length=4096),
        query: str | None = Query(default=None, max_length=4096),
    ) -> WorkspaceListingResponse:
        listing = workspace_catalog.list(path, query=query)
        return WorkspaceListingResponse(
            current=listing.current,
            parent=listing.parent,
            roots=list(listing.roots),
            entries=[entry.to_dict() for entry in listing.entries],
        )

    def mcp_view(selected, config_path, *, restart_required=False):
        read_states = getattr(scheduler, 'mcp_states', None)
        states = read_states(str(selected)) if callable(read_states) else {}
        return _mcp_config_response(selected, config_path, restart_required=restart_required,
                                    trust=mcp_trust, states=states)

    @app.get("/api/mcp/servers", response_model=McpConfigResponse)
    def list_mcp_servers(
        workspace: str = Query(max_length=4096),
    ) -> McpConfigResponse:
        selected = workspace_catalog.resolve(workspace)
        config_path = _mcp_config_path(runtime_env, selected)
        return mcp_view(selected, config_path)

    @app.post(
        "/api/mcp/servers",
        response_model=McpConfigResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def save_mcp_server_config(body: SaveMcpServerRequest) -> McpConfigResponse:
        selected = workspace_catalog.resolve(body.workspace)
        config_path = _mcp_config_path(runtime_env, selected)
        if body.transport == "stdio":
            if not body.command.strip():
                raise ValueError("Local MCP servers require a command")
            server = {
                "type": "stdio",
                "command": body.command.strip(),
                "args": body.args,
                "env": body.env,
            }
            if body.cwd:
                server["cwd"] = body.cwd
        else:
            if not body.url.startswith(("http://", "https://")):
                raise ValueError("Remote MCP server URL must start with http:// or https://")
            server = {
                "type": "http",
                "url": body.url,
                "headers": body.headers,
            }
        server.update(startup_timeout=body.startup_timeout, call_timeout=body.call_timeout)
        with mcp_config_lock:
            if body.fingerprint:
                current_mcp_server(selected, body.name, body.fingerprint)
            existing = load_mcp_document(config_path).get('mcpServers', {}).get(body.name, {})
            existing = existing if isinstance(existing, dict) else {}
            for key in ('env', 'headers'):
                if key in server and server[key] is None:
                    server[key] = existing.get(key, {})
            server['lifecycle'] = body.lifecycle if body.lifecycle is not None else existing.get('lifecycle', 'shared')
            parse_mcp_server(body.name, server, config_path)
            mcp_trust.revoke(selected, body.name)
            save_mcp_server(config_path, body.name, server)
            reloaded = _reload_mcp_runtime(scheduler, selected)
        return mcp_view(
            selected,
            config_path,
            restart_required=not reloaded,
        )

    @app.delete(
        "/api/mcp/servers/{server_name}",
        response_model=McpConfigResponse,
    )
    def remove_mcp_server(
        server_name: str,
        workspace: str = Query(max_length=4096),
    ) -> McpConfigResponse:
        selected = workspace_catalog.resolve(workspace)
        config_path = _mcp_config_path(runtime_env, selected)
        with mcp_config_lock:
            if not delete_mcp_server(config_path, server_name):
                raise RecordNotFoundError(f"MCP server not found: {server_name}")
            mcp_trust.revoke(selected, server_name)
            reloaded = _reload_mcp_runtime(scheduler, selected)
        return mcp_view(
            selected,
            config_path,
            restart_required=not reloaded,
        )

    def current_mcp_server(selected, name, fingerprint):
        config_path = _mcp_config_path(runtime_env, selected)
        server = next((item for item in load_mcp_servers(config_path) if item.name == name), None)
        if server is None:
            raise RecordNotFoundError(f'MCP server not found: {name}')
        if server.config_error:
            raise ValueError(server.config_error)
        if server_fingerprint(server) != fingerprint:
            raise HTTPException(status_code=409, detail='MCP 配置已变化，请刷新并重新确认。')
        return config_path, server

    @app.post('/api/mcp/servers/{server_name}/trust', response_model=McpConfigResponse)
    def trust_mcp_server(server_name: str, body: McpServerActionRequest):
        selected = workspace_catalog.resolve(body.workspace)
        with mcp_config_lock:
            config_path, server = current_mcp_server(selected, server_name, body.fingerprint)
            if body.approved:
                mcp_trust.approve(selected, server)
            else:
                mcp_trust.revoke(selected, server_name)
            reloaded = _reload_mcp_runtime(scheduler, selected)
        return mcp_view(selected, config_path, restart_required=not reloaded)

    @app.post('/api/mcp/servers/{server_name}/connect', response_model=McpConfigResponse)
    def connect_mcp_server(server_name: str, body: McpServerActionRequest):
        selected = workspace_catalog.resolve(body.workspace)
        with mcp_config_lock:
            config_path, server = current_mcp_server(selected, server_name, body.fingerprint)
            if not mcp_trust.is_trusted(selected, server):
                raise HTTPException(status_code=403, detail='请先确认并信任此服务配置。')
        connect = getattr(scheduler, 'connect_mcp', None)
        if not callable(connect):
            raise HTTPException(status_code=503, detail='当前运行时不支持连接 MCP 服务。')
        connect(str(selected), server_name)
        return mcp_view(selected, config_path)

    @app.get(
        "/api/conversations/{conversation_id}",
        response_model=ConversationResponse,
    )
    def get_conversation(conversation_id: str) -> ConversationResponse:
        record = _require_conversation(repo, conversation_id)
        return _conversation_response(repo, record)

    @app.patch(
        "/api/conversations/{conversation_id}",
        response_model=ConversationResponse,
    )
    def update_conversation(
        conversation_id: str,
        body: UpdateConversationRequest,
    ) -> ConversationResponse:
        changes: dict[str, Any] = {}
        if "title" in body.model_fields_set and body.title is not None:
            changes["title"] = body.title.strip()
        if "archived" in body.model_fields_set and body.archived is not None:
            changes["archived"] = body.archived
        if body.approval_mode is not None:
            changes["approval_mode"] = body.approval_mode
        record = repo.update_conversation(conversation_id, **changes)
        return _conversation_response(repo, record)

    @app.delete(
        "/api/conversations/{conversation_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        response_class=Response,
    )
    def delete_conversation(conversation_id: str) -> Response:
        if not repo.delete_conversation(conversation_id):
            raise RecordNotFoundError(f"Conversation not found: {conversation_id}")
        close_browser = getattr(scheduler, 'close_browser_conversation', None)
        if callable(close_browser):
            close_browser(conversation_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.get('/api/conversations/{conversation_id}/browsers')
    def browser_states(conversation_id: str):
        _require_conversation(repo, conversation_id)
        states = getattr(scheduler, 'browser_states', None)
        return states(conversation_id) if callable(states) else []

    @app.post('/api/conversations/{conversation_id}/browsers/{session_id}/{action}')
    def browser_action(conversation_id: str, session_id: str, action: str):
        _require_conversation(repo, conversation_id)
        if action not in {'takeover', 'handback', 'close'}:
            raise HTTPException(status_code=400, detail='Unknown browser action')
        control = getattr(scheduler, 'browser_action', None)
        if not callable(control):
            raise HTTPException(status_code=409, detail='当前运行环境不支持浏览器接管。')
        return control(conversation_id, session_id, action)

    @app.get(
        "/api/conversations/{conversation_id}/messages",
        response_model=list[MessageResponse],
    )
    def list_messages(conversation_id: str) -> list[MessageResponse]:
        _require_conversation(repo, conversation_id)
        return [_message_response(item) for item in repo.list_messages(conversation_id)]

    @app.post("/api/conversations/{conversation_id}/fork", status_code=status.HTTP_201_CREATED)
    def fork_conversation(conversation_id: str, body: ForkConversationRequest) -> dict[str, Any]:
        record, retry = repo.fork_conversation(conversation_id, body.message_id, regenerate=body.regenerate)
        return {"conversation": _conversation_response(repo, record), "retry": retry}

    @app.get("/api/conversations/{conversation_id}/todos")
    def list_personal_todos(conversation_id: str) -> list[dict[str, Any]]:
        _require_conversation(repo, conversation_id)
        return repo.list_personal_todos(conversation_id)

    @app.get("/api/conversations/{conversation_id}/collaborations")
    def collaboration_statuses(conversation_id: str) -> list[dict[str, Any]]:
        from codeagent.multiagent.executions import ExecutionRepository
        from codeagent.events.redaction import redact_event_payload
        conversation = _require_conversation(repo, conversation_id)
        executions = ExecutionRepository(repo)
        return [redact_event_payload('collaboration.snapshot', executions.public(value))
                for value in executions.list(conversation_id, conversation.workspace)]

    @app.get("/api/conversations/{conversation_id}/collaborations/{execution_id}/members/{task_id}")
    def collaboration_details(conversation_id: str, execution_id: str, task_id: str) -> dict[str, Any]:
        from codeagent.multiagent.executions import ExecutionRepository
        from codeagent.multiagent.presentation import enrich
        from codeagent.events.redaction import redact_structured_content
        conversation = _require_conversation(repo, conversation_id)
        value = ExecutionRepository(repo).get(execution_id, conversation=conversation_id, workspace=conversation.workspace)
        task = next((item for item in value['tasks'] if item['id'] == task_id), None)
        if task is None and task_id != '$result':
            raise RecordNotFoundError('Unknown execution task')
        return redact_structured_content(dict(id=execution_id, revision=value['revision'], task=task,
            record=enrich(value)['records'].get(task_id, {}),
            usage=ExecutionRepository(repo).usage(value, task_id if task else None),
            checks=[check for check in value.get('checks', []) if task_id == '$result' or check.get('task_id') == task_id]))

    def collaboration_resources(conversation_id: str, execution_id: str):
        from codeagent.multiagent.executions import ExecutionRepository
        from codeagent.multiagent.maintenance import ExecutionResources
        conversation = _require_conversation(repo, conversation_id)
        executions = ExecutionRepository(repo)
        executions.get(execution_id, conversation=conversation_id, workspace=conversation.workspace)
        return ExecutionResources(executions, data_paths.workspace_dir(conversation.workspace) / 'collaborations', execution_id)

    @app.get("/api/conversations/{conversation_id}/collaborations/{execution_id}/resources")
    def inspect_collaboration_resources(conversation_id: str, execution_id: str):
        return collaboration_resources(conversation_id, execution_id).inspect()

    @app.post("/api/conversations/{conversation_id}/collaborations/{execution_id}/resources/archive")
    def archive_collaboration_resources(conversation_id: str, execution_id: str,
                                       retention_days: int = Query(default=30, ge=0, le=36500)):
        return collaboration_resources(conversation_id, execution_id).archive(retention_days=retention_days)

    @app.get("/api/runs/{run_id}/activity")
    def run_activity(
        run_id: str,
        after: int = Query(default=0, ge=0),
        limit: int = Query(default=200, ge=1, le=500),
    ) -> dict[str, Any]:
        run = _require_run(repo, run_id)
        events = repo.list_events(run_id, after_seq=after, limit=limit + 1, activity_only=True)
        page = events[:limit]
        return {
            "run_id": run.id, "status": _visible_run_status(run),
            "events": [event.to_dict() for event in page],
            "next_after": page[-1].seq if len(events) > limit else None,
        }

    @app.get("/api/task-lists", response_model=list[TaskListResponse])
    def list_task_lists(
        workspace: str | None = Query(default=None, max_length=4096),
        archived: bool = Query(default=False),
    ) -> list[TaskListResponse]:
        selected = workspace_catalog.resolve(workspace or workspace_path)
        return [
            _task_list_response(item)
            for item in repo.list_task_lists(
                workspace=str(selected), include_archived=archived
            )
        ]

    @app.post(
        "/api/task-lists",
        response_model=TaskListResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def create_task_list(body: CreateTaskListRequest) -> TaskListResponse:
        selected = workspace_catalog.resolve(body.workspace or workspace_path)
        return _task_list_response(
            repo.create_task_list(
                workspace=str(selected),
                name=body.name,
                scope="workspace_shared",
            )
        )

    @app.get("/api/task-lists/{task_list_id}", response_model=TaskListResponse)
    def get_task_list(task_list_id: str) -> TaskListResponse:
        return _task_list_response(_require_task_list(repo, task_list_id))

    @app.patch("/api/task-lists/{task_list_id}", response_model=TaskListResponse)
    def update_task_list(
        task_list_id: str,
        body: UpdateTaskListRequest,
    ) -> TaskListResponse:
        changes: dict[str, Any] = {"expected_revision": body.expectedRevision}
        if "name" in body.model_fields_set:
            changes["name"] = body.name
        return _task_list_response(repo.update_task_list(task_list_id, **changes))

    @app.post(
        "/api/task-lists/{task_list_id}/promote",
        response_model=TaskListResponse,
    )
    def promote_task_list(task_list_id: str) -> TaskListResponse:
        return _task_list_response(repo.update_task_list(task_list_id, promote=True))

    @app.post(
        "/api/task-lists/{task_list_id}/archive",
        response_model=TaskListResponse,
    )
    def archive_task_list(task_list_id: str) -> TaskListResponse:
        return _task_list_response(repo.update_task_list(task_list_id, archived=True))

    @app.post(
        "/api/conversations/{conversation_id}/task-list",
        response_model=ConversationResponse,
    )
    def bind_task_list(
        conversation_id: str,
        body: BindTaskListRequest,
    ) -> ConversationResponse:
        record = repo.bind_conversation_task_list(conversation_id, body.taskListId)
        return _conversation_response(repo, record)

    @app.get(
        "/api/task-lists/{task_list_id}/tasks",
        response_model=list[TaskResourceResponse],
    )
    def list_tasks(
        task_list_id: str,
        task_status: str | None = Query(default=None, alias="status"),
        owner: str | None = Query(default=None, max_length=500),
    ) -> list[TaskResourceResponse]:
        _require_task_list(repo, task_list_id)
        return [
            _task_resource_response(item)
            for item in repo.list_task_resources(
                task_list_id, status=task_status, owner=owner
            )
        ]

    @app.post(
        "/api/task-lists/{task_list_id}/tasks",
        response_model=TaskResourceResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def create_task(
        task_list_id: str,
        body: CreateTaskRequest,
    ) -> TaskResourceResponse:
        _require_task_list(repo, task_list_id)
        return _task_resource_response(
            repo.create_task(
                task_list_id,
                subject=body.subject,
                description=body.description,
                active_form=body.activeForm,
                blocked_by=body.blockedBy,
                metadata=body.metadata,
            )
        )

    @app.get(
        "/api/task-lists/{task_list_id}/tasks/{task_id}",
        response_model=TaskResourceResponse,
    )
    def get_task(task_list_id: str, task_id: str) -> TaskResourceResponse:
        return _task_resource_response(repo.get_task_resource(task_list_id, task_id))

    @app.patch(
        "/api/task-lists/{task_list_id}/tasks/{task_id}",
        response_model=TaskResourceResponse,
    )
    def update_task(
        task_list_id: str,
        task_id: str,
        body: UpdateTaskRequest,
    ) -> TaskResourceResponse:
        aliases = {
            "activeForm": "active_form",
            "addBlocks": "add_blocks",
            "addBlockedBy": "add_blocked_by",
            "removeBlocks": "remove_blocks",
            "removeBlockedBy": "remove_blocked_by",
        }
        changes = {
            aliases.get(name, name): getattr(body, name)
            for name in body.model_fields_set
            if name != "expectedRevision"
        }
        return _task_resource_response(
            repo.update_task(
                task_list_id,
                task_id,
                changes=changes,
                expected_revision=body.expectedRevision,
                human_override=True,
            )
        )

    @app.get(
        "/api/task-lists/{task_list_id}/tasks/{task_id}/activity",
        response_model=list[TaskActivityResponse],
    )
    def list_task_activity(
        task_list_id: str,
        task_id: str,
    ) -> list[TaskActivityResponse]:
        repo.get_task_resource(task_list_id, task_id)
        return [
            _task_activity_response(item)
            for item in repo.list_task_activity(task_list_id, task_id=task_id)
        ]

    @app.get("/api/task-lists/{task_list_id}/events")
    async def stream_task_events(
        request: Request,
        task_list_id: str,
        after: int = Query(default=0, ge=0),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        _require_task_list(repo, task_list_id)
        cursor = max(after, _parse_event_sequence(last_event_id))

        async def generate() -> AsyncIterator[str]:
            nonlocal cursor
            while True:
                if await request.is_disconnected():
                    return
                events = await asyncio.to_thread(
                    repo.wait_for_task_activity,
                    task_list_id,
                    cursor,
                    _HEARTBEAT_SECONDS,
                )
                for event in events:
                    cursor = max(cursor, event.id)
                    yield _encode_sse(
                        event.id,
                        f"task.{event.event_type}",
                        _task_activity_response(event).model_dump(),
                    )
                if not events:
                    yield ": heartbeat\n\n"

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post(
        "/api/conversations/{conversation_id}/runs",
        response_model=CreateRunResponse,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def submit_run(
        conversation_id: str,
        body: CreateRunRequest,
    ) -> CreateRunResponse:
        _require_conversation(repo, conversation_id)
        content = body.content.strip()
        if retirement.HISTORY_ONLY and (
            body.useTeam or retirement.team_conversation(repo, conversation_id)
        ):
            raise StorageConflictError(retirement.NOTICE)
        if not content and not body.attachments:
            raise HTTPException(status_code=422, detail="Run content cannot be blank.")
        attachments = [item.model_dump() for item in body.attachments]
        if attachments:
            from codeagent.speech import validate_input
            if body.useTeam or repo.get_active_team_run_for_conversation(conversation_id):
                raise HTTPException(status_code=422, detail="附件目前支持普通会话；请使用普通会话处理后再交给 Team。")
            try:
                validate_input(content, attachments, runtime_env)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        if body.readOnly and (
            body.useTeam or repo.get_active_team_run_for_conversation(conversation_id)
        ):
            raise HTTPException(status_code=409, detail="只读权限下不能启动或接管正在运行的 Team。")
        if body.useTeam and not team_enabled:
            raise HTTPException(
                status_code=409,
                detail="Agent Team is disabled by the current Runtime configuration.",
            )
        if not team_enabled and repo.get_active_team_run_for_conversation(conversation_id):
            raise HTTPException(
                status_code=409,
                detail="Team 功能已关闭，此会话仍关联未结束的 Team。请新建普通会话；原 Team 记录和现场保持不变。",
            )
        options = {"use_team": body.useTeam}
        if attachments:
            options["attachments"] = attachments
        if body.reasoningEffort is not None:
            from codeagent.reasoning import environment_capabilities, validate_effort
            validate_effort(body.reasoningEffort, environment_capabilities(runtime_env))
            options["reasoning_effort"] = body.reasoningEffort
        search_config = getattr(runtime_env, "web_search_config", None)
        search_enabled = body.webSearch if body.webSearch is not None else bool(search_config and search_config.enabled)
        if search_enabled:
            if body.useTeam or repo.get_active_team_run_for_conversation(conversation_id):
                raise HTTPException(status_code=409, detail="联网搜索目前仅支持普通会话。")
            if not search_config or not search_config.available:
                raise HTTPException(status_code=422, detail="请先在服务端配置 TAVILY_API_KEY，再开启联网搜索。")
        if body.webSearch is not None or search_enabled:
            options["web_search_enabled"] = search_enabled
        if body.readOnly:
            options["read_only"] = True
        if body.planMode is not None:
            options['plan_mode'] = body.planMode
        if body.approvalMode is not None:
            options['approval_mode'] = body.approvalMode
        run = scheduler.submit(conversation_id, content, **options)
        return CreateRunResponse(
            run_id=run.id,
            status=_visible_run_status(run),
            queue_position=run.queue_position,
        )

    @app.get('/api/conversations/{conversation_id}/plans')
    def get_plans(conversation_id: str) -> dict[str, Any]:
        _require_conversation(repo, conversation_id)
        return {'state': repo.planning_state(conversation_id),
                'plans': repo.list_planning_revisions(conversation_id)}

    @app.post('/api/conversations/{conversation_id}/plans/{plan_id}/decision')
    def decide_plan(conversation_id: str, plan_id: str, body: PlanDecisionRequest) -> dict[str, Any]:
        _require_conversation(repo, conversation_id)
        plan = repo.get_planning_revision(plan_id)
        if plan['conversation_id'] != conversation_id:
            raise HTTPException(status_code=404, detail='Plan not found in this conversation')
        if retirement.HISTORY_ONLY and retirement.team_plan(repo, plan):
            raise StorageConflictError(retirement.NOTICE)
        if body.decision == 'approve' and plan['payload'].get('target') == 'team':
            _require_team_enabled(team_enabled, team_supervisor)
        return scheduler.decide_plan(plan_id, body.contentHash, body.decision)

    @app.post('/api/conversations/{conversation_id}/plans/exit')
    def exit_planning(conversation_id: str) -> dict[str, Any]:
        _require_conversation(repo, conversation_id)
        if retirement.HISTORY_ONLY and retirement.team_conversation(repo, conversation_id):
            raise StorageConflictError(retirement.NOTICE)
        return scheduler.exit_planning(conversation_id)

    @app.get("/api/runs/{run_id}", response_model=RunResponse)
    def get_run(run_id: str) -> RunResponse:
        return _run_response(repo, _require_run(repo, run_id))

    @app.post("/api/runs/{run_id}/cancel", response_model=RunResponse)
    def cancel_run(run_id: str) -> RunResponse:
        _require_run(repo, run_id)
        return _run_response(repo, scheduler.cancel(run_id))

    @app.get("/api/runs/{run_id}/subagents")
    def list_subagents(run_id: str):
        _require_run(repo, run_id)
        return repo.list_subagent_runs(run_id)

    @app.get("/api/runs/{run_id}/subagents/{subagent_id}/result")
    def subagent_result(run_id: str, subagent_id: str, offset: int = 1, limit: int = 200):
        record = repo.get_subagent_run(run_id, subagent_id)
        if record.get("output_handle"):
            from codeagent.tools.runtime_data import LoadToolOutputTool
            handle = Path(record["output_handle"])
            record["output"] = str(LoadToolOutputTool(handle.parent).run(str(handle), offset=offset, limit=limit))
        return record

    @app.post("/api/runs/{run_id}/subagents/{subagent_id}/cancel")
    def cancel_subagent(run_id: str, subagent_id: str):
        return scheduler.cancel_subagent(run_id, subagent_id)

    @app.get("/api/runs/{run_id}/questions", response_model=list[UserQuestionResponse])
    def list_questions(run_id: str):
        return repo.list_user_questions(run_id)

    @app.post("/api/runs/{run_id}/questions/{question_id}/answer", response_model=UserQuestionResponse)
    def answer_question(run_id: str, question_id: str, body: AnswerQuestionRequest):
        return repo.answer_user_question(run_id, question_id, body.answer)

    @app.get("/api/conversations/{conversation_id}/approvals", response_model=list[ApprovalResponse])
    def pending_approvals(conversation_id: str, include_resolved: bool = False) -> list[ApprovalResponse]:
        _require_conversation(repo, conversation_id)
        pending = scheduler.list_pending_approvals(conversation_id)
        if not include_resolved:
            return [_approval_response(item) for item in pending]
        # Keep every live request visible, plus the most recent durable decisions.
        recent = repo.list_approvals(conversation_id=conversation_id, recent_first=True)
        records = {item.id: item for item in [*recent, *pending]}
        return [_approval_response(item) for item in sorted(records.values(), key=lambda item: (item.created_at, item.id))]

    @app.post(
        "/api/runs/{run_id}/approvals/{approval_id}",
        response_model=ApprovalResponse,
    )
    def decide_approval(
        run_id: str,
        approval_id: str,
        body: ApprovalDecisionRequest,
    ) -> ApprovalResponse:
        approval = repo.get_approval(approval_id)
        if approval is None or approval.run_id != run_id:
            raise RecordNotFoundError(f"Approval not found: {approval_id}")
        resolved = scheduler.resolve_approval(run_id, approval_id, body.decision)
        return _approval_response(resolved)

    @app.get("/api/runs/{run_id}/events")
    async def stream_events(
        request: Request,
        run_id: str,
        after: int = Query(default=0, ge=0),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        _require_run(repo, run_id)
        cursor = max(after, _parse_event_sequence(last_event_id))

        async def generate() -> AsyncIterator[str]:
            nonlocal cursor
            while True:
                if await request.is_disconnected():
                    return
                events = await asyncio.to_thread(
                    repo.list_events,
                    run_id,
                    after_seq=cursor,
                    limit=500,
                )
                if not events:
                    current = repo.get_run(run_id)
                    pending = getattr(scheduler, "is_run_pending", lambda _run_id: False)(run_id)
                    if current is None or (current.status in TERMINAL_RUN_STATUSES and not pending):
                        # Status can be committed before the final event. Once the
                        # worker has released the Run, take one final durable read.
                        events = await asyncio.to_thread(repo.list_events, run_id, after_seq=cursor, limit=500)
                        if not events:
                            payload = {"run_id": run_id, "last_seq": cursor, "status": current.status if current else "interrupted"}
                            yield f"event: stream.end\ndata: {json.dumps(payload)}\n\n"
                            return
                    else:
                        events = await asyncio.to_thread(
                            repo.wait_for_events,
                            run_id,
                            cursor,
                            0.1 if current.status in TERMINAL_RUN_STATUSES else _HEARTBEAT_SECONDS,
                        )
                for event in events:
                    cursor = max(cursor, event.seq)
                    yield _encode_sse(event.seq, event.type, event.to_dict())

                if not events:
                    yield ": heartbeat\n\n"

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/runtime-config", response_model=RuntimeConfigResponse)
    def runtime_config() -> RuntimeConfigResponse:
        from codeagent.reasoning import environment_capabilities
        return RuntimeConfigResponse(
            model_services={
                "chat": {"protocol": getattr(runtime_env, "model_protocol", "anthropic"), "model": getattr(runtime_env, "model_id", None)},
                "speech": {"enabled": bool(getattr(getattr(runtime_env, "speech_config", None), "enabled", False)),
                           "model": getattr(getattr(runtime_env, "speech_config", None), "model", None)},
                "embedding": {"enabled": bool(getattr(getattr(runtime_env, "embedding_config", None), "enabled", False)),
                              "model": getattr(getattr(runtime_env, "embedding_config", None), "model", None)},
            },
            model=_config_value(runtime_env, "model_id", "model"),
            workspace=str(workspace_path),
            max_tokens=_optional_int(_config_value(runtime_env, "max_tokens")),
            max_iterations=MAX_EXECUTION_ROUNDS,
            planning_backend="todo",
            reasoning_effort=getattr(runtime_env, "reasoning_effort", "default"),
            reasoning=environment_capabilities(runtime_env),
            features={
                "sse": True,
                "approvals": True,
                "cancellation": True,
                "persistence": True,
                "debug_metadata": True,
                "workspace_browser": True,
                "tasks": True,
                "mcp_config": True,
                "web_search": bool(getattr(getattr(runtime_env, "web_search_config", None), "available", False)),
                "web_search_default": bool(getattr(getattr(runtime_env, "web_search_config", None), "enabled", False)),
                "agent_team": team_enabled,
                "agent_team_write": team_write_enabled,
                "agent_team_history": retirement.HISTORY_ONLY and bool(repo.list_team_runs()),
            },
        )

    @app.post("/api/teams", status_code=status.HTTP_201_CREATED)
    def create_team(body: CreateTeamRunRequest) -> dict[str, Any]:
        _require_team_enabled(team_enabled, team_supervisor)
        run = _require_run(repo, body.rootRunId)
        conversation = _require_conversation(repo, run.conversation_id)
        task_list = _require_task_list(repo, body.taskListId)
        if task_list.workspace != conversation.workspace:
            raise StorageConflictError(
                "Team Task list and root conversation must use the same workspace"
            )
        repo.validate_team_plan_tasks(
            task_list.id, body.plan, require_validation_commands=body.integrationMode == "managed",
        )
        manager = worktrees.for_workspace(conversation.workspace)
        inspection = manager.inspect_baseline(body.baseCommit)
        snapshot = manager.snapshot_local(body.baseCommit) if body.integrationMode == "managed" else None
        base_commit = snapshot["commit"] if snapshot else inspection.base_commit
        if inspection.source_dirty and not body.allowDirty and body.integrationMode == "manual":
            raise StorageConflictError(
                "Source workspace has uncommitted changes. Confirm allowDirty=true "
                "after reviewing that those changes will not enter Team Worktrees."
            )
        with memory_access.creating_team(conversation.workspace):
            team = repo.create_team_run(
                conversation_id=conversation.id,
                root_run_id=run.id,
                task_list_id=task_list.id,
                base_commit=base_commit,
                integration_mode=body.integrationMode,
                max_teammates=body.maxTeammates,
                token_budget=body.tokenBudget,
                model_call_budget=body.modelCallBudget,
                deadline_at=body.deadlineAt,
                metadata={
                    "manual_integration_only": body.integrationMode == "manual",
                    "source_dirty_at_creation": inspection.source_dirty,
                    **(snapshot or {}),
                },
            )
        plan_payload = dict(body.plan)
        plan_payload["base_commit"] = base_commit
        plan_payload["integration_mode"] = body.integrationMode
        plan_payload["teammate_count"] = body.teammateCount
        plan = repo.create_team_plan_revision(
            team.id,
            plan=plan_payload,
            created_by=team.lead_agent_id,
            command_id=f"api-create-team-plan:{team.id}:1",
        )
        repo.submit_team_plan_revision(
            team.id,
            plan.revision,
            command_id=f"api-submit-team-plan:{team.id}:1",
        )
        manager.confirm_baseline(
            team.id,
            confirmed_by="user" if inspection.source_dirty else "runtime",
            allow_dirty=body.allowDirty,
            command_id=f"api-confirm-team-base:{team.id}",
        )
        return _team_snapshot(
            repo,
            team.id,
            allow_code=team_write_enabled,
        )

    @app.get("/api/teams")
    def list_teams(
        conversation_id: str | None = Query(default=None, max_length=200),
    ) -> list[dict[str, Any]]:
        teams = repo.list_team_runs()
        if conversation_id is not None:
            teams = [item for item in teams if item.conversation_id == conversation_id]
        return [
            _team_snapshot(repo, item.id, allow_code=team_write_enabled)
            for item in teams
        ]

    @app.get("/api/teams/{team_run_id}")
    def get_team(team_run_id: str) -> dict[str, Any]:
        return _team_snapshot(repo, team_run_id, allow_code=team_write_enabled)

    @app.get("/api/teams/{team_run_id}/changes")
    def get_team_changes(
        team_run_id: str,
        after: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=200),
        table: str | None = Query(default=None, max_length=80),
    ) -> dict[str, Any]:
        return repo.list_team_changes(team_run_id, after=after, limit=limit, table=table)

    @app.get("/api/teams/{team_run_id}/changes/{sequence}")
    def get_team_change(team_run_id: str, sequence: int) -> dict[str, Any]:
        page = repo.list_team_changes(team_run_id, seq=sequence)
        if not page["items"]:
            raise RecordNotFoundError("Change not found in this Team")
        return page["items"][0]

    @app.post("/api/teams/{team_run_id}/plans", status_code=status.HTTP_201_CREATED)
    def create_team_plan_revision(
        team_run_id: str,
        body: CreateTeamPlanRevisionRequest,
    ) -> dict[str, Any]:
        _require_team_enabled(team_enabled, team_supervisor)
        team = repo.get_team_run(team_run_id)
        if team is None:
            raise RecordNotFoundError(f"TeamRun not found: {team_run_id}")
        plan_payload = dict(body.plan)
        plan_payload["kernel_version"] = team.metadata.get("kernel_version", 1)
        repo.validate_team_plan_tasks(
            team.task_list_id, plan_payload, require_validation_commands=team.integration_mode == "managed",
        )
        plan_payload["base_commit"] = team.base_commit
        plan_payload["integration_mode"] = team.integration_mode
        revisions = repo.list_team_plan_revisions(team_run_id)
        if revisions:
            plan_payload["teammate_count"] = revisions[-1].plan.get(
                "teammate_count", team.max_teammates
            )
        plan = repo.create_team_plan_revision(
            team_run_id,
            plan=plan_payload,
            created_by=team.lead_agent_id,
            command_id=body.commandId,
        )
        plan = repo.submit_team_plan_revision(
            team_run_id,
            plan.revision,
            command_id=f"submit:{body.commandId}",
        )
        return {
            "plan": plan.to_dict(),
            "team": _team_snapshot(
                repo, team_run_id, allow_code=team_write_enabled
            ),
        }

    @app.post("/api/teams/{team_run_id}/plans/{revision}/decision")
    def decide_team_plan(
        team_run_id: str,
        revision: int,
        body: TeamDecisionRequest,
    ) -> dict[str, Any]:
        _require_team_enabled(team_enabled, team_supervisor)
        revision_record = repo.get_team_plan_revision(team_run_id, revision)
        if revision_record.plan.get('preview_plan_id'):
            raise HTTPException(status_code=409, detail='请在方案预览中决定此方案，避免重复审批或批准过期版本。')
        if body.decision == "approve":
            worktrees.ensure_baseline_ready(team_run_id)
        # Revision publication and Git integration share the same workspace lock.
        from codeagent.worktrees.snapshots import exclusive_file
        manager = worktrees.for_team(team_run_id) if hasattr(worktrees, "for_team") else worktrees
        with exclusive_file(manager.managed_root / team_run_id / "integration.lock"):
            repo.decide_team_plan_revision(
                team_run_id, revision, decision=body.decision, decided_by="user",
                reason=body.reason, command_id=body.commandId,
            )
        return _team_snapshot(repo, team_run_id, allow_code=team_write_enabled)

    @app.post("/api/teams/{team_run_id}/attempts/{attempt_id}/plan-decision")
    def decide_attempt_plan(
        team_run_id: str,
        attempt_id: str,
        body: AttemptPlanDecisionRequest,
    ) -> dict[str, Any]:
        _require_team_enabled(team_enabled, team_supervisor)
        raise HTTPException(
            status_code=409,
            detail=(
                "Attempt Plans are decided by the Root/Lead. Send guidance in the "
                "conversation or wait for the Lead Session."
            ),
        )

    @app.post("/api/teams/{team_run_id}/attempts/{attempt_id}/resume")
    def resume_team_attempt(
        team_run_id: str,
        attempt_id: str,
        body: AttemptResumeRequest,
    ) -> dict[str, Any]:
        _require_team_enabled(team_enabled, team_supervisor)
        attempt = repo.get_task_attempt(attempt_id)
        if attempt.team_run_id != team_run_id:
            raise RecordNotFoundError(
                f"Attempt not found in TeamRun: {attempt_id}"
            )
        assert team_supervisor is not None
        team_supervisor.resume_attempt(
            attempt_id,
            resumed_by="user",
            reason=body.reason,
            command_id=body.commandId,
            acknowledge_unknown_result=body.acknowledgeUnknownResult,
        )
        return _team_snapshot(repo, team_run_id, allow_code=team_write_enabled)

    @app.post("/api/teams/{team_run_id}/candidates/{candidate_id}/review")
    def review_candidate(
        team_run_id: str,
        candidate_id: str,
        body: CandidateReviewRequest,
    ) -> dict[str, Any]:
        _require_team_enabled(team_enabled, team_supervisor)
        raise HTTPException(
            status_code=409,
            detail=(
                "Candidate semantic review is performed by the Root/Lead. Only a "
                "separate policy-required user approval is accepted here."
            ),
        )

    @app.post("/api/teams/{team_run_id}/candidates/{candidate_id}/approval")
    def approve_high_risk_candidate(
        team_run_id: str,
        candidate_id: str,
        body: CandidateUserApprovalRequest,
    ) -> dict[str, Any]:
        _require_team_enabled(team_enabled, team_supervisor)
        candidate = repo.get_candidate(candidate_id)
        if candidate.team_run_id != team_run_id:
            raise RecordNotFoundError(
                f"Candidate not found in TeamRun: {candidate_id}"
            )
        decided = repo.decide_candidate_user_approval(
            candidate_id,
            decision=body.decision,
            decided_by="user",
            reason=body.reason,
            command_id=body.commandId,
        )
        return {
            "candidate": decided.to_dict(),
            "team": _team_snapshot(
                repo, team_run_id, allow_code=team_write_enabled
            ),
        }

    @app.post("/api/teams/{team_run_id}/pause")
    def pause_team(team_run_id: str, body: TeamCancelRequest) -> dict[str, Any]:
        _require_team_enabled(team_enabled, team_supervisor)
        team_supervisor.pause_team(team_run_id, reason=body.reason, command_id=body.commandId)
        return _team_snapshot(repo, team_run_id, allow_code=team_write_enabled)

    @app.post("/api/teams/{team_run_id}/resume")
    def resume_team(team_run_id: str, body: TeamCancelRequest) -> dict[str, Any]:
        _require_team_enabled(team_enabled, team_supervisor)
        team_supervisor.resume_team(team_run_id, reason=body.reason, command_id=body.commandId)
        return _team_snapshot(repo, team_run_id, allow_code=team_write_enabled)

    @app.post("/api/teams/{team_run_id}/cancel")
    def cancel_team(
        team_run_id: str,
        body: TeamCancelRequest,
    ) -> dict[str, Any]:
        _require_team_enabled(team_enabled, team_supervisor)
        team_supervisor.cancel_team(team_run_id, reason=body.reason, command_id=body.commandId)
        return _team_snapshot(repo, team_run_id, allow_code=team_write_enabled)

    @app.post("/api/teams/{team_run_id}/manual-integration")
    def verify_manual_integration(
        team_run_id: str,
        body: ManualIntegrationRequest,
    ) -> dict[str, Any]:
        _require_team_enabled(team_enabled, team_supervisor)
        team = repo.get_team_run(team_run_id)
        if team is None:
            raise RecordNotFoundError("TeamRun not found")
        if team.integration_mode == "managed":
            raise StorageConflictError("Managed Teams use verified local delivery, not manual integration checks")
        check = ManualIntegrationVerifier(repo).verify(
            team_run_id,
            target_ref=body.targetRef,
            verified_by="user",
            command_id=body.commandId,
        )
        return {
            "check": check,
            "team": _team_snapshot(
                repo, team_run_id, allow_code=team_write_enabled
            ),
        }

    @app.get("/api/teams/{team_run_id}/integration-diff")
    def team_integration_diff(team_run_id: str):
        team = repo.get_team_run(team_run_id)
        if team is None:
            raise RecordNotFoundError("TeamRun not found")
        if team.integration_mode != "managed":
            raise StorageConflictError("This Team uses manual integration")
        from codeagent.worktrees.snapshots import LocalGit
        manager = worktrees.for_team(team_run_id)
        diff = LocalGit(manager.source_workspace, manager.managed_root).run(
            "diff", "--no-ext-diff", "--no-textconv", team.base_commit, team.integration_head, "--").stdout
        return {"integration_head": team.integration_head, "diff": diff[:2_000_000].decode("utf-8", "replace"),
                "truncated": len(diff) > 2_000_000}

    @app.post("/api/teams/{team_run_id}/integrations/{integration_id}/resolve")
    def resolve_team_integration(team_run_id: str, integration_id: str, body: IntegrationResolutionRequest):
        _require_team_enabled(team_enabled, team_supervisor)
        if not team_write_enabled:
            raise StorageConflictError("Team writes are disabled")
        op = repo.get_team_integration(integration_id)
        if op["team_run_id"] != team_run_id:
            raise RecordNotFoundError("Integration not found in this Team")
        if body.action == "resume":
            if not body.acknowledgeUnknownResult:
                raise StorageConflictError("Inspect the retained delivery and acknowledge its unknown result before resuming")
            from codeagent.legacy.teams.managed_integration import IntegrationService
            IntegrationService(repo, worktrees).resume_delivery(team_run_id, integration_id, reason=body.reason)
        else:
            repo.retry_team_integration(integration_id, actor="user", reason=body.reason, repair=body.action == "repair")
        return _team_snapshot(repo, team_run_id, allow_code=team_write_enabled)

    @app.post("/api/teams/{team_run_id}/worktrees/{worktree_id}/disposition")
    def dispose_worktree(
        team_run_id: str,
        worktree_id: str,
        body: WorktreeDispositionRequest,
    ) -> dict[str, Any]:
        _require_team_enabled(team_enabled, team_supervisor)
        binding = repo.get_worktree_binding(worktree_id)
        if binding.team_run_id != team_run_id:
            raise RecordNotFoundError(
                f"Worktree not found in TeamRun: {worktree_id}"
            )
        if body.action == "cleanup":
            binding = worktrees.cleanup_retained(worktree_id)
        return binding.to_dict()

    @app.get("/api/teams/{team_run_id}/events")
    async def stream_team_events(
        request: Request,
        team_run_id: str,
        after: int = Query(default=0, ge=0),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        team = repo.get_team_run(team_run_id)
        if team is None:
            raise RecordNotFoundError(f"TeamRun not found: {team_run_id}")
        cursor = max(after, _parse_event_sequence(last_event_id))
        terminal = {
            "completed",
            "closed_with_unmerged_candidates",
            "failed",
            "cancelled",
        }

        async def generate() -> AsyncIterator[str]:
            nonlocal cursor
            while True:
                if await request.is_disconnected():
                    return
                events = await asyncio.to_thread(
                    repo.list_events, team.root_run_id, after_seq=cursor
                )
                if not events:
                    events = await asyncio.to_thread(
                        repo.wait_for_events,
                        team.root_run_id,
                        cursor,
                        _HEARTBEAT_SECONDS,
                    )
                for event in events:
                    cursor = max(cursor, event.seq)
                    if event.type.startswith("team.") or event.payload.get(
                        "team_run_id"
                    ) == team_run_id:
                        yield _encode_sse(event.seq, event.type, event.to_dict())
                current = repo.get_team_run(team_run_id)
                if current is None or current.state.value in terminal:
                    return
                if not events:
                    yield ": heartbeat\n\n"

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.api_route("/{asset_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def spa(asset_path: str) -> Response:
        if asset_path == "api" or asset_path.startswith("api/"):
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        if static_root is None:
            return JSONResponse(
                {
                    "detail": (
                        "Frontend build not found. Run `npm install` and "
                        "`npm run build` in web/."
                    )
                },
                status_code=503,
            )

        requested = (static_root / asset_path).resolve() if asset_path else static_root
        if _is_beneath(requested, static_root) and requested.is_file():
            return FileResponse(
                requested,
                headers={"Cache-Control": _asset_cache_control(requested)},
            )
        return FileResponse(
            static_root / "index.html",
            headers={"Cache-Control": "no-cache"},
        )

    return app


def _require_conversation(
    repository: SQLiteRepository,
    conversation_id: str,
) -> ConversationRecord:
    record = repository.get_conversation(conversation_id)
    if record is None:
        raise RecordNotFoundError(f"Conversation not found: {conversation_id}")
    return record


def _require_run(repository: SQLiteRepository, run_id: str) -> RunRecord:
    record = repository.get_run(run_id)
    if record is None:
        raise RecordNotFoundError(f"Run not found: {run_id}")
    return record


def _require_task_list(
    repository: SQLiteRepository,
    task_list_id: str,
) -> TaskListRecord:
    record = repository.get_task_list(task_list_id)
    if record is None:
        raise RecordNotFoundError(f"Task list not found: {task_list_id}")
    return record


def _require_team_enabled(enabled: bool, supervisor: Any | None) -> None:
    if retirement.HISTORY_ONLY:
        raise StorageConflictError(retirement.NOTICE)
    if not enabled:
        raise RuntimeError("Agent Team is disabled by TEAM_RUNTIME_ENABLED")
    if supervisor is None:
        raise RuntimeError("Agent Team supervisor is unavailable")


def _team_snapshot(
    repository: SQLiteRepository,
    team_run_id: str,
    *,
    allow_code: bool,
) -> dict[str, Any]:
    team = repository.get_team_run(team_run_id)
    if team is None:
        raise RecordNotFoundError(f"TeamRun not found: {team_run_id}")
    attempts = repository.list_task_attempts(team_run_id)
    candidates = repository.list_candidates(team_run_id)
    worktrees = repository.list_worktree_bindings(team_run_id)
    tasks = repository.list_task_resources(team.task_list_id)
    sessions = repository.list_agent_sessions(team_run_id)
    messages = repository.list_team_messages(team_run_id)
    usage = repository.aggregate_usage(
        team_run_id=team.id, include_breakdown=True
    )
    return {
        "history_only": retirement.HISTORY_ONLY,
        "team": team.to_dict(),
        "coordination_issues": repository.list_coordination_issues(team_run_id),
        "base_confirmation": repository.get_team_base_confirmation(team_run_id),
        "plans": [
            item.to_dict()
            for item in repository.list_team_plan_revisions(team_run_id)
        ],
        "agents": [item.to_dict() for item in repository.list_team_agents(team_run_id)],
        "sessions": [
            item.to_dict() for item in sessions
        ],
        "tasks": [item.to_dict(camel_case=True) for item in tasks],
        "scheduling": [
            item.to_dict()
            for item in repository.list_task_scheduling(
                team_run_id, allow_code=allow_code
            )
        ],
        "attempts": [item.to_dict() for item in attempts],
        "attempt_plans": [
            item.to_dict()
            for attempt in attempts
            for item in repository.list_attempt_plans(attempt.id)
        ],
        "worktrees": [item.to_dict() for item in worktrees],
        "recoveries": _team_recoveries(
            repository,
            attempts=attempts,
            sessions=sessions,
            worktrees=worktrees,
            messages=messages,
        ),
        "candidates": [item.to_dict() for item in candidates],
        "validation_runs": [
            item.to_dict()
            for candidate in candidates
            for item in repository.list_validation_runs(candidate.id)
        ],
        "messages": [
            item.to_dict() for item in messages
        ],
        "integration_checks": repository.list_manual_integration_checks(team_run_id),
        "integrations": [_integration_view(r) for r in repository.list_team_integrations(team_run_id)],
        "usage": usage,
        "manual_integration": {
            "required": team.integration_mode != "managed",
            "commands": [
                f"git cherry-pick -x {item.commit_hash}"
                for item in candidates
                if item.commit_hash and item.integrated_at is None and team.integration_mode != "managed"
            ],
            "automatic_merge": team.integration_mode == "managed",
        },
    }


def _integration_view(record):
    """Expose bounded failure evidence, including legacy journals, without writes."""
    from codeagent.runtime.validation import diagnose
    view = integration_summary(record)
    view["validations"] = [dict(v) for v in record.get("validations", [])]
    for validation in view["validations"]:
        if validation.get("status") == "passed":
            continue
        if not validation.get("output_excerpt"):
            try:
                path = Path(validation["output_ref"]).resolve()
                artifacts = Path(record["worktree_path"]).resolve().parent.parent / "artifacts"
                path.relative_to(artifacts)
                with path.open("rb") as stream:
                    stream.seek(0, 2)
                    stream.seek(max(0, stream.tell() - 12000))
                    validation["output_excerpt"] = stream.read().decode("utf-8", "replace")[-6000:]
            except (OSError, ValueError, KeyError):
                validation["output_excerpt"] = "日志暂时无法读取，工作现场仍保留。"
        validation.setdefault("diagnostic", diagnose(validation["status"], validation["output_excerpt"]))
        if not view["result"].get("diagnostic"):
            view["result"]["diagnostic"] = validation["diagnostic"]
    return view


def _team_recoveries(
    repository: SQLiteRepository,
    *,
    attempts: list[Any],
    sessions: list[Any],
    worktrees: list[Any],
    messages: list[Any],
) -> list[dict[str, Any]]:
    """Build the current recovery UI from durable runtime records."""

    session_by_id = {item.id: item for item in sessions}
    worktree_by_attempt = {item.attempt_id: item for item in worktrees}
    recoverable_reasons = {
        "model_response_timeout",
        "model_call_timeout",
        "scope_violation",
        "unknown_write_result",
        "protocol_incomplete",
        "agent_iteration_limit",
        "agent_runtime_failed",
        "agent_result_ready",
        "service_restart",
    }
    summaries = {
        "model_response_timeout": "模型长时间没有有效响应；worker退出后可检查并恢复",
        "model_call_timeout": "本轮模型调用达到总时限；未执行迟到的工具调用，可检查并恢复",
        "scope_violation": "Worktree现场需要处理后重新检查",
        "unknown_write_result": "写操作结果未知，禁止自动重放",
        "protocol_incomplete": "成员已停止，但尚未成功提交代码成果或任务报告；工作现场已保留",
        "agent_iteration_limit": "Teammate达到本次最大迭代次数",
        "agent_runtime_failed": "模型运行失败后需要人工确认继续",
        "agent_result_ready": "旧版本worker已退出但Attempt尚未完成",
        "service_restart": "服务重启中断了正在运行的Attempt",
    }
    result: list[dict[str, Any]] = []
    for attempt in attempts:
        session = session_by_id.get(attempt.session_id)
        binding = worktree_by_attempt.get(attempt.id)
        error_type = str((attempt.error or {}).get("type") or "")
        reason_code = (
            "unknown_write_result"
            if attempt.result_unknown and error_type != "service_restart"
            else str(
                error_type
                or (binding.frozen_reason if binding is not None else None)
                or (session.waiting_reason if session is not None else None)
                or ""
            )
        )
        if not reason_code or reason_code in {"team_paused", "candidate_review", "runtime_validation"} or reason_code.startswith("waiting_for_lead_answer:"):
            continue
        if attempt.state.value not in {"waiting", "orphaned"}:
            continue
        executions = repository.list_tool_executions(attempt.id)
        # A restart must not inherit an unrelated historical submission error.
        relevant_executions = (
            [item for item in executions if item.result_unknown]
            if reason_code in {"service_restart", "unknown_write_result"}
            else [item for item in executions if item.session_id == attempt.session_id]
        )
        tool = next(
            (
                item
                for item in reversed(relevant_executions)
                if item.result_unknown or item.status in {"failed", "scope_violation"}
            ),
            None,
        )
        if reason_code == "protocol_incomplete":
            last_submission = next(
                (item for item in reversed(relevant_executions)
                 if item.tool_name in {"team_submit_candidate", "team_submit_report"}),
                None,
            )
            if last_submission is not None and last_submission.status == "failed":
                tool = last_submission
        scope_message = next(
            (
                item
                for item in reversed(messages)
                if item.attempt_id == attempt.id and item.type == "SCOPE_VIOLATION"
            ),
            None,
        )
        attempted = (
            str(scope_message.payload.get("attempted") or "")
            if scope_message is not None and reason_code == "scope_violation"
            else ""
        )
        outside_paths = [
            item.strip() for item in attempted.split(",") if item.strip()
        ]
        submission_failed = bool(
            reason_code == "protocol_incomplete" and tool is not None
            and tool.tool_name == "team_submit_candidate" and tool.status == "failed"
        )
        if submission_failed:
            # Older records have only a generic error; do not invent file names.
            outside_paths = []
            marker = "Candidate contains files outside the approved write scope: "
            if marker in str(tool.error or ""):
                try:
                    details = json.loads(str(tool.error).split(marker, 1)[1])
                    paths = details.get("outside_paths") if isinstance(details, dict) else None
                    if isinstance(paths, list) and all(isinstance(path, str) for path in paths):
                        outside_paths = paths
                except (ValueError, TypeError):
                    pass
        blocking_checks = ["runtime_recheck_required"]
        if attempt.result_unknown:
            blocking_checks.insert(0, "unknown_result_acknowledgement_required")
        result.append(
            {
                "attempt_id": attempt.id,
                "task_id": attempt.task_id,
                "agent_id": attempt.agent_id,
                "reason_code": reason_code,
                "automatic": bool((attempt.error or {}).get("auto_recoverable")) and not attempt.result_unknown,
                "summary": (str((attempt.error or {}).get("recheck_error"))
                    if (attempt.error or {}).get("recheck_error") else
                    "服务重启后正在自动检查现场，无未完成的写操作" if (attempt.error or {}).get("auto_recoverable")
                    else "代码成果提交失败，任务已暂停；本地修改仍保留在工作目录中" if submission_failed
                    else summaries.get(reason_code, reason_code)),
                "recoverable": reason_code in recoverable_reasons and (
                    attempt.state.value == "waiting"
                    or (
                        attempt.state.value == "orphaned"
                        and error_type == "service_restart"
                    )
                ),
                "result_unknown": attempt.result_unknown,
                "tool_name": tool.tool_name if tool is not None else None,
                "tool_call_id": tool.tool_call_id if tool is not None else None,
                "tool_status": tool.status if tool is not None else None,
                "tool_error": tool.error if tool is not None else None,
                "tool_executed": bool(
                    tool
                    and (
                        tool.result_unknown
                        or (
                            tool.status == "scope_violation"
                            and str(tool.error or "").startswith("Tool changed files")
                        )
                    )
                ),
                "allowed_scopes": list(binding.write_scopes) if binding else [],
                "outside_paths": outside_paths,
                "worktree_path": binding.path if binding else None,
                "blocking_checks": blocking_checks,
            }
        )
    return result


def _visible_run_status(record: RunRecord) -> str:
    if record.cancel_requested_at and record.status in ACTIVE_RUN_STATUSES:
        return "cancelling"
    return record.status


def _conversation_response(
    repository: SQLiteRepository,
    record: ConversationRecord,
) -> ConversationResponse:
    messages = repository.list_messages(record.id)
    runs = repository.list_runs(conversation_id=record.id, limit=100)
    latest_run = runs[0] if runs else None
    active_run = next(
        (run for run in runs if run.status in ACTIVE_RUN_STATUSES),
        None,
    )
    return ConversationResponse(
        **record.to_dict(),
        last_message=_message_preview(messages[-1]) if messages else None,
        active_run_id=active_run.id if active_run else None,
        latest_run_id=latest_run.id if latest_run else None,
        run_status=_visible_run_status(latest_run) if latest_run else None,
        waiting_for_answer=bool(active_run and any(
            item["status"] == "pending" for item in repository.list_user_questions(active_run.id)
        )),
    )


def _message_response(record: MessageRecord) -> MessageResponse:
    return MessageResponse(**record.to_dict(), status="complete")


def _task_list_response(record: TaskListRecord) -> TaskListResponse:
    return TaskListResponse(
        id=record.id,
        workspace=record.workspace,
        name=record.name,
        scope=record.scope.value,
        originConversationId=record.origin_conversation_id,
        revision=record.revision,
        createdAt=record.created_at,
        updatedAt=record.updated_at,
        archivedAt=record.archived_at,
    )


def _task_resource_response(record: TaskResource) -> TaskResourceResponse:
    return TaskResourceResponse(**record.to_dict(camel_case=True))


def _task_activity_response(record: TaskActivityRecord) -> TaskActivityResponse:
    return TaskActivityResponse(
        id=record.id,
        taskListId=record.task_list_id,
        taskId=record.task_id,
        eventType=record.event_type,
        conversationId=record.conversation_id,
        runId=record.run_id,
        agentId=record.agent_id,
        payload=record.payload,
        createdAt=record.created_at,
    )


def _run_response(repository: SQLiteRepository, record: RunRecord) -> RunResponse:
    usage = repository.aggregate_usage(run_id=record.id, include_breakdown=False)
    usage["available"] = bool(usage.get("available_calls")) and not bool(
        usage.get("unavailable_calls")
    )
    calls = repository.list_model_calls(run_id=record.id)
    if calls:
        usage["model"] = calls[-1].model
        usage["call_kind"] = calls[-1].call_kind
    elif isinstance(record.metadata.get("usage"), Mapping):
        usage.update(record.metadata["usage"])
        usage["available"] = True
    return RunResponse(
        id=record.id,
        conversation_id=record.conversation_id,
        status=_visible_run_status(record),
        queue_position=record.queue_position,
        created_at=record.created_at,
        updated_at=record.updated_at,
        started_at=record.started_at,
        completed_at=record.finished_at,
        cancel_requested_at=record.cancel_requested_at,
        error=_error_text(record.error),
        token_usage=usage,
    )


def _approval_response(record: ApprovalRecord) -> ApprovalResponse:
    summary = str(record.metadata.get("summary") or record.reason or record.tool_name)
    return ApprovalResponse(
        id=record.id,
        run_id=record.run_id,
        tool_name=record.tool_name,
        summary=summary,
        reason=record.reason,
        input=record.tool_input,
        status=record.status,
        decision=record.decision,
        requested_at=record.created_at,
        resolved_at=record.resolved_at,
        expires_at=record.expires_at,
        agent_id=record.metadata.get("agent_id"),
        attempt_id=record.metadata.get("attempt_id"),
        team_run_id=record.metadata.get("team_run_id"),
        tool_call_id=record.tool_call_id,
    )


def _message_preview(record: MessageRecord) -> str:
    content = record.content
    if isinstance(content, str):
        return content[:240]
    if isinstance(content, list):
        parts = [
            str(item.get("text", ""))
            for item in content
            if isinstance(item, Mapping) and item.get("type") == "text"
        ]
        if parts:
            return " ".join(parts)[:240]
    try:
        return json.dumps(content, ensure_ascii=False)[:240]
    except (TypeError, ValueError):
        return str(content)[:240]


def _error_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        for key in ("message", "error", "detail"):
            if value.get(key):
                return str(value[key])
    return str(value)


def _config_value(config: Any, *names: str) -> Any:
    if config is None:
        return None
    for name in names:
        if isinstance(config, Mapping) and name in config:
            return config[name]
        if hasattr(config, name):
            return getattr(config, name)
    return None


def _optional_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _mcp_config_path(runtime_env: Any, workspace: Path) -> Path:
    configured = Path(_config_value(runtime_env, "mcp_config_path") or "mcp.json")
    path = configured if configured.is_absolute() else workspace / configured
    resolved = path.resolve()
    try:
        resolved.relative_to(workspace)
    except ValueError as exc:
        raise ValueError("MCP config must be inside the selected workspace") from exc
    return resolved


def _mcp_config_response(
    workspace: Path,
    config_path: Path,
    *,
    restart_required: bool = False,
    trust: McpTrustStore | None = None,
    states: dict | None = None,
) -> McpConfigResponse:
    servers: list[McpServerResponse] = []
    for server in load_mcp_servers(config_path):
        trusted = bool(trust and trust.is_trusted(workspace, server))
        fingerprint = server_fingerprint(server)
        runtime = (states or {}).get(server.name, {})
        if runtime.get('fingerprint') != fingerprint:
            runtime = {}
        server_status = ('error' if server.config_error else
                         'awaiting_trust' if not trusted else runtime.get('status', 'not_connected'))
        servers.append(
            McpServerResponse(
                name=server.name, transport='stdio' if server.transport == 'stdio' else 'http',
                command=server.command, args=list(server.args), cwd=str(server.cwd) if server.cwd else None,
                url=server.url, env_keys=sorted(server.env), header_keys=sorted(server.headers),
                trusted=trusted, fingerprint=fingerprint, status=server_status,
                tool_count=runtime.get('tool_count', 0) if trusted else 0,
                error=server.config_error or runtime.get('error'),
                startup_timeout=server.startup_timeout, call_timeout=server.call_timeout,
                lifecycle=server.lifecycle,
                browser_session_supported=server.lifecycle == 'execution' and is_bundled_browser(server),
            )
        )
    return McpConfigResponse(
        workspace=str(workspace),
        config_path=str(config_path),
        restart_required=restart_required,
        servers=servers,
    )


def _reload_mcp_runtime(scheduler: Any, workspace: Path) -> bool:
    reload_mcp = getattr(scheduler, "reload_mcp", None)
    return bool(reload_mcp(str(workspace))) if callable(reload_mcp) else False


def _origin_is_allowed(origin: str | None) -> bool:
    if not origin:
        return True
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and (parsed.hostname or "").casefold() in _LOOPBACK_HOSTS


def _is_json_request(request: Any) -> bool:
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().casefold()
    if media_type == "application/json" or media_type.endswith("+json"):
        return True
    # Cancellation and deletion are command endpoints with no request body.
    # Requiring a synthetic `{}` would be surprising and breaks standard fetch.
    return not media_type and request.headers.get("content-length", "0") in {"", "0"}


def _parse_event_sequence(value: str | None) -> int:
    if value is None:
        return 0
    try:
        return max(0, int(value.strip()))
    except (TypeError, ValueError):
        return 0


def _encode_sse(sequence: int, event_type: str, payload: Mapping[str, Any]) -> str:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"id: {sequence}\nevent: {event_type}\ndata: {data}\n\n"


def _static_root(static_dir: str | Path | None) -> Path | None:
    candidate = (
        Path(static_dir)
        if static_dir is not None
        else Path(__file__).resolve().parents[2] / "web" / "dist"
    ).expanduser().resolve()
    if candidate.is_dir() and (candidate / "index.html").is_file():
        return candidate
    return None


def _is_beneath(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _asset_cache_control(path: Path) -> str:
    if path.name == "index.html":
        return "no-cache"
    if "assets" in path.parts:
        return "public, max-age=31536000, immutable"
    return "public, max-age=3600"


__all__ = ["create_app"]
