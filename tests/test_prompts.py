from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from codeagent.prompts import PromptConfig, PromptMode, PromptRuntime
from codeagent.prompts.template import load_template


class PromptRuntimeTests(unittest.TestCase):
    def test_all_roles_receive_common_rules_without_human_interaction_workflow(self):
        runtime = PromptRuntime(workspace=Path.cwd())
        core = load_template("core")
        identity = load_template("identity")
        for mode in PromptMode:
            with self.subTest(mode=mode):
                result = runtime.assemble(mode=mode, tool_schemas=[])
                self.assertTrue(result.system_prompt.startswith(core + "\n\n"))
                fragments = {item.id: item for item in result.trace if item.included}
                self.assertIn("base.identity", fragments)
                self.assertIn("runtime.reminder", fragments)
                if mode is PromptMode.NORMAL:
                    self.assertIn(identity, result.system_prompt)
                else:
                    self.assertNotIn(identity, result.system_prompt)
                    self.assertNotIn("base.modes", fragments)
                    self.assertNotIn("base.execution", fragments)
                    self.assertNotIn("ask_user", result.system_prompt)

    def test_ordinary_modes_share_system_for_each_planning_backend(self):
        runtime = PromptRuntime(workspace=Path.cwd())
        for planner in ([], ["todo_write"], ["TaskCreate", "TaskGet", "TaskUpdate", "TaskList"]):
            with self.subTest(planner=planner):
                tools = [{"name": name} for name in [*planner, "bash", "subagent", "remember", "load_skill"]]
                options = dict(tool_schemas=tools, skill_catalog="skill catalog", memory_catalog="memory catalog")
                normal = runtime.assemble(mode=PromptMode.NORMAL, **options)
                self.assertNotIn("本轮当前执行模式", normal.system_prompt)
                self.assertNotIn("<code_mode_only>", normal.system_prompt)
                self.assertNotIn("Discuss", normal.system_prompt)

    def test_read_only_memory_tools_do_not_advertise_remember(self) -> None:
        runtime = PromptRuntime(workspace=Path.cwd())
        for mode in (PromptMode.NORMAL, PromptMode.SUBAGENT):
            result = runtime.assemble(
                mode=mode,
                tool_schemas=[{"name": "search_memory"}, {"name": "load_memory"}],
            )
            self.assertIn("按需搜索或加载长期记忆", result.system_prompt)
            self.assertNotIn("`remember`", result.system_prompt)
        writable = runtime.assemble(
            mode=PromptMode.NORMAL, tool_schemas=[{"name": "remember"}],
        )
        self.assertIn("仅用 `remember`", writable.system_prompt)

    def test_runtime_warns_when_restored_tool_schema_changed(self) -> None:
        result = PromptRuntime(workspace=Path.cwd()).assemble(
            mode=PromptMode.NORMAL,
            tool_schemas=[{"name": "mcp__context7__query-docs"}],
            tool_schema_changed=True,
        )

        self.assertIn(
            "工具 schema 相比上次调用已变化",
            result.system_prompt,
        )
        self.assertIn("tools.changed", [item.id for item in result.trace])

    def test_runtime_includes_tool_conditioned_fragments(self) -> None:
        runtime = PromptRuntime(workspace=Path.cwd())

        result = runtime.assemble(
            mode=PromptMode.NORMAL,
            tool_schemas=[
                {"name": "todo_write"},
                {"name": "subagent"},
                {"name": "load_skill"},
            ],
            skill_catalog="可用技能：\n- python-refactor: Refactor Python.",
        )

        self.assertIn("交互式助手", result.system_prompt)
        self.assertIn("使用 todo_write", result.system_prompt)
        self.assertIn("subagent 工具用于", result.system_prompt)
        self.assertIn("独立且边界明确", result.system_prompt)
        self.assertIn("最终集成", result.system_prompt)
        self.assertIn("分配失败时先诊断", result.system_prompt)
        self.assertIn("可用技能：", result.system_prompt)
        self.assertIn("当前工作区：", result.system_prompt)
        self.assertEqual(
            [item.id for item in result.trace],
            [
                "base.core",
                "base.identity",
                "base.execution",
                "tools.todo",
                "tools.subagent",
                "skills.guidance",
                "skills.catalog",
                "runtime.reminder",
            ],
        )
        self.assertEqual(result.trace[0].source, "templates/core.md")

        repeated = runtime.assemble(
            mode=PromptMode.NORMAL,
            tool_schemas=[
                {"name": "todo_write"},
                {"name": "subagent"},
                {"name": "load_skill"},
            ],
            skill_catalog="可用技能：\n- python-refactor: Refactor Python.",
        )
        self.assertEqual(repeated.system_prompt, result.system_prompt)
        self.assertEqual(repeated.prompt_hash, result.prompt_hash)

    def test_subagent_mode_does_not_include_subagent_guidance(self) -> None:
        runtime = PromptRuntime(workspace=Path.cwd())

        result = runtime.assemble(
            mode=PromptMode.SUBAGENT,
            tool_schemas=[{"name": "subagent"}, {"name": "read_file"}],
        )

        self.assertIn("编程子助手", result.system_prompt)
        self.assertIn("仅在明确要求时修改文件", result.system_prompt)
        self.assertIn("## 结果", result.system_prompt)
        self.assertNotIn("subagent 工具用于", result.system_prompt)

    def test_navigation_guidance_tracks_tools_for_every_role(self) -> None:
        runtime = PromptRuntime(workspace=Path.cwd())
        navigation = ("repo_map", "search_code", "grep", "read_file")
        for mode in PromptMode:
            for name in navigation:
                with self.subTest(mode=mode, tool=name):
                    result = runtime.assemble(mode=mode, tool_schemas=[{"name": name}])
                    fragments = {item.id for item in result.trace if item.included}
                    self.assertEqual(
                        fragments & {f"tools.{tool}" for tool in navigation}, {f"tools.{name}"},
                    )
                    self.assertIn(load_template(f"tool_{name}"), result.system_prompt)

    def test_writer_verification_is_shared_without_controller_workflow(self) -> None:
        runtime = PromptRuntime(workspace=Path.cwd())
        for mode in PromptMode:
            for names in (["read_file"], ["read_file", "write_file"], ["bash"]):
                with self.subTest(mode=mode, tools=names):
                    result = runtime.assemble(mode=mode, tool_schemas=[{"name": n} for n in names])
                    fragments = {item.id for item in result.trace if item.included}
                    expected = mode in {
                        PromptMode.NORMAL, PromptMode.SUBAGENT,
                    } and bool(set(names) & {"write_file", "bash"})
                    self.assertEqual("base.verification" in fragments, expected)
                    self.assertEqual(load_template("verification") in result.system_prompt, expected)
                    if mode is not PromptMode.NORMAL:
                        self.assertNotIn("base.execution", fragments)
                        self.assertNotIn("tools.delegation", fragments)

    def test_collaboration_guidance_is_main_only_and_capability_gated(self) -> None:
        runtime = PromptRuntime(workspace=Path.cwd())
        for mode in PromptMode:
            for available in (False, True):
                with self.subTest(mode=mode, available=available):
                    result = runtime.assemble(
                        mode=mode, tool_schemas=[{"name": "delegate_task"}] if available else [],
                    )
                    self.assertEqual(
                        load_template("delegation") in result.system_prompt,
                        available and mode is PromptMode.NORMAL,
                    )

    def test_writer_rules_survive_reference_pressure_with_stable_prefix(self) -> None:
        tools = [{"name": name} for name in ("read_file", "edit_file", "grep", "load_memory")]
        baseline = PromptRuntime(workspace=Path.cwd()).assemble(
            mode=PromptMode.SUBAGENT, tool_schemas=tools,
        )
        dynamic_size = next(item.chars for item in baseline.trace if item.id == "runtime.reminder")
        runtime = PromptRuntime(workspace=Path.cwd(), config=PromptConfig(dynamic_budget_chars=dynamic_size))
        first = runtime.assemble(
            mode=PromptMode.SUBAGENT, tool_schemas=tools, selected_memory_context="reference " * 1000,
        )
        second = runtime.assemble(
            mode=PromptMode.SUBAGENT, tool_schemas=list(reversed(tools)),
            selected_memory_context="other reference " * 1000,
        )
        self.assertEqual(first.system_prompt, second.system_prompt)
        self.assertEqual(first.prompt_hash, second.prompt_hash)
        for name in ("core", "verification", "tool_read_file", "tool_grep"):
            self.assertIn(load_template(name), first.system_prompt)
        self.assertFalse(next(item for item in first.trace if item.id == "memory.selected").included)

    def test_project_constraints_cannot_be_dropped_for_workers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".prompts").mkdir()
            instructions = "Project write scope and validation contract. " * 100
            (root / ".prompts/project.md").write_text(instructions, encoding="utf-8")
            mode = PromptMode.SUBAGENT
            with self.subTest(mode=mode):
                    normal = PromptRuntime(workspace=root).assemble(mode=mode, tool_schemas=[])
                    self.assertIn(instructions.strip(), normal.system_prompt)
                    static_size = sum(item.chars + 2 for item in normal.trace if item.section == "static") - 2
                    limited = PromptRuntime(workspace=root, config=PromptConfig(static_budget_chars=static_size - 1))
                    with self.assertRaisesRegex(ValueError, "必要片段"):
                        limited.assemble(mode=mode, tool_schemas=[])

    def test_task_guidance_replaces_todo_guidance(self) -> None:
        runtime = PromptRuntime(workspace=Path.cwd())

        result = runtime.assemble(
            mode=PromptMode.NORMAL,
            tool_schemas=[
                {"name": "TaskCreate"},
                {"name": "TaskGet"},
                {"name": "TaskList"},
                {"name": "TaskUpdate"},
            ],
        )

        self.assertIn("在当前会话直接完成工作", result.system_prompt)
        self.assertIn("少量可完成的阶段", result.system_prompt)
        self.assertIn("blockedBy", result.system_prompt)
        self.assertIn("subject 和 description", result.system_prompt)
        self.assertNotIn("使用 todo_write", result.system_prompt)

    def test_project_cannot_override_core_template(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            prompts = root / ".prompts"
            prompts.mkdir()
            (prompts / "todo.md").write_text("CUSTOM TODO TEMPLATE", encoding="utf-8")
            runtime = PromptRuntime(workspace=root)

            result = runtime.assemble(
                mode=PromptMode.NORMAL,
                tool_schemas=[{"name": "todo_write"}],
            )

            self.assertNotIn("CUSTOM TODO TEMPLATE", result.system_prompt)
            self.assertIn("使用 todo_write", result.system_prompt)

    def test_project_instructions_are_appended_without_replacing_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            prompts = root / ".prompts"
            prompts.mkdir()
            (prompts / "identity.md").write_text(
                "PROJECT CODING AGENT",
                encoding="utf-8",
            )
            (prompts / "project.md").write_text(
                "Use the project's public API conventions.",
                encoding="utf-8",
            )

            result = PromptRuntime(workspace=root).assemble(
                mode=PromptMode.NORMAL,
                tool_schemas=[],
            )

            self.assertTrue(result.system_prompt.startswith(load_template("core") + "\n\n"))
            self.assertIn("交互式助手", result.system_prompt)
            self.assertNotIn("PROJECT CODING AGENT", result.system_prompt)
            self.assertIn("Use the project's public API conventions.", result.system_prompt)
            self.assertIn("project.instructions", [item.id for item in result.trace])

    def test_selected_memory_replaces_memory_catalog(self) -> None:
        result = PromptRuntime(workspace=Path.cwd()).assemble(
            mode=PromptMode.NORMAL,
            tool_schemas=[{"name": "load_memory"}],
            selected_memory_context="selected memory",
            memory_catalog="memory catalog",
        )

        self.assertIn("selected memory", result.system_prompt)
        self.assertNotIn("memory catalog", result.system_prompt)
        self.assertIn("memory.selected", [item.id for item in result.trace])

    def test_dynamic_budget_preserves_runtime_and_drops_atomic_memory(self) -> None:
        runtime = PromptRuntime(
            workspace=Path.cwd(),
            config=PromptConfig(dynamic_budget_chars=200),
        )

        result = runtime.assemble(
            mode=PromptMode.NORMAL,
            tool_schemas=[],
            selected_memory_context="x" * 1000,
        )

        self.assertLessEqual(
            sum(item.chars for item in result.trace if item.section == "dynamic"),
            200,
        )
        self.assertIn("当前工作区：", result.system_prompt)
        memory = next(item for item in result.trace if item.id == "memory.selected")
        self.assertFalse(memory.included)
        self.assertEqual(memory.dropped_reason, "budget")
        self.assertNotIn("<selected_memories>", result.system_prompt)


if __name__ == "__main__":
    unittest.main()
