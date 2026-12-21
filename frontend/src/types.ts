export type AgentId = 'hermes' | 'mimo' | 'claude' | 'codex' | 'kimi';
export type ColorSchemeMode = 'system' | 'light' | 'dark';
export type DrawerTab = 'changes' | 'files' | 'preview';

export interface BrandMeta {
  id: AgentId;
  label: string;
  short_name: string;
  badge: string;
  accent: string;
  icon: string;
}

export interface AppConfig {
  version: string;
  mode: 'multi' | 'single';
  single_agent: string;
  default_agent: AgentId;
  brands: BrandMeta[];
}

export interface AgentCapabilities {
  models: boolean;
  effort: boolean;
  workspaces: boolean;
  rename: boolean;
  archive: boolean;
  pin: boolean;
  upload_file: boolean;
  upload_image: boolean;
  permission_modes?: string[];
  filters?: Array<{ id: string; label: string }>;
}

export interface AgentMeta extends BrandMeta {
  capabilities: AgentCapabilities;
  status: Record<string, unknown>;
}

export interface SessionSummary {
  id: string;
  title: string;
  source?: string;
  cwd: string;
  model: string;
  effort?: string;
  git_branch?: string;
  last_activity_at: number;
  message_count: number;
  pinned?: boolean;
  archived?: boolean;
  status?: 'running' | 'idle' | 'error';
  active_job_id?: string | null;
}

export interface FileRef {
  name: string;
  path: string;
  is_image?: boolean;
  ext?: string;
  size?: number;
}

export interface ToolCallItem {
  id?: string;
  name?: string;
  arguments?: unknown;
  status?: string;
  result?: string;
}

export interface ChatMessage {
  id: number | string;
  role: 'user' | 'assistant' | 'tool';
  content: string;
  reasoning?: string | null;
  tool_name?: string;
  tool_calls?: ToolCallItem[] | null;
  is_error?: boolean;
  files?: FileRef[];
  timestamp?: number | string | null;
  streaming?: boolean;
}

export interface SessionDetail {
  id: string;
  title: string;
  source?: string;
  cwd: string;
  model: string;
  effort?: string;
  git_branch?: string;
  permission_mode?: string;
  message_count: number;
  active_job_id?: string | null;
  status?: 'running' | 'idle' | 'error';
}

export interface ModelItem {
  id: string;
  key: string;
  model: string;
  label: string;
}

export interface ModelGroup {
  provider: string;
  name: string;
  models: ModelItem[];
}

export interface EffortOption {
  value: string;
  label: string;
}

export interface ModelsResponse {
  groups: ModelGroup[];
  default: string;
  current_model?: string;
  effort_levels: EffortOption[];
  efforts?: EffortOption[];
  current_effort?: string;
}

export interface WorkspaceOption {
  path: string;
  label: string;
}

export interface ChangedFile {
  path: string;
  abs_path: string;
  status: 'M' | 'A' | 'D' | 'R' | '?';
  additions: number;
  deletions: number;
  diff: string;
  truncated?: boolean;
}

export interface WorkspaceChanges {
  is_git: boolean;
  root: string;
  branch: string;
  files: ChangedFile[];
  summary: {
    files: number;
    additions: number;
    deletions: number;
  };
}

export interface FileTreeEntry {
  name: string;
  path: string;
  is_dir: boolean;
  size: number;
  ext: string;
  rel?: string;
}

export interface PreviewTarget {
  name: string;
  path: string;
  ext?: string;
}

export interface PendingAttachment {
  name: string;
  path: string;
  is_image: boolean;
  size: number;
}
