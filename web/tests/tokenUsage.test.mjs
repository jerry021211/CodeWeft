import assert from "node:assert/strict";
import { after, test } from "node:test";
import { mkdtempSync, rmdirSync, unlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { createRequire } from "node:module";
import { build } from "esbuild";

const directory = mkdtempSync(join(tmpdir(), "codeagent-token-usage-"));
const bundle = join(directory, "usage.cjs");
await build({ stdin: { contents: `export * from './src/components/TokenUsagePanel';
export { createElement } from 'react'; export { renderToStaticMarkup } from 'react-dom/server';`, resolveDir: resolve(".") },
  tsconfig: "tsconfig.app.json", bundle: true, platform: "node", format: "cjs", outfile: bundle });
const { TokenUsagePanel, createElement, renderToStaticMarkup } = createRequire(import.meta.url)(bundle);
after(() => { unlinkSync(bundle); rmdirSync(directory); });
const render = props => renderToStaticMarkup(createElement(TokenUsagePanel, props));
test("run usage shows the current single-agent total", () => {
  const run = { runId: "single", events: [], usage: { total_tokens: 7 }, usageByCall: [] };
  assert.match(render({ run }), /本轮累计/);
  assert.match(render({ run }), />7</);
});
