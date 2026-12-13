export type Decision = "SAVE" | "ANALYSE" | "COMMENT_DRAFT" | "SKIP";

export interface Campaign {
  id: number;
  name: string;
  niche: string;
  keywords: string[];
  status: "idle" | "running" | "paused" | "stopped";
  agent_state: string;
  agent_state_detail: string | null;
  niche_profile: Record<string, unknown>;
  search_queries: string[];
  active_sample_id: number | null;
  last_session_finished_at: string | null;
  created_at: string;
}

export interface Sample {
  id: number;
  youtube_video_id: string;
  url: string;
  title: string | null;
  channel_title: string | null;
  status: "pending" | "analysed" | "failed";
  analysis: Record<string, unknown>;
  error: string | null;
  transcript_available: boolean;
  created_at: string;
}

export interface AgentSettings {
  timezone: string;
  operating_start_hour: number;
  operating_end_hour: number;
  operating_days: number[];
  session_interval_minutes: number;
  daily_session_limit: number;
  daily_discovery_limit: number;
  daily_analysis_limit: number;
  daily_watch_limit: number;
  daily_youtube_quota_units: number;
  queries_per_session: number;
  results_per_query: number;
  analyses_per_session: number;
  min_relevance_to_analyse: number;
  watch_enabled: boolean;
  watch_seconds_per_video: number;
  frames_per_video: number;
  max_video_minutes_to_watch: number;
  device_navigation_enabled: boolean;
  device_read_transcript: boolean;
  device_search_enabled: boolean;
  watch_full_video: boolean;
  comment_drafts_enabled: boolean;
  daily_comment_post_limit: number;
  daily_app_lookup_limit: number;
  ad_skip_after_seconds: number;
  ads_watched_in_full_per_10: number;
  suggestions_when_quota_out: boolean;
  skip_shorts: boolean;
  english_only: boolean;
  nexlev_discovery: boolean;
  daily_nexlev_searches: number;
  daily_nexlev_similar: number;
  suggestions_every_session: boolean;
  /** DeviceFarm phone for this campaign; null/"" = any free phone */
  phone_id: string | null;
}

export interface Phone {
  id: string;
  name: string | null;
  brand: string | null;
  model: string | null;
  android: string | null;
  status: string | null;
  in_use_by_run: boolean;
}

export interface PhonesResponse {
  phones: Phone[];
  default_phone_id: string | null;
  error: string | null;
}

export interface CampaignDetail {
  campaign: Campaign;
  settings: AgentSettings;
  active_sample: Sample | null;
  stats: {
    discovered: number;
    awaiting_triage: number;
    selected_for_analysis: number;
    analysed: number;
    saved: number;
    analyse: number;
    comment_draft: number;
    skipped: number;
    errors: number;
    drafts_pending: number;
  };
  today: {
    sessions: number;
    discovered: number;
    analysed: number;
    watched: number;
    youtube_units: number;
    limits: { sessions: number; discovered: number; analysed: number; watched: number; youtube_units: number };
  };
}

export interface Analysis {
  id: number;
  stage: "triage" | "full";
  decision: Decision;
  relevance_score: number | null;
  quality_score: number | null;
  similarity_score: number | null;
  audience_interest_score: number | null;
  novelty_score: number | null;
  offers_something_new: boolean | null;
  deserves_further_analysis: boolean | null;
  explanation: string;
  summary: string | null;
  key_topics: string[];
  discussion_points: string[];
  insights: string[];
  watched_on_device: boolean;
  watch_seconds: number;
  frames_analysed: number;
  watch_notes: string | null;
  created_at: string;
}

