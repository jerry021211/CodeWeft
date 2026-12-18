"""Exercise workspace image input and file delivery through real agent turns."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from PIL import Image

from codeagent import ModelResponse
from codeagent.config import EnvironmentConfig
from codeagent.events import EventEmitter, ExecutionContext, RecordingEventSink
from codeagent.memory import MemoryConfig
from codeagent.model_metadata import ModelWindowCache
from codeagent.multimodal import anthropic_messages
from codeagent.permissions import WaitingPermissionBroker
from codeagent.providers import request_payload
from codeagent.recovery import RecoveryConfig, RecoveryRuntime
from codeagent.runtime import CancellationToken
from codeagent.tracing import sanitize_for_trace
from codeagent.web.factory import WebAgentFactory, serialize_runtime_state
from codeagent.web.storage import SQLiteRepository


def call(name, path, identifier="read", **kwargs):
    return {"type": "tool_use", "name": name, "id": identifier, "input": {"file_path": path, **kwargs}}


class Client:
    def __init__(self, *steps, advertised=None):
        self.steps = list(steps)
        self.messages = []
        self.advertised = advertised

    def get_model_window(self, model):
        result = {"context_window_tokens": 100000}
        if self.advertised is not None:
            result["input_modalities"] = self.advertised
        return result

    def create_message(self, **kwargs):
        self.messages.append(deepcopy(kwargs["messages"]))
        if self.steps:
            return ModelResponse("tool_use", self.steps.pop(0))
        return ModelResponse("end_turn", [{"type": "text", "text": "done"}])


def blocks(messages, kind):
    return [b for msg in messages if isinstance(msg["content"], list)
            for b in msg["content"] if b["type"] == kind]


class VisualDeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.repo = SQLiteRepository(self.root / "test.db")
        self.addCleanup(self.repo.close)
        self.conv = self.repo.create_conversation(workspace=self.workspace)
        self.run_id = self.repo.create_run(self.conv.id, status="running").id
        self.emitter = EventEmitter(RecordingEventSink(self.repo), context=ExecutionContext(
            conversation_id=self.conv.id, run_id=self.run_id,
        ))
        Image.new("RGB", (48, 32), "orange").save(self.workspace / "picture.png")
        (self.workspace / "notes.txt").write_text("notes", encoding="utf-8")

    def agent(self, client, modalities=None, **options):
        env = EnvironmentConfig(model_id="test", data_dir=self.root / "state", enable_skills=False,
                                input_modalities=modalities, memory_config=MemoryConfig(enabled=False))
        factory = WebAgentFactory(env, self.workspace, self.repo)
        self.addCleanup(factory.close)
        with patch.object(EnvironmentConfig, "create_model_client", return_value=client):
            return factory.create(event_emitter=self.emitter, cancellation=CancellationToken(),
                                  permission_broker=WaitingPermissionBroker(), approval_mode="auto", **options)

    def test_preview_is_native_only_for_the_immediate_request_in_all_protocols(self):
        client = Client([call("read_image", "picture.png"), call("read_file", "notes.txt", "text")],
                        [call("read_file", "notes.txt", "again")], advertised=("text", "image"))
        agent = self.agent(client)
        result = agent.run("Check this file.")
        self.assertEqual(result.final_text, "done")
        self.assertEqual([len(blocks(m, "image")) for m in client.messages], [0, 1, 0])
        view = client.messages[1]
        data = blocks(view, "image")[0]["source"]["data"]
        self.assertTrue(data.startswith("iVBOR"))
        batch = next(m["content"] for m in anthropic_messages(view)
                     if isinstance(m["content"], list) and m["content"][0]["type"] == "tool_result")
        self.assertEqual([b["type"] for b in batch], ["tool_result", "tool_result", "image"])
        self.assertNotIn("title", batch[-1])
        self.assertNotIn(data, json.dumps(sanitize_for_trace({"messages": anthropic_messages(view)})))
        for protocol, key, kind in (("openai_chat", "messages", "image_url"),
                                    ("openai_responses", "input", "input_image")):
            wire = request_payload(protocol, model="test", messages=view, system="", tools=[], max_tokens=100)[key]
            pos = next(i for i, item in enumerate(wire) if isinstance(item.get("content"), list)
                       and item["content"][0]["type"] == kind)
            self.assertIn(data, json.dumps(wire[pos]))
            self.assertNotIn(data, json.dumps(sanitize_for_trace({key: wire})))
            ids = [entry.get("tool_call_id", entry.get("call_id")) for entry in wire[pos - 2:pos]]
            self.assertEqual(ids, ["read", "text"])
        persisted = [result.messages, serialize_runtime_state(agent.context.state),
                     [event.to_dict() for event in self.repo.list_events(self.run_id)]]
        self.assertNotIn(data, json.dumps(persisted, default=str))
        self.assertNotIn(data, json.dumps(client.messages[2]))
        self.assertFalse(agent.context.pending_images)
        self.assertIsNone(blocks(result.messages, "tool_result")[0]["content"].image_block)

    def test_explicit_modalities_override_discovery_and_unknown_is_metadata_only(self):
        for configured, advertised, count in ((None, None, 0), (("text",), ("image",), 0),
                                              (("text", "image"), None, 1)):
            with self.subTest(configured=configured):
                client = Client([call("read_image", "picture.png")], advertised=advertised)
                self.agent(client, configured, read_only=True).run("Inspect an image.")
                self.assertEqual(len(blocks(client.messages[1], "image")), count)
                text = blocks(client.messages[1], "tool_result")[0]["content"]
                self.assertIn("48x32", text)
                if not count:
                    self.assertIn("未发送图片", text)
                    self.assertNotIn("iVBOR", json.dumps(client.messages))

    def test_discovery_reads_explicit_inputs_for_exact_models_and_official_aliases(self):
        rows = [{"id": "a", "input_modalities": ["text", "image"]},
                {"id": "b", "modalities": {"input": ["image"], "output": ["text"]}},
                {"id": "c", "input_modalities": "image"},
                {"id": "deepseek-flash", "input_modalities": ["image"], "context_window": 1000}]
        cache = ModelWindowCache(get=lambda *a, **k: httpx.Response(200, json={"data": rows}))
        for model, expected in (("a", ("text", "image")), ("b", ("image",)), ("c", None),
                                ("deepseek-v4-flash", ("image",)), ("deepseek-v4-flash-custom", None),
                                ("unknown-vision", None)):
            info = cache.resolve(base_url="https://api.deepseek.com", api_key="test", model=model)
            self.assertEqual(info.get("input_modalities"), expected)

    def test_retry_keeps_preview_on_primary_and_drops_it_on_fallback(self):
        class Overloaded(Exception):
            status_code = 529

        class RetryClient(Client):
            def create_message(self, **kwargs):
                if kwargs["model"] == "test" and self.messages:
                    self.messages.append(deepcopy(kwargs["messages"]))
                    raise Overloaded("overloaded")
                return super().create_message(**kwargs)

        client = RetryClient([call("read_image", "picture.png")])
        agent = self.agent(client, ("text", "image"))
        agent.recovery_runtime = RecoveryRuntime(RecoveryConfig(
            max_retries=3, overload_fallback_after=2, fallback_model="fallback", sleep_enabled=False,
        ))
        self.assertEqual(agent.run("Inspect.").final_text, "done")
        self.assertEqual([len(blocks(m, "image")) for m in client.messages], [0, 1, 1, 0])
        self.assertIn("48x32", blocks(client.messages[-1], "tool_result")[0]["content"])

    def test_batch_budget_keeps_paired_results(self):
        client = Client([call("read_image", "picture.png", f"img{i}") for i in range(3)])
        with patch("codeagent.agent.MAX_ATTACHMENTS", 2):
            self.agent(client, ("image", "text")).run("Inspect images.")
        results = blocks(client.messages[1], "tool_result")
        self.assertEqual(len(blocks(client.messages[1], "image")), 2)
        self.assertEqual([b["tool_use_id"] for b in results], ["img0", "img1", "img2"])
        self.assertTrue(results[2]["is_error"])
        self.assertIn("at most 2", results[2]["content"])

    def test_rendered_snapshot_shares_image_budget_and_is_consumed_once(self):
        (self.workspace / "bird.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
        client = Client([call("read_image", "picture.png", "photo"),
                         call("render_preview", "bird.svg", "svg"),
                         call("render_preview", "bird.svg", "excess")],
                        [call("read_file", "notes.txt", "text")], advertised=("text", "image"))
        agent = self.agent(client, read_only=True)
        with patch("codeagent.agent.MAX_ATTACHMENTS", 2), patch(
            "codeagent.tools.render_preview._render", return_value=(self.workspace / "picture.png").read_bytes(),
        ) as render:
            agent.run("Inspect the picture and the SVG.")
        render.assert_called_once()
        self.assertEqual([len(blocks(m, "image")) for m in client.messages], [0, 2, 0])
        results = blocks(client.messages[1], "tool_result")
        self.assertEqual([b["tool_use_id"] for b in results], ["photo", "svg", "excess"])
        self.assertIn("XML valid", results[1]["content"])
        self.assertIn("at most 2", results[2]["content"])
        self.assertNotIn("iVBOR", json.dumps(agent.messages))

    def test_text_only_model_can_deliver_an_svg_in_two_calls(self):
        svg = '<svg xmlns="http://www.w3.org/2000/svg"><circle r="12"/></svg>'
        client = Client([call("write_file", "bird.svg", "write", content=svg)],
                        [call("register_artifact", "bird.svg", "deliver")])
        agent = self.agent(client, ("text",))
        self.assertEqual(agent.run("Make an SVG.").final_text, "done")
        events = self.repo.list_events(self.run_id, activity_only=True)
        self.assertEqual([e.payload["name"] for e in events if e.type == "tool.completed"],
                         ["write_file", "register_artifact"])
        delivered = [e.payload for e in events if e.type == "artifact.registered"]
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0]["name"], "bird.svg")
        self.assertEqual(delivered[0]["size"], len(svg))
        self.assertEqual((self.workspace / "bird.svg").read_text(), svg)
        self.assertNotIn(svg, blocks(client.messages[-1], "tool_result")[-1]["content"])

    def test_read_only_keeps_schemas_stable_and_blocks_delivery(self):
        client = Client([call("register_artifact", "notes.txt")])
        agent = self.agent(client, read_only=True)
        self.assertEqual(agent.tools.schemas(), self.agent(Client()).tools.schemas())
        agent.run("Inspect only.")
        self.assertIn("Read-only permission", blocks(client.messages[1], "tool_result")[0]["content"])
        self.assertFalse(any(e.type == "artifact.registered" for e in self.repo.list_events(self.run_id)))

    def test_publication_not_exposed_to_planning_or_workers(self):
        for options in ({"plan_mode": True}, {"native_worker": True}):
            with self.subTest(options=options):
                tools = self.agent(Client(), **options).tools
                self.assertNotIn("register_artifact", tools)
                self.assertIn("read_image", tools)
                self.assertIn("render_preview", tools)
