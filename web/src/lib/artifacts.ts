import type { RunEvent } from "@/types/api";

export type Artifact = {
  id: string;
  name: string;
  mime: string;
  size: number;
  sha256: string;
  url: string;
};

export const previewLimit = 1024 * 1024;

export function runArtifacts(runId: string, events: RunEvent[]): Artifact[] {
  const files = new Map<string, Artifact>();
  for (const event of events) {
    if (event.type !== "artifact.registered" && event.type !== "artifact_registered") continue;
    const { id, name, mime, size, sha256, run_id, conversation_id } = event.payload ?? {};
    if (run_id !== runId || run_id !== event.run_id || conversation_id !== event.conversation_id ||
      typeof id !== "string" || ![id, run_id, conversation_id].every(value => typeof value === "string" && /^[a-zA-Z0-9_-]+$/.test(value)) ||
      typeof name !== "string" || !name || typeof mime !== "string" ||
      typeof size !== "number" || !Number.isSafeInteger(size) || size < 0 ||
      typeof sha256 !== "string" || !/^[a-f0-9]{64}$/.test(sha256) || files.has(id)) continue;
    // Never use a tool-provided path or download URL as a browser destination.
    files.set(id, { id, name, mime, size, sha256, url: `/api/conversations/${conversation_id}/runs/${run_id}/artifacts/${id}` });
  }
  return [...files.values()];
}

export async function readArtifact(file: Artifact, signal: AbortSignal) {
  if (file.size > previewLimit) throw new Error("文件过大，请下载查看。");
  const response = await fetch(file.url, { credentials: "same-origin", redirect: "error", signal });
  if (response.status === 409) throw new Error("文件校验失败。");
  if (!response.ok) throw new Error(response.status === 404 ? "此文件已不可用。" : "无法读取文件。");
  const length = response.headers.get("content-length");
  if (length !== null && Number(length) !== file.size) throw new Error("文件大小与记录不符。");
  const bytes = await response.arrayBuffer();
  if (bytes.byteLength !== file.size) throw new Error("文件大小与记录不符。");
  if (globalThis.crypto?.subtle) {
    const hash = await crypto.subtle.digest("SHA-256", bytes);
    const hex = Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, "0")).join("");
    if (hex !== file.sha256) throw new Error("文件校验失败。");
  }
  try {
    return new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes);
  } catch {
    throw new Error("预览需要 UTF-8 编码，请下载查看。");
  }
}

// SVG loaded as an image cannot run scripts, follow links or fetch resources.
export function svgImage(source: string, inline = false) {
  // HTML fragments may omit the namespace required for a standalone SVG.
  const svg = inline ? source.replace(/^(\s*<svg)(?=[\s/>])(?![^>]*\sxmlns\s*=)/, '$1 xmlns="http://www.w3.org/2000/svg"') : source;
  return "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svg.replace(/[\uD800-\uDFFF]/gu, "\uFFFD"));
}

const passiveTags = new Set((
  "style section nav header footer main aside article address h1 h2 h3 h4 h5 h6 p div ul ol li dl dt dd " +
  "table thead tbody tfoot col colgroup tr th td caption figure figcaption img picture pre code samp kbd " +
  "hr br wbr a blockquote q cite span time small strong b em i s del u mark sub sup abbr bdi bdo details " +
  "summary label input select option textarea button fieldset legend progress meter output"
).split(" "));

// Parse into an inert template. Exclude navigation, resource hints and active
// content before serialization, then render in an opaque, scriptless frame.
export function staticHtml(source: string) {
  const template = document.createElement("template");
  template.innerHTML = source;
  for (const el of template.content.querySelectorAll("*")) {
    if (el.namespaceURI === "http://www.w3.org/2000/svg" && el.localName === "svg" && template.content.contains(el)) {
      const img = template.content.ownerDocument.createElement("img");
      img.src = svgImage(new XMLSerializer().serializeToString(el));
      img.style.maxWidth = "100%";
      el.replaceWith(img);
      continue;
    }
    if (el.namespaceURI !== "http://www.w3.org/1999/xhtml" || !passiveTags.has(el.localName)) {
      // A named form control can shadow an instance's remove method.
      Element.prototype.remove.call(el);
      continue;
    }
    for (const attr of [...el.attributes]) {
      if (!/^(class|id|style|title|dir|lang|width|height|alt|colspan|rowspan|open|type|value)$/.test(attr.name) &&
        !(el.localName === "img" && attr.name === "src" && /^data:image\/(png|gif|jpeg|webp);base64,/i.test(attr.value))) {
        el.removeAttributeNode(attr);
      }
    }
  }
  const policy = "default-src 'none'; base-uri 'none'; form-action 'none'; style-src 'unsafe-inline'; img-src data:";
  return `<!doctype html><meta http-equiv="Content-Security-Policy" content="${policy}"><body inert>${template.innerHTML}</body>`;
}
