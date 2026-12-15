export type Identifier = string;
export type ApprovalMode = "ask" | "auto" | "full";

export type Attachment = { name: string; media_type: string; data: string };

export type ModelServiceName = "chat" | "speech" | "embedding";
export type ModelService = { model: string; base_url: string; has_api_key: boolean };
export type ModelSettings = {
  revision: string;
  configured: boolean;
  services: {
    chat: ModelService & { protocol: "anthropic" | "openai_chat" | "openai_responses"; max_tokens: number; stream: boolean;
      input_modalities: string[] | null; reasoning_levels: string[]; reasoning_effort: string; token_parameter: "max_tokens" | "max_completion_tokens" };
    speech: ModelService & { enabled: boolean; language: string; timeout_seconds: number };
    embedding: ModelService & { enabled: boolean; dimensions: number; timeout_seconds: number; batch_size: number };
  };
};
export type ModelSettingsInput = {
  revision: string;
  services: { [K in ModelServiceName]: Omit<ModelSettings["services"][K], "has_api_key"> & { api_key: string | null } };
};

export type RunStatus =
  | "queued"
  | "running"
  | "waiting_approval"
  | "cancelling"
  | "completed"
  | "failed"
  | "cancelled"
  | "interrupted";

export type Conversation = {
  approval_mode?: ApprovalMode;
  id: Identifier;
  title: string;
  workspace: string;
  created_at: string;
  updated_at: string;
  archived_at?: string | null;
  last_message?: string | null;
  active_run_id?: Identifier | null;
  latest_run_id?: Identifier | null;
  run_status?: RunStatus | null;
  waiting_for_answer?: boolean;
  active_task_list_id?: Identifier | null;
};

export type TaskStatus =
  | "pending"
  | "in_progress"
  | "completed"
  | "failed"
  | "cancelled";

export type TaskRecord = {
  id: string;
  subject: string;
  description: string;
  activeForm?: string | null;
  owner?: string | null;
  status: TaskStatus;
  blocks: string[];
  blockedBy: string[];
  metadata: Record<string, unknown>;
};

export type TaskResource = {
  taskListId: string;
  task: TaskRecord;
  revision: number;
  createdAt: string;
  updatedAt: string;
};

export type TaskList = {
  id: string;
  workspace: string;
  name: string;
  scope: "conversation_private" | "workspace_shared";
  originConversationId?: string | null;
  revision: number;
  createdAt: string;
  updatedAt: string;
  archivedAt?: string | null;
};

export type MessageRole = "user" | "assistant" | "system";

export type Message = {
  id: Identifier;
  conversation_id: Identifier;
  role: MessageRole;
  content: string;
  created_at: string;
  run_id?: Identifier | null;
  status?: "streaming" | "complete" | "failed";
  metadata?: { read_only?: boolean; mode?: "normal" | "discuss"; web_search_enabled?: boolean; [key: string]: unknown };
};

export type TokenUsage = {
  model?: string | null;
  call_kind?: string | null;
  input_tokens?: number | null;
  output_tokens?: number | null;
  cache_creation_input_tokens?: number | null;
  cache_read_input_tokens?: number | null;
  prompt_input_tokens?: number | null;
  cache_hit_ratio?: number | null;
  total_tokens?: number | null;
  model_calls?: number | null;
  available_calls?: number | null;
  unavailable_calls?: number | null;
  estimated?: boolean;
  available?: boolean;
};

export type Run = {
  id: Identifier;
  conversation_id: Identifier;
  status: RunStatus;
  queue_position?: number | null;
  created_at: string;
  started_at?: string | null;
  completed_at?: string | null;
  error?: string | null;
  token_usage?: TokenUsage | null;
};

export type RunEvent = {
  id: Identifier;
  seq: number;
  type: string;
  occurred_at: string;
  conversation_id: Identifier;
  run_id: Identifier;
  agent_id: Identifier;
  parent_agent_id?: Identifier | null;
  iteration?: number | null;
  payload: Record<string, unknown>;
};

export type RuntimeConfig = {
  model?: string | null;
  workspace: string;
  max_tokens?: number | null;
  max_iterations?: number | null;
  planning_backend?: "tasks" | "todo";
  features?: Record<string, boolean>;
  reasoning_effort?: string;
  reasoning?: {
    supported_levels: string[];
    default_level: string | null;
    supports_disabled: boolean;
    source: string;
  };
};

export type McpTransport = "stdio" | "http";

export type McpServer = {
  name: string;
  transport: McpTransport;
  command: string;
  args: string[];
  cwd?: string | null;
  url: string;
  env_keys: string[];
  header_keys: string[];
  trusted: boolean;
  fingerprint: string;
  status: "awaiting_trust" | "not_connected" | "connecting" | "connected" | "disconnected" | "error";
  tool_count: number;
  error?: string | null;
  startup_timeout: number;
  call_timeout: number;
  browser_session_supported?: boolean;
  lifecycle?: "shared" | "execution";
};