export interface Video {
  id: number;
  youtube_video_id: string;
  url: string;
  title: string;
  channel_title: string | null;
  thumbnail_url: string | null;
  published_at: string | null;
  duration_seconds: number | null;
  view_count: number | null;
  like_count: number | null;
  comment_count: number | null;
  search_query: string | null;
  app_search_rank: number | null;
  discovered_via: "api" | "app" | "suggested" | "nexlev";
  relevance_score: number | null;
  triage_reason: string | null;
  status: string;
  decision: Decision | null;
  error: string | null;
  discovered_at: string;
  processed_at: string | null;
  latest_analysis: Analysis | null;
}

export interface Draft {
  id: number;
  video_id: number;
  text: string;
  rationale: string | null;
  status: "pending" | "approved" | "rejected" | "posted";
  reviewer_note: string | null;
  created_at: string;
  reviewed_at: string | null;
  posted_at: string | null;
  posted_comment_id: string | null;
  posted_channel_title: string | null;
  post_error: string | null;
  video_title: string | null;
  video_url: string | null;
  comment_url: string | null;
}

export interface YouTubeAccount {
  configured: boolean;
  connected: boolean;
  channel_id: string | null;
  channel_title: string | null;
  connected_at: string | null;
  last_error: string | null;
  redirect_uri: string;
}

export interface NexLevAccount {
  connected: boolean;
  using: "mcp" | "api" | "none";
  api_key_set: boolean;
  connected_at: string | null;
  expires_at: string | null;
  last_error: string | null;
  redirect_uri: string;
}

export interface ResearchSession {
  id: number;
  trigger: string;
  status: string;
  started_at: string;
  finished_at: string | null;
  queries_used: string[];
  videos_discovered: number;
  videos_analysed: number;
  videos_watched: number;
  videos_saved: number;
  videos_skipped: number;
  drafts_created: number;
  youtube_quota_units: number;
  claude_input_tokens: number;
  claude_output_tokens: number;
  summary: string | null;
  error: string | null;
}

export interface Activity {
  id: number;
  session_id: number | null;
  level: "info" | "warning" | "error";
  event: string;
  message: string;
  created_at: string;
}

export interface DailyReport {
  date: string;
  sessions: number;
  failed_sessions: number;
  discovered: number;
  analysed: number;
  watched: number;
  saved: number;
  analyse: number;
  comment_drafts: number;
  skipped: number;
  youtube_quota_units: number;
  claude_input_tokens: number;
  claude_output_tokens: number;
  top_saved: { id: number; title: string; url: string }[];
}

export interface Device {
  id: number;
  provider: string;
  name: string;
  adb_address: string | null;
  status: "unknown" | "connected" | "disconnected" | "not_configured" | "error";
  model: string | null;
  android_version: string | null;
  last_seen_at: string | null;
  last_checked_at: string | null;
  last_error: string | null;
}

export interface Status {
  integrations: {
    claude_configured: boolean;
    claude_model: string;
    youtube_configured: boolean;
    device_configured: boolean;
    transcript_provider: string;
  };
  device: Device | null;
}

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

export async function api<T>(path: string, init?: { method?: string; body?: unknown }): Promise<T> {
  const res = await fetch(`/api${path}`, {
    method: init?.method ?? "GET",
    headers: init?.body !== undefined ? { "content-type": "application/json" } : undefined,
    body: init?.body !== undefined ? JSON.stringify(init.body) : undefined,
    cache: "no-store",
  });
  const text = await res.text();
  const data = text ? JSON.parse(text) : null;
  if (!res.ok) {
    const detail = data?.detail;
    const message = Array.isArray(detail)
      ? detail.map((d: { msg?: string }) => d.msg).join("; ")
      : (detail ?? `Request failed (${res.status})`);
    throw new ApiError(res.status, String(message));
  }
  return data as T;
}

export function compact(n: number | null | undefined): string {
  if (n == null) return "—";
  return new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 1 }).format(n);
}

export function when(iso: string | null | undefined): string {
  if (!iso) return "—";
  return new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

export function duration(seconds: number | null | undefined): string {
  if (seconds == null) return "—";
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}` : `${m}:${String(s).padStart(2, "0")}`;
}
