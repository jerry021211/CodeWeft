"""Default concrete tool set."""

from __future__ import annotations

from collections.abc import Callable

from codeagent.planning import PlanningBackend
from codeagent.tools.bash import BashTool
from codeagent.tools.ask_user import AskUserHandler, AskUserTool
from codeagent.tools.base import Tool
from codeagent.tools.compact import CompactTool
from codeagent.tools.edit import EditFileTool
from codeagent.tools.glob_tool import GlobTool
from codeagent.tools.grep import GrepTool
from codeagent.memory import MemoryStore
from codeagent.skills import SkillLoader
from codeagent.tools.memory import LoadMemoryTool, RememberTool, SearchMemoryTool
from codeagent.tools.read import ReadFileTool
from codeagent.tools.read_image import ReadImageTool
from codeagent.tools.render_preview import RenderPreviewTool
from codeagent.tools.repo_map import RepoMapTool
from codeagent.tools.registry import ToolRegistry
from codeagent.tools.skill import LoadSkillTool
from codeagent.tools.tasks import TaskService, create_task_tools
from codeagent.tools.todo import TodoStore, TodoWriteTool
from codeagent.tools.write import WriteFileTool
from codeagent.tools.workspace import WorkspaceGuard
from codeagent.tools.web_search import WebSearchConfig, WebSearchTool


def default_tools(
    *,
    ask_user_fn: AskUserHandler | None = None,
    todo_store: TodoStore | None = None,
    todo_log: Callable[[str], None] | None = None,
    skill_loader: SkillLoader | None = None,
    memory_store: MemoryStore | None = None,
    allow_memory_write: bool = True,
    memory_max_items: int = 5,
    compact_fn: Callable[[], str] | None = None,
    workspace_guard: WorkspaceGuard | None = None,
    vision_supported: bool | Callable[[], bool] = False,
    browser_channel: str = "chrome",
    changed_files: set[str] | None = None,
    planning_backend: PlanningBackend | str = PlanningBackend.TODO,
    task_service: TaskService | None = None,
    task_list_id: str | None = None,
    conversation_id: str | None = None,
    run_id: str | None = None,
    agent_id: str = "agent_root",
    code_search_tool: Tool | None = None,
    lsp_config=None,
    web_search_config: WebSearchConfig | None = None,
) -> list[Tool]:
    backend = PlanningBackend.parse(planning_backend)
    if backend is PlanningBackend.AUTO:
        raise ValueError("Resolve AUTO planning backend before creating tools")
    file_changes = changed_files if changed_files is not None else set()
    tools: list[Tool] = [
        BashTool(workspace_guard=workspace_guard),
        ReadFileTool(workspace_guard=workspace_guard),
        RepoMapTool(workspace_guard=workspace_guard),
        WriteFileTool(
            workspace_guard=workspace_guard,
            changed_files=file_changes,
        ),
        EditFileTool(
            workspace_guard=workspace_guard,
            changed_files=file_changes,
        ),
        GlobTool(workspace_guard=workspace_guard),
        GrepTool(workspace_guard=workspace_guard),
    ]
    if workspace_guard is not None:
        tools.append(ReadImageTool(workspace_guard, vision_supported=vision_supported))
        tools.append(RenderPreviewTool(workspace_guard, vision_supported=vision_supported, channel=browser_channel))
    if code_search_tool is not None:
        tools.append(code_search_tool)
    lsp_workspace = workspace_guard.root if workspace_guard is not None else None
    if lsp_workspace is None and code_search_tool is not None:
        lsp_workspace = getattr(code_search_tool, 'workspace', None)
    if lsp_workspace is not None:
        from codeagent.tools.lsp import LspTool
        tools.append(LspTool(lsp_workspace, lsp_config))
    if web_search_config is not None and web_search_config.enabled:
        tools.append(WebSearchTool(web_search_config))
    if ask_user_fn is not None:
        tools.append(AskUserTool(ask_user_fn))
    if backend is PlanningBackend.TODO:
        tools.append(TodoWriteTool(store=todo_store or TodoStore(), on_change=todo_log))
    else:
        if task_service is None or not task_list_id:
            raise ValueError("Task planning requires task_service and task_list_id")
        tools.extend(
            create_task_tools(
                task_service,
                task_list_id,
                conversation_id=conversation_id,
                run_id=run_id,
                agent_id=agent_id,
            )
        )
    if skill_loader is not None:
        tools.append(LoadSkillTool(loader=skill_loader))
    if memory_store is not None:
        tools.append(SearchMemoryTool(store=memory_store, max_items=memory_max_items))
        tools.append(LoadMemoryTool(store=memory_store))
        if allow_memory_write:
            tools.append(RememberTool(store=memory_store))
    if compact_fn is not None:
        tools.append(CompactTool(compact_fn=compact_fn))
    return tools


def create_default_registry(
    *,
    ask_user_fn: AskUserHandler | None = None,
    todo_store: TodoStore | None = None,
    todo_log: Callable[[str], None] | None = None,
    skill_loader: SkillLoader | None = None,
    memory_store: MemoryStore | None = None,
    allow_memory_write: bool = True,
    memory_max_items: int = 5,
    compact_fn: Callable[[], str] | None = None,
    workspace_guard: WorkspaceGuard | None = None,
    vision_supported: bool | Callable[[], bool] = False,
    browser_channel: str = "chrome",
    changed_files: set[str] | None = None,
    planning_backend: PlanningBackend | str = PlanningBackend.TODO,
    task_service: TaskService | None = None,
    task_list_id: str | None = None,
    conversation_id: str | None = None,
    run_id: str | None = None,
    agent_id: str = "agent_root",
    code_search_tool: Tool | None = None,
    lsp_config=None,
    web_search_config: WebSearchConfig | None = None,
) -> ToolRegistry:
    registry = ToolRegistry()
    for tool in default_tools(
        ask_user_fn=ask_user_fn,
        todo_store=todo_store,
        todo_log=todo_log,
        skill_loader=skill_loader,
        memory_store=memory_store,
        allow_memory_write=allow_memory_write,
        memory_max_items=memory_max_items,
        compact_fn=compact_fn,
        workspace_guard=workspace_guard,
        vision_supported=vision_supported,
        browser_channel=browser_channel,
        changed_files=changed_files,
        planning_backend=planning_backend,
        task_service=task_service,
        task_list_id=task_list_id,
        conversation_id=conversation_id,
        run_id=run_id,
        agent_id=agent_id,
        code_search_tool=code_search_tool,
        lsp_config=lsp_config,
        web_search_config=web_search_config,
    ):
        registry.register(tool)
    return registry
