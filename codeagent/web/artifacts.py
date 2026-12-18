"""Immutable, run-scoped file deliveries for the local workbench."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import mimetypes
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote
from uuid import uuid4
from xml.parsers import expat

from codeagent.events import EventEmitter
from codeagent.tools.base import ToolDefinition, ToolOutput, parameter_error
from codeagent.tools.read import read_workspace_snapshot
from codeagent.tools.workspace import WorkspaceGuard

if TYPE_CHECKING:
    from codeagent.web.storage import SQLiteRepository


ARTIFACT_SCHEMA = """
CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    mime TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    content BLOB NOT NULL,
    UNIQUE(run_id, name, sha256)
);
"""

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_RUN_BYTES = 64 * 1024 * 1024
MAX_RUN_FILES = 20


def _validate_svg(data: bytes) -> None:
    # Check structure without building a tree, resolving entities or claiming
    # to have performed a visual inspection.
    parser = expat.ParserCreate(encoding="UTF-8", namespace_separator=" ")

    def root(name, attrs):
        if name != "http://www.w3.org/2000/svg svg":
            raise ValueError('Standalone SVG requires <svg xmlns="http://www.w3.org/2000/svg"> as its root.')
        parser.StartElementHandler = None

    def reject_doctype(*args):
        raise ValueError("SVG documents with a DOCTYPE cannot be delivered.")

    parser.StartElementHandler = root
    parser.StartDoctypeDeclHandler = reject_doctype
    try:
        parser.Parse(data, True)
    except expat.ExpatError as exc:
        raise ValueError(f"Invalid SVG XML at line {exc.lineno}, column {exc.offset}.") from exc


def _check_delivery_path(path: Path, guard: WorkspaceGuard) -> None:
    parts = path.relative_to(guard.root).parts
    if any(":" in part or part.casefold() in {".git", ".ssh", ".aws", ".codeagent"}
           for part in parts):
        raise ValueError("Cannot deliver private workspace files.")
    name = path.name.casefold()
    if (name == ".env" or name.startswith(".env.") or name in {".npmrc", ".netrc", "id_rsa", "id_ed25519"}
            or path.suffix.lower() in {".pem", ".key", ".pfx", ".p12", ".db", ".sqlite", ".sqlite3"}
            or any(ord(c) < 32 for c in name)):
        raise ValueError("Cannot deliver sensitive files or invalid filenames.")


def _snapshot(guard: WorkspaceGuard, file_path: str) -> tuple[str, str, bytes]:
    path, data = read_workspace_snapshot(
        guard, file_path, max_bytes=MAX_FILE_BYTES, check_path=lambda path: _check_delivery_path(path, guard),
    )
    if path.suffix.lower() == ".svg":
        _validate_svg(data)
        mime = "image/svg+xml"
    else:
        mime = mimetypes.guess_type("file" + path.suffix.lower())[0] or "application/octet-stream"
    return path.name, mime, data


@dataclass(frozen=True, slots=True)
class RegisterArtifactTool:
    repository: SQLiteRepository
    guard: WorkspaceGuard
    emitter: EventEmitter

    definition = ToolDefinition(
        name="register_artifact",
        description=(
            "写入文件后，用此工具将工作区交付文件保存为本轮可下载的不可变快照。"
            "自动显示文件卡片，无需在回复中重复整份源码。支持 SVG 和 HTML 预览。"
            "SVG 会检查 XML 结构和独立文档命名空间，不代表已检查画面。"
            "每个文件最多 16 MiB，每轮最多 20 份共 64 MiB。"
        ),
        input_schema={
            "type": "object",
            "properties": {"file_path": {"type": "string", "description": "要交付的工作区文件路径"}},
            "required": ["file_path"],
            "additionalProperties": False,
        },
    )

    def run(self, file_path: str = "") -> ToolOutput:
        if not isinstance(file_path, str) or not file_path.strip():
            return parameter_error("Provide a file_path.", "register_artifact:file_path")
        try:
            name, mime, data = _snapshot(self.guard, file_path)
        except ValueError as exc:
            return ToolOutput(f"Error: {exc}", status="error")
        except (OSError, RuntimeError):
            return ToolOutput("Error: Cannot read the workspace file.", status="error")
        digest = sha256(data).hexdigest()
        ctx = self.emitter.context
        with self.repository._transaction(immediate=True) as conn:
            run = self.repository.get_run(ctx.run_id)
            if (not run or run.conversation_id != ctx.conversation_id
                    or run.status != "running" or run.cancel_requested_at is not None):
                return ToolOutput("Error: No active run for this conversation.", status="error")
            if ctx.agent_id != "agent_root" or run.metadata.get("read_only") or run.metadata.get("plan_mode"):
                return ToolOutput("Blocked: File delivery requires a writable root run.", status="blocked")
            prior = conn.execute(
                "SELECT id FROM artifacts WHERE run_id=? AND name=? AND sha256=?",
                (ctx.run_id, name, digest),
            ).fetchone()
            receipt = dict(id=prior["id"] if prior else "artifact_" + uuid4().hex,
                           conversation_id=ctx.conversation_id, run_id=ctx.run_id,
                           name=name, mime=mime, size=len(data), sha256=digest)
            if not prior:
                count, used = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(size), 0) FROM artifacts WHERE run_id=?", (ctx.run_id,),
                ).fetchone()
                if count >= MAX_RUN_FILES or used + len(data) > MAX_RUN_BYTES:
                    return ToolOutput("Error: Delivery limit reached for this run.", status="error")
                conn.execute(
                    "INSERT INTO artifacts(id,run_id,name,mime,size,sha256,content) "
                    "VALUES(:id,:run_id,:name,:mime,:size,:sha256,:content)", {**receipt, "content": data},
                )
                # The durable Web emitter uses the repository's nested savepoint.
                # An event failure must roll back the corresponding snapshot.
                self.emitter.emit("artifact.registered", receipt)
        return ToolOutput(json.dumps(receipt, ensure_ascii=False))


def artifact_router(repository: SQLiteRepository):
    from fastapi import APIRouter, HTTPException, Response

    router = APIRouter()

    @router.get("/api/conversations/{conversation_id}/runs/{run_id}/artifacts/{artifact_id}")
    def download(conversation_id: str, run_id: str, artifact_id: str):
        with repository._transaction() as conn:
            row = conn.execute(
                "SELECT a.name, a.content, a.sha256 FROM artifacts a JOIN runs r ON a.run_id=r.id "
                "WHERE r.conversation_id=? AND r.id=? AND a.id=?", (conversation_id, run_id, artifact_id),
            ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Artifact not found.")
        if sha256(row["content"]).hexdigest() != row["sha256"]:
            raise HTTPException(status_code=409, detail="Artifact integrity check failed.")
        return Response(row["content"], media_type="application/octet-stream", headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(row["name"], safe=""),
            "Content-Security-Policy": "sandbox; default-src 'none'",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        })

    return router