export type McpConfig = {
  workspace: string;
  config_path: string;
  restart_required: boolean;
  servers: McpServer[];
};

export type SaveMcpServer = {
  fingerprint?: string;
  workspace: string;
  name: string;
  transport: McpTransport;
  command?: string;
  args?: string[];
  env?: Record<string, string>;
  cwd?: string;
  url?: string;
  headers?: Record<string, string>;
  startup_timeout?: number;
  call_timeout?: number;
  lifecycle?: "shared" | "execution";
};

export type WorkspaceEntry = {
  name: string;
  path: string;
  is_project: boolean;
};

export type WorkspaceListing = {
  current: string;
  parent?: string | null;
  roots: string[];
  entries: WorkspaceEntry[];
};

export type CreateRunResponse = {
  run_id: Identifier;
  status: RunStatus;
  queue_position?: number | null;
};

export type ApprovalDecision = "allow" | "deny";

export type Approval = {
  id: Identifier;
  run_id: Identifier;
  tool_name: string;
  summary: string;
  reason?: string | null;
  input?: unknown;
  status: "pending" | "allowed" | "denied" | "expired";
  requested_at?: string;
  resolved_at?: string | null;
  expires_at?: string | null;
  agent_id?: string | null;
  attempt_id?: string | null;
  tool_call_id?: string | null;
};

export type TodoStatus = "pending" | "in_progress" | "completed";

export type TodoItem = {
  id: string;
  content: string;
  status: TodoStatus;
};

export type PersonalTodoPlan = {
  conversation_id: string;
  owner_id: string;
  agent_id: string;
  parent_agent_id?: string | null;
  run_id: string;
  run_status?: RunStatus;
  todos: Array<Pick<TodoItem, "content" | "status">>;
  revision: number;
  updated_at: string;
};

export type PromptFragment = {
  name: string;
  source?: string;
  characters?: number;
  truncated?: boolean;
};

export type PromptTrace = {
  hash?: string;
  characters?: number;
  fragments: PromptFragment[];
};

export type ActionKind = "model" | "tool" | "subagent" | "recovery" | "context";
export type ActionStatus = "queued" | "waiting" | "running" | "completed" | "failed" | "blocked" | "cancelled" | "unknown";

export type RunAction = {
  id: string;
  call_id?: string;
  kind: ActionKind;
  title: string;
  subtitle?: string;
  status: ActionStatus;
  started_at?: string;
  completed_at?: string;
  input?: unknown;
  output?: unknown;
  error?: string;
  duration_ms?: number;
  agent_id?: string;
  parent_agent_id?: string | null;
  iteration?: number | null;
};

export type AgentNode = {
  id: string;
  parent_id?: string | null;
  label: string;
  status: ActionStatus;
  task?: string;
  runtime_status?: string;
  managed?: boolean;
  duration_ms?: number;
  result?: string;
};

export type RecoveryRecord = {
  id: string;
  reason: string;
  decision?: string;
  attempt?: number;
  delay_ms?: number;
  occurred_at: string;
  status: "retrying" | "recovered" | "failed";
};

export type ApiList<T> = T[] | { items: T[] } | { data: T[] };
export interface UserQuestion {
  id: string;
  run_id: string;
  question: string;
  options: string[];
  answer: string | null;
  status: "pending" | "answered" | "cancelled";
  created_at: string;
  resolved_at: string | null;
}
export type PlanDocument = {
  id: string; conversation_id: string; run_id: string; revision: number; title: string; markdown: string;
  status: string; content_hash: string; read_only: boolean; error?: string;
  execution_run_id?: string; team_run_id?: string;
  payload: { target: "single" | "team"; task_snapshot?: Array<{ task: { id: string; subject: string; description: string;
    blockedBy?: string[]; metadata?: { write_scopes?: string[]; validation_commands?: string[]; risk_level?: string } } }> };
};
export type PlanningSnapshot = {
  state: { mode: "off" | "planning"; target: "single" | "team"; active_plan_id?: string };
  plans: PlanDocument[];
};
export interface ScheduledTaskInput {
  name: string;
  workspace: string;
  prompt: string;
  kind: "once" | "interval";
  run_at: string;
  interval_seconds: number | null;
  read_only: boolean;
  enabled: boolean;
}

export interface ScheduledTask extends ScheduledTaskInput {
  id: string;
  next_run_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface ScheduleOccurrence {
  id: string;
  schedule_id: string;
  scheduled_at: string;
  claimed_at: string;
  status: "dispatching" | "submitted" | "skipped" | "failed" | "interrupted";
  run_status: string | null;
  error: string | null;
  conversation_id: string | null;
  run_id: string | null;
}
export type BrowserSession = {
  id: string;
  server: string;
  control: "agent" | "pausing" | "human" | "resuming" | "error" | "closing" | "closed";
  started: boolean;
  busy: boolean;
  headless: boolean;
  title: string;
  url: string;
  updated_at: number | null;
  error: string;
  idle_timeout_seconds: number;
};
