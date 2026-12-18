import assert from "node:assert/strict";
import { after, test } from "node:test";
import { createHash } from "node:crypto";
import { mkdtempSync, rmdirSync, unlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { createRequire } from "node:module";
import { build } from "esbuild";

const directory = mkdtempSync(join(tmpdir(), "codeagent-artifacts-"));
const bundle = join(directory, "artifacts.cjs");
await build({ stdin: { contents: `
export { buildRunHistory, parseRunEvent } from "./src/store/runStore";
export { EVENT_NAMES } from "./src/hooks/useRunEvents";
export { runArtifacts, readArtifact, previewLimit } from "./src/lib/artifacts";
export { ArtifactCard } from "./src/components/ArtifactCard";
export { ChatMessage, ChatWorkspace } from "./src/components/ChatWorkspace";
export { createElement } from "react";
export { renderToStaticMarkup } from "react-dom/server";
export { QueryClient, QueryClientProvider } from "@tanstack/react-query";
`, resolveDir: resolve("."), loader: "tsx" }, tsconfig: "tsconfig.app.json", bundle: true, platform: "node", format: "cjs", outfile: bundle });
const { buildRunHistory, parseRunEvent, EVENT_NAMES, runArtifacts, readArtifact, previewLimit,
  ArtifactCard, ChatMessage, ChatWorkspace, createElement, renderToStaticMarkup, QueryClient, QueryClientProvider } = createRequire(import.meta.url)(bundle);
after(() => { unlinkSync(bundle); rmdirSync(directory); });

const svg = '<svg xmlns="http://www.w3.org/2000/svg"><text>水</text></svg>';
const digest = bytes => createHash("sha256").update(bytes).digest("hex");
const payload = { id: "art_1", run_id: "first", conversation_id: "chat", name: "drawing.svg",
  mime: "image/svg+xml", size: Buffer.byteLength(svg), sha256: digest(svg) };
const url = "/api/conversations/chat/runs/first/artifacts/art_1";
const event = (update = {}, seq = 1) => parseRunEvent(JSON.stringify({ seq, run_id: "first",
  conversation_id: "chat", payload: { ...payload, ...update } }), "artifact.registered");
const render = (component, props) => renderToStaticMarkup(createElement(QueryClientProvider,
  { client: new QueryClient() }, createElement(component, props)));
const message = { role: "assistant", id: "a", run_id: "first", conversation_id: "chat",
  created_at: "2026-10-01T00:00:00Z", content: "```svg\n" + svg + "\n```" };

test("file cards only accept scoped receipts and ignore tool supplied navigation targets", () => {
  assert.ok(EVENT_NAMES.includes("artifact.registered") && EVENT_NAMES.includes("artifact_registered"));
  const files = runArtifacts("first", [
    event({ url: "https://example.invalid" }), { ...event({}, 2), type: "artifact_registered" },
    { ...event({ id: "spoof" }), type: "tool.completed" }, event({ id: ".." }), event({ id: "../x" }),
    event({ id: "other", conversation_id: "other" }), event({ id: "wrong_run", run_id: "second" }),
    event({ id: "no_hash", sha256: "" }), event({ id: "negative", size: -1 }),
  ]);
  assert.deepEqual(files.map(file => file.url), [url]);
  assert.deepEqual(runArtifacts("second", [event()]), []);
});

test("cancelled file delivery survives historical replay next to its own prompt", () => {
  const first = buildRunHistory("first", "cancelled", [event(), event({}, 2)]);
  const second = buildRunHistory("second", "completed", []);
  const html = render(ChatWorkspace, { draft: "", historyRuns: { first }, run: second, messages: [
    { ...message, role: "user", id: "u1", content: "first question" },
    { ...message, role: "user", id: "u2", run_id: "second", content: "second question" },
  ] });
  assert.equal(html.split(url).length - 1, 1);
  assert.ok(html.indexOf("first question") < html.indexOf(url) && html.indexOf(url) < html.indexOf("second question"));
  assert.ok(html.includes(payload.sha256));
  assert.doesNotMatch(html, /正在读取文件/);
});

test("only the latest published snapshot opens and takes precedence over fenced previews", () => {
  const run = buildRunHistory("first", "completed", [event(), event({ id: "art_2" }, 2)]);
  const html = render(ChatWorkspace, { draft: "", run, messages: [message] });
  assert.ok(html.includes(url) && html.includes("art_2"));
  assert.equal(html.match(/正在读取文件/g)?.length, 1);
  assert.doesNotMatch(html, /data:image\/svg/);
  for (const size of [0, previewLimit + 1]) {
    const [file] = runArtifacts("first", [event({ size })]);
    const card = render(ArtifactCard, { file, expand: true });
    assert.ok(card.includes(url) && card.includes(size ? "超过 1 MiB" : "空文件"));
    assert.doesNotMatch(card, /正在读取文件/);
  }
});

test("only completed assistant SVG and HTML fences use isolated previews", () => {
  assert.match(render(ChatMessage, { message }), /<img [^>]+src="data:image\/svg\+xml/);
  const fragment = render(ChatMessage, { message: { ...message, content: "```svg\n<svg/>\n```" } });
  assert.match(fragment, /%3Csvg%20xmlns%3D/);
  const content = "```html\n<script>alert(1)</script><p>Hello</p>\n```";
  const html = render(ChatMessage, { message: { ...message, content } });
  assert.match(html, /<iframe [^>]*sandbox=""/);
  assert.doesNotMatch(html, /allow-scripts|<script>/);
  for (const update of [{ status: "streaming" }, { status: "failed" }, { content: "```python\nprint(1)\n```" }]) {
    const plain = render(ChatMessage, { message: { ...message, ...update } });
    assert.match(plain, /<pre><code/);
    assert.doesNotMatch(plain, /<iframe|<img/);
  }
});

test("preview fetch checks the exact bytes, size, UTF-8, cancellation signal and HTTP errors", async t => {
  const [file] = runArtifacts("first", [event()]);
  const controller = new AbortController();
  let response;
  const fetch = t.mock.method(globalThis, "fetch", async (path, options) => {
    assert.equal(path, url);
    assert.equal(options.signal, controller.signal);
    assert.equal(options.redirect, "error");
    return response;
  });
  const read = (body, update = {}) => {
    response = body instanceof Response ? body : new Response(body);
    return readArtifact({ ...file, ...update }, controller.signal);
  };
  await assert.rejects(read(svg, { size: previewLimit + 1 }), /文件过大/);
  assert.equal(fetch.mock.callCount(), 0);
  assert.equal(await read(svg), svg);
  await assert.rejects(read(svg.slice(1)), /大小/);
  await assert.rejects(read(new Response(svg, { headers: { "Content-Length": "1" } })), /大小/);
  if (globalThis.crypto?.subtle) await assert.rejects(read(svg.replace("水", "火")), /校验/);
  const invalid = Buffer.from([255]);
  await assert.rejects(read(invalid, { size: invalid.length, sha256: digest(invalid) }), /UTF-8/);
  await assert.rejects(read(new Response(null, { status: 404 })), /不可用/);
  await assert.rejects(read(new Response(null, { status: 409 })), /校验/);
});
