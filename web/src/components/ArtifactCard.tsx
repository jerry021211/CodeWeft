import { isValidElement, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronDown, Code2, Copy, Download, Eye, FileText } from "lucide-react";
import type { Components } from "react-markdown";
import { IconButton, Spinner } from "@/components/ui";
import { previewLimit, readArtifact, staticHtml, svgImage, type Artifact } from "@/lib/artifacts";
import { copyMessage } from "@/lib/messageActions";
import { cx } from "@/lib/utils";

type Format = "svg" | "html";

function Preview({ source, format, inline = false }: { source: string; format: Format; inline?: boolean }) {
  const [code, setCode] = useState(false);
  const [notice, setNotice] = useState("");
  const [failed, setFailed] = useState(false);
  const preview = useMemo(() => {
    if (format === "svg") return svgImage(source, inline);
    try {
      return typeof document === "undefined" ? "" : staticHtml(source);
    } catch {
      return null;
    }
  }, [source, format, inline]);
  const copy = () => copyMessage(source).then(() => setNotice("已复制源码"), () => setNotice("请在源码中手动复制"));
  return <>
    <div className="flex flex-wrap items-center gap-1 bg-surface-muted px-2 py-1 text-xs text-ink-muted">
      <button type="button" aria-pressed={!code} className="flex items-center gap-1 rounded-lg px-2 py-1.5 aria-pressed:bg-surface aria-pressed:text-ink aria-pressed:shadow-sm" onClick={() => setCode(false)}>
        <Eye className="size-3.5" />{format === "html" ? "静态预览" : "预览"}
      </button>
      <button type="button" aria-pressed={code} className="flex items-center gap-1 rounded-lg px-2 py-1.5 aria-pressed:bg-surface aria-pressed:text-ink aria-pressed:shadow-sm" onClick={() => setCode(true)}>
        <Code2 className="size-3.5" />源码
      </button>
      <span className="ml-1 text-[10px]">{format.toUpperCase()}</span>
      <span className="ml-auto" role="status">{notice}</span>
      <IconButton label="复制源码" className="size-8" onClick={copy}><Copy className="size-3.5" /></IconButton>
    </div>
    {code ? <pre className="scrollbar-thin max-h-[60vh] overflow-auto bg-code p-4 text-xs leading-relaxed text-code-ink"><code>{source}</code></pre>
      : failed || preview === null ? <div className="p-4 text-xs text-danger" role="alert">无法显示预览，请切换到源码检查文件。</div>
      : format === "html" ? <iframe title="HTML 静态预览" sandbox="" referrerPolicy="no-referrer" srcDoc={preview} className="block h-[min(60vh,30rem)] w-full border-0 bg-white" />
      : <img alt="SVG 预览" className="block max-h-[60vh] w-full bg-white object-contain" src={preview} onError={() => setFailed(true)} />}
  </>;
}

// Only complete assistant replies without a published file use inline previews.
export const previewComponents: Components = {
  pre({ children }) {
    if (isValidElement<{ className?: string; children?: string }>(children) && children.type === "code") {
      const format = children.props.className?.match(/^language-(svg|html)$/i)?.[1]?.toLowerCase();
      const text = children.props.children;
      if ((format === "svg" || format === "html") && typeof text === "string" && text.length <= previewLimit && text.trim() &&
        new TextEncoder().encode(text).length <= previewLimit) {
        return <div className="my-3 overflow-hidden rounded-xl border border-line">
          <Preview source={text} format={format} inline />
        </div>;
      }
    }
    return <pre>{children}</pre>;
  },
};

function Snapshot({ file, format }: { file: Artifact; format: Format }) {
  const result = useQuery({
    queryKey: ["artifact", file.url, file.sha256],
    queryFn: ({ signal }) => readArtifact(file, signal),
    staleTime: Infinity, gcTime: 0, retry: false,
  });
  if (result.isPending) return <div role="status" className="flex items-center justify-center gap-2 p-6 text-xs text-ink-muted"><Spinner />正在读取文件…</div>;
  if (result.isError) return <div role="alert" className="p-3 text-xs text-danger">预览失败，{result.error.message}
    <button type="button" onClick={() => void result.refetch()} className="ml-2 text-accent">重试</button></div>;
  if (!result.data.trim()) return <div className="p-3 text-xs text-ink-muted">文件内容为空。</div>;
  return <Preview source={result.data} format={format} />;
}

export function ArtifactCard({ file, expand }: { file: Artifact; expand: boolean }) {
  const [expanded, setExpanded] = useState<boolean>();
  const format = file.mime === "image/svg+xml" ? "svg" : file.mime === "text/html" ? "html" : undefined;
  const available = format && file.size > 0 && file.size <= previewLimit;
  const open = available && (expanded ?? expand);
  const size = file.size.toLocaleString("zh-CN");
  return <section className="overflow-hidden rounded-2xl border border-line bg-surface shadow-sm" aria-label={`交付文件 ${file.name}`}>
    <div className="flex items-center gap-2 px-3 py-2.5">
      <span className="grid size-9 shrink-0 place-items-center rounded-xl bg-accent/10 text-accent"><FileText className="size-5" /></span>
      <div className="min-w-0 flex-1">
        <div className="truncate text-sm font-medium text-ink" title={file.name}><bdi>{file.name}</bdi></div>
        <div className="flex flex-wrap gap-x-2 text-[11px] text-ink-muted">
          <span>{size} B</span>
          <details className="min-w-0">
            <summary className="cursor-pointer">SHA-256</summary>
            <div className="break-all font-mono">{file.sha256}</div>
          </details>
          {!file.size ? <span>空文件</span> : format && !available && <span>超过 1 MiB，请下载查看</span>}
        </div>
      </div>
      {available && <button type="button" aria-expanded={open} onClick={() => setExpanded(!open)}
        className="flex items-center gap-1 rounded-lg px-2 py-1.5 text-xs text-ink-muted hover:bg-surface-strong">
        {open ? "收起" : "预览"}<ChevronDown className={cx("size-3.5", open && "rotate-180")} />
      </button>}
      <a aria-label={`下载 ${file.name}`} href={file.url} download={file.name}
        className="inline-flex items-center gap-1 rounded-lg bg-accent/10 px-2 py-2 text-xs font-medium text-accent hover:bg-accent/20">
        <Download className="size-4" /><span className="hidden sm:inline">下载</span>
      </a>
    </div>
    {open && format && <Snapshot file={file} format={format} />}
  </section>;
}
