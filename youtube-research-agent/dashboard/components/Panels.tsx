"use client";

import { useEffect, useState } from "react";

import {
  api,
  compact,
  duration,
  when,
  type Activity,
  type AgentSettings,
  type DailyReport,
  type Decision,
  type Draft,
  type PhonesResponse,
  type NexLevAccount,
  type YouTubeAccount,
  type ResearchSession,
  type Video,
} from "@/lib/api";

function useData<T>(path: string, tick: number): [T | null, string | null, () => void] {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [local, setLocal] = useState(0);
  useEffect(() => {
    let alive = true;
    api<T>(path)
      .then((d) => alive && (setData(d), setError(null)))
      .catch((e: Error) => alive && setError(e.message));
    return () => {
      alive = false;
    };
  }, [path, tick, local]);
  return [data, error, () => setLocal((n) => n + 1)];
}

const DECISION_LABEL: Record<Decision, string> = {
  SAVE: "Save",
  ANALYSE: "Analyse",
  COMMENT_DRAFT: "Comment draft",
  SKIP: "Skip",
};

function DecisionBadge({ d }: { d: Decision | null }) {
  if (!d) return <span className="badge">pending</span>;
  return <span className={`badge d-${d.toLowerCase()}`}>{DECISION_LABEL[d]}</span>;
}

// --------------------------------------------------------------------------
export function VideosPanel({ campaignId, tick }: { campaignId: number; tick: number }) {
  const [filter, setFilter] = useState<string>("");
  const [open, setOpen] = useState<number | null>(null);
  const qs = filter
    ? filter.startsWith("status:")
      ? `?status=${filter.slice(7)}`
      : `?decision=${filter}`
    : "";
  const [videos, error] = useData<Video[]>(`/campaigns/${campaignId}/videos${qs}${qs ? "&" : "?"}limit=100`, tick);

  return (
    <div>
      <div className="filters">
        {[
          ["", "All"],
          ["SAVE", "Saved"],
          ["ANALYSE", "Analyse"],
          ["COMMENT_DRAFT", "Comment draft"],
          ["SKIP", "Skipped"],
          ["status:selected", "Queued for analysis"],
          ["status:discovered", "Awaiting triage"],
          ["status:error", "Errors"],
        ].map(([value, label]) => (
          <button key={value} className={filter === value ? "chip active" : "chip"} onClick={() => setFilter(value)}>
            {label}
          </button>
        ))}
      </div>
      {error && <p className="error-text">{error}</p>}
      {videos && videos.length === 0 && <p className="muted">No videos yet.</p>}
      <ul className="videos">
        {videos?.map((v) => {
          const a = v.latest_analysis;
          return (
            <li key={v.id} className="video">
              <div className="video-head" onClick={() => setOpen(open === v.id ? null : v.id)}>
                {v.thumbnail_url ? (
                  // eslint-disable-next-line @next/next/no-img-element
                  <img src={v.thumbnail_url} alt="" width={120} height={68} loading="lazy" />
                ) : (
                  <div className="thumb-placeholder" />
                )}
                <div className="video-main">
                  <a href={v.url} target="_blank" rel="noreferrer" onClick={(e) => e.stopPropagation()}>
                    {v.title}
                  </a>
                  <div className="small muted">
                    {v.channel_title} · {when(v.published_at)} · {duration(v.duration_seconds)} · {compact(v.view_count)} views ·{" "}
                    {compact(v.like_count)} likes · {compact(v.comment_count)} comments
                  </div>
                  <div className="small">
                    {v.relevance_score != null && <>Relevance {Math.round(v.relevance_score)}/100 · </>}
                    {a ? a.explanation.slice(0, 220) : (v.triage_reason ?? v.error ?? "Not analysed yet")}
                  </div>
                </div>
                <div className="video-side">
                  <DecisionBadge d={v.decision} />
                  {a?.watched_on_device && <span className="small muted">watched {a.watch_seconds}s</span>}
                </div>
              </div>
              {open === v.id && a && (
                <div className="video-detail">
                  {a.stage === "full" && (
                    <div className="scores small">
                      <span>Relevance {a.relevance_score ?? "—"}/10</span>
                      <span>Quality {a.quality_score ?? "—"}/10</span>
                      <span>Similarity {a.similarity_score ?? "—"}/10</span>
                      <span>Audience interest {a.audience_interest_score ?? "—"}/10</span>
                      <span>Novelty {a.novelty_score ?? "—"}/10</span>
                      <span>{a.offers_something_new ? "Offers something new" : "Mostly familiar"}</span>
                    </div>
                  )}
                  <p>{a.explanation}</p>
                  {a.summary && <p className="muted">{a.summary}</p>}
                  <Lists a={[["Key topics", a.key_topics], ["Discussion points", a.discussion_points], ["Insights", a.insights]]} />
                  {a.watch_notes && <p className="small muted">Playback notes ({a.frames_analysed} frames): {a.watch_notes}</p>}
                  <p className="small muted">
                    {v.discovered_via === "app" ? "Found in the YouTube app" : v.discovered_via === "nexlev" ? "Found with NexLev" : "Found"} via “{v.search_query}”
                    {v.app_search_rank ? ` · #${v.app_search_rank} in YouTube app search` : ""} · discovered{" "}
                    {when(v.discovered_at)}
                  </p>
                </div>
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

function Lists({ a }: { a: [string, string[]][] }) {
  return (
    <div className="lists">
      {a
        .filter(([, items]) => items.length > 0)
        .map(([title, items]) => (
          <div key={title}>
            <h4>{title}</h4>
            <ul className="small">
              {items.map((x, i) => (
                <li key={i}>{x}</li>
              ))}
            </ul>
          </div>
        ))}
    </div>
  );
}

// --------------------------------------------------------------------------
export function DraftsPanel({ campaignId, tick, onChange }: { campaignId: number; tick: number; onChange: () => void }) {
  const [status, setStatus] = useState<"pending" | "approved" | "rejected" | "posted">("pending");
  const [drafts, error, reload] = useData<Draft[]>(`/campaigns/${campaignId}/drafts?status=${status}`, tick);
  const [account, , reloadAccount] = useData<YouTubeAccount>("/youtube/account", tick);
  return (
    <div>
      <p className="small muted">
        Claude writes each draft after the video was watched, using the transcript, screenshots and the comments already
        on the video. Nothing is posted automatically: a comment goes up only when you press <b>Approve &amp; post</b>{" "}
        on it.
      </p>
      <YouTubeAccountCard account={account} onChange={reloadAccount} />
      <div className="filters">
        {(["pending", "approved", "posted", "rejected"] as const).map((s) => (
          <button key={s} className={status === s ? "chip active" : "chip"} onClick={() => setStatus(s)}>
            {s}
          </button>
        ))}
      </div>
      {error && <p className="error-text">{error}</p>}
      {drafts && drafts.length === 0 && <p className="muted">No {status} drafts.</p>}
      {drafts?.map((d) => (
        <DraftItem
          key={d.id}
          draft={d}
          account={account}
          onDone={() => {
            reload();
            onChange();
          }}
        />
      ))}
    </div>
  );
}

function YouTubeAccountCard({ account, onChange }: { account: YouTubeAccount | null; onChange: () => void }) {
  const [err, setErr] = useState<string | null>(null);
  if (!account) return null;
  if (!account.configured) {
    return (
      <div className="callout small">
        To post approved comments, set <code>GOOGLE_OAUTH_CLIENT_ID</code>, <code>GOOGLE_OAUTH_CLIENT_SECRET</code> and{" "}
        <code>TOKEN_ENCRYPTION_KEY</code>, with redirect URI <code>{account.redirect_uri}</code> (see the README).
      </div>
    );
  }
  return (
    <div className="callout small">
      {account.connected ? (
        <>
          Posting as <b>{account.channel_title}</b>.{" "}
          {account.last_error && <span className="error-text">{account.last_error} </span>}
          <button
            className="secondary"
            onClick={async () => {
              if (!confirm("Disconnect this YouTube channel? Approved comments can no longer be posted.")) return;
              await api("/youtube/account", { method: "DELETE" });
              onChange();
            }}
          >
            Disconnect
          </button>
        </>
      ) : (
        <>
          Connect your YouTube channel to post comments you approve.{" "}
          <button
            onClick={async () => {
              try {
                const { auth_url } = await api<{ auth_url: string }>("/youtube/connect", { method: "POST" });
                window.location.href = auth_url;
              } catch (e) {
                setErr((e as Error).message);
              }
            }}
          >
            Connect YouTube
          </button>
        </>
      )}
      {err && <p className="error-text">{err}</p>}
    </div>
  );
}

function NexLevAccountCard() {
  const [account, , reload] = useData<NexLevAccount>("/nexlev/account", 0);
  const [err, setErr] = useState<string | null>(null);
  if (!account) return null;
  const using =
    account.using === "mcp"
      ? "NexLev MCP with your NexLev account (your plan's MCP limits)"
      : account.using === "api"
        ? "the NexLev API key (its monthly quota)"
        : "no NexLev (YouTube Data API only)";
  return (
    <div className="callout small">
      Runs use <b>{using}</b>.{" "}
      {account.last_error && <span className="error-text">{account.last_error} </span>}
      {account.connected ? (
        <button
          type="button"
          className="secondary"
          onClick={async () => {
            if (!confirm("Disconnect NexLev? Runs then use the API key if one is set, else YouTube only.")) return;
            await api("/nexlev/account", { method: "DELETE" });
            reload();
          }}
        >
          Disconnect NexLev
        </button>
      ) : (
        <button
          type="button"
          onClick={async () => {
            try {
              const { auth_url } = await api<{ auth_url: string }>("/nexlev/connect", { method: "POST" });
              window.location.href = auth_url;
            } catch (e) {
              setErr((e as Error).message);
            }
          }}
        >
          Connect NexLev
        </button>
      )}
      {err && <p className="error-text">{err}</p>}
    </div>
  );
}

// Same limit as the server's (MAX_COMMENT_CHARS in youtube_routes.py).
const MAX_COMMENT_CHARS = 2000;

function DraftItem({
  draft,
  account,
  onDone,
}: {
  draft: Draft;
  account: YouTubeAccount | null;
  onDone: () => void;
}) {
  const [text, setText] = useState(draft.text);
  const [err, setErr] = useState<string | null>(draft.post_error);
  const [copied, setCopied] = useState(false);
  const [posting, setPosting] = useState(false);
  const editable = draft.status === "pending" || draft.status === "approved";
  const edited = text.trim() !== draft.text.trim();
  const tooLong = text.trim().length > MAX_COMMENT_CHARS;
  const canPost = !!account?.connected && text.trim().length > 0 && !tooLong;
  const post = async () => {
    const ok = confirm(
      `Post this ${edited ? "edited " : ""}comment publicly on YouTube as "${account?.channel_title}"?\n\n${text.trim()}\n\nVideo: ${draft.video_title}`,
    );
    if (!ok) return;
    setPosting(true);
    setErr(null);
    let saved = false;
    try {
      // Save the edit first, so it is kept even if posting fails.
      if (edited) {
        await api(`/drafts/${draft.id}`, { method: "PATCH", body: { text } });
        saved = true;
      }
      await api(`/drafts/${draft.id}/post`, { method: "POST", body: { text } });
      onDone();
    } catch (e) {
      setErr((e as Error).message + (saved ? " (your edit was saved)" : ""));
    } finally {
      setPosting(false);
    }
  };
  const review = async (action: "approve" | "reject" | "save") => {
    try {
      if (action === "save") await api(`/drafts/${draft.id}`, { method: "PATCH", body: { text } });
      else await api(`/drafts/${draft.id}/${action}`, { method: "POST", body: { text } });
      onDone();
    } catch (e) {
      setErr((e as Error).message);
    }
  };
  return (
    <div className="draft">
      <div className="small">
        <a href={draft.video_url ?? "#"} target="_blank" rel="noreferrer">
          {draft.video_title}
        </a>{" "}
        · {when(draft.created_at)}
      </div>
      {editable ? (
        <>
          <textarea value={text} onChange={(e) => setText(e.target.value)} rows={3} aria-label="Draft text" />
          <span className={tooLong ? "small error-text" : "small muted"}>
            {text.trim().length}/{MAX_COMMENT_CHARS} characters{edited ? " · edited" : ""}
          </span>
        </>
      ) : (
        <blockquote>{draft.text}</blockquote>
      )}
      {draft.rationale && <p className="small muted">Why: {draft.rationale}</p>}
      {err && <p className="error-text">{err}</p>}
      <div className="buttons">
        {(draft.status === "pending" || draft.status === "approved") && (
          <button
            onClick={post}
            disabled={!canPost || posting}
            title={account?.connected ? "Post this comment on YouTube" : "Connect your YouTube channel first"}
          >
            {posting ? "Posting…" : edited ? "Save edit & post" : "Approve & post"}
          </button>
        )}
        {draft.status === "posted" && (
          <span className="small">
            Posted as {draft.posted_channel_title} · {when(draft.posted_at)} ·{" "}
            <a href={draft.comment_url ?? "#"} target="_blank" rel="noreferrer">
              View on YouTube
            </a>
          </span>
        )}
        {draft.status === "pending" && (
          <>
            <button className="secondary" onClick={() => review("approve")}>
              Approve only
            </button>
            <button className="secondary" onClick={() => review("save")} disabled={!edited}>
              Save edit
            </button>
            <button className="danger" onClick={() => review("reject")}>
              Reject
            </button>
          </>
        )}
        {draft.status === "approved" && (
          <button className="secondary" onClick={() => review("save")} disabled={!edited}>
            Save edit
          </button>
        )}
        {draft.status === "approved" && (
          <button
            className="secondary"
            onClick={async () => {
              await navigator.clipboard.writeText(text.trim());
              setCopied(true);
            }}
          >
            {copied ? "Copied" : "Copy text"}
          </button>
        )}
      </div>
    </div>
  );
}

// --------------------------------------------------------------------------
export function HistoryPanel({ campaignId, tick }: { campaignId: number; tick: number }) {
  const [sessions, error] = useData<ResearchSession[]>(`/campaigns/${campaignId}/sessions?limit=100`, tick);
  return (
    <div className="table-wrap">
      {error && <p className="error-text">{error}</p>}
      <table>
        <thead>
          <tr>
            <th>#</th>
            <th>Started</th>
            <th>Status</th>
            <th className="num">Discovered</th>
            <th className="num">Analysed</th>
            <th className="num">Watched</th>
            <th className="num">Saved</th>
            <th className="num">Skipped</th>
            <th className="num">Drafts</th>
            <th className="num">YT units</th>
            <th>Queries / notes</th>
          </tr>
        </thead>
        <tbody>
          {sessions?.map((s) => (
            <tr key={s.id}>
              <td>{s.id}</td>
              <td>
                {when(s.started_at)}
                <div className="small muted">{s.trigger}</div>
              </td>
              <td>
                <span className={`badge s-${s.status}`}>{s.status}</span>
              </td>
              <td className="num">{s.videos_discovered}</td>
              <td className="num">{s.videos_analysed}</td>
              <td className="num">{s.videos_watched}</td>
              <td className="num">{s.videos_saved}</td>
              <td className="num">{s.videos_skipped}</td>
              <td className="num">{s.drafts_created}</td>
              <td className="num">{s.youtube_quota_units}</td>
              <td className="small">
                {s.queries_used.join(" · ")}
                {s.error && <div className="error-text">{s.error}</div>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {sessions && sessions.length === 0 && <p className="muted">No research sessions yet.</p>}
    </div>
  );
}

// --------------------------------------------------------------------------
export function ReportsPanel({ campaignId, tick }: { campaignId: number; tick: number }) {
  const [reports, error] = useData<DailyReport[]>(`/campaigns/${campaignId}/reports/daily?days=14`, tick);
  return (
    <div className="table-wrap">
      {error && <p className="error-text">{error}</p>}
      <table>
        <thead>
          <tr>
            <th>Date</th>
            <th className="num">Sessions</th>
            <th className="num">Discovered</th>
            <th className="num">Analysed</th>
            <th className="num">Watched</th>
            <th className="num">Saved</th>
            <th className="num">Analyse</th>
            <th className="num">Drafts</th>
            <th className="num">Skipped</th>
            <th className="num">YT units</th>
            <th className="num">Claude tokens (in / out)</th>
            <th>Top saved</th>
          </tr>
        </thead>
        <tbody>
          {reports?.map((r) => (
            <tr key={r.date}>
              <td>{r.date}</td>
              <td className="num">
                {r.sessions}
                {r.failed_sessions > 0 && <span className="error-text"> ({r.failed_sessions} failed)</span>}
              </td>
              <td className="num">{r.discovered}</td>
              <td className="num">{r.analysed}</td>
              <td className="num">{r.watched}</td>
              <td className="num">{r.saved}</td>
              <td className="num">{r.analyse}</td>
              <td className="num">{r.comment_drafts}</td>
              <td className="num">{r.skipped}</td>
              <td className="num">{compact(r.youtube_quota_units)}</td>
              <td className="num">
                {compact(r.claude_input_tokens)} / {compact(r.claude_output_tokens)}
              </td>
              <td className="small">
                {r.top_saved.map((t) => (
                  <div key={t.id}>
                    <a href={t.url} target="_blank" rel="noreferrer">
                      {t.title}
                    </a>
                  </div>
                ))}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

// --------------------------------------------------------------------------
export function ActivityPanel({ campaignId, tick }: { campaignId: number; tick: number }) {
  const [level, setLevel] = useState("");
  const [items, error] = useData<Activity[]>(
    `/campaigns/${campaignId}/activity?limit=200${level ? `&level=${level}` : ""}`,
    tick,
  );
  return (
    <div>
      <div className="filters">
        {[
          ["", "All"],
          ["warning", "Warnings"],
          ["error", "Errors"],
        ].map(([v, l]) => (
          <button key={v} className={level === v ? "chip active" : "chip"} onClick={() => setLevel(v)}>
            {l}
          </button>
        ))}
      </div>
      {error && <p className="error-text">{error}</p>}
      <ul className="log">
        {items?.map((a) => (
          <li key={a.id} className={`log-${a.level}`}>
            <span className="small muted">{when(a.created_at)}</span>{" "}
            <span className="badge">{a.event}</span> {a.message}
          </li>
        ))}
      </ul>
    </div>
  );
}

// --------------------------------------------------------------------------
const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

type NumKey = {
  [K in keyof AgentSettings]: AgentSettings[K] extends number ? K : never;
}[keyof AgentSettings];

const NUMBER_FIELDS: [NumKey, string][] = [
  ["operating_start_hour", "Operating hours start (0-23)"],
  ["operating_end_hour", "Operating hours end (0-23)"],
  ["session_interval_minutes", "Minutes between sessions"],
  ["daily_session_limit", "Daily session limit"],
  ["daily_discovery_limit", "Daily discovery limit (videos)"],
  ["daily_analysis_limit", "Daily analysis limit (videos)"],
  ["daily_watch_limit", "Daily device-watch limit (videos)"],
  ["daily_youtube_quota_units", "Daily YouTube quota budget (units)"],
  ["queries_per_session", "Search queries per session"],
  ["results_per_query", "Results per query"],
  ["analyses_per_session", "Analyses per session"],
  ["min_relevance_to_analyse", "Minimum relevance to analyse (0-100)"],
  ["watch_seconds_per_video", "Watch window per video (seconds)"],
  ["frames_per_video", "Screenshots per video"],
  ["max_video_minutes_to_watch", "Only watch videos shorter than (minutes)"],
  ["daily_comment_post_limit", "Max comments you can approve & post per day"],
  ["daily_app_lookup_limit", "Daily lookups of videos seen only in the app (≈101 quota units each)"],
  ["ad_skip_after_seconds", "Wait before skipping an ad (seconds after Skip appears, 0-60)"],
  ["ads_watched_in_full_per_10", "Ads played to the end, out of every 10 (0-10)"],
  ["daily_nexlev_searches", "Daily NexLev searches (no YouTube quota)"],
  ["daily_nexlev_similar", "Daily NexLev similar-video lookups for saved videos (10 NexLev quota each)"],
];

export function SettingsPanel({
  campaignId,
  settings,
  onSaved,
}: {
  campaignId: number;
  settings: AgentSettings;
  onSaved: () => void;
}) {
  const [form, setForm] = useState<AgentSettings>(settings);
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  return (
    <form
      className="settings"
      onSubmit={async (e) => {
        e.preventDefault();
        setErr(null);
        try {
          await api(`/campaigns/${campaignId}/settings`, { method: "PUT", body: form });
          setMsg("Saved");
          onSaved();
        } catch (e2) {
          setErr((e2 as Error).message);
        }
      }}
    >
      <SettingsFields form={form} setForm={setForm} />
      {err && <p className="error-text">{err}</p>}
      <div className="buttons">
        <button type="submit">Save settings</button>
        {msg && <span className="small muted">{msg}</span>}
      </div>
    </form>
  );
}

/** Every campaign setting, phone included: used by the Settings tab and the new-campaign form. */
export function SettingsFields({
  form,
  setForm,
}: {
  form: AgentSettings;
  setForm: (f: AgentSettings) => void;
}) {
  const [phones, setPhones] = useState<PhonesResponse | null>(null);
  useEffect(() => {
    api<PhonesResponse>("/phones")
      .then(setPhones)
      .catch((e) => setPhones({ phones: [], default_phone_id: null, error: (e as Error).message }));
  }, []);
  return (
    <>
      <label>
        Phone for this campaign&apos;s runs
        <select
          value={form.phone_id ?? ""}
          onChange={(e) => setForm({ ...form, phone_id: e.target.value })}
        >
          <option value="">Any free phone</option>
          {(phones?.phones ?? []).map((p) => (
            <option key={p.id} value={p.id}>
              {[p.name ?? p.id, [p.brand, p.model].filter(Boolean).join(" "), p.android, p.status]
                .filter(Boolean)
                .join(" · ")}
              {p.in_use_by_run ? " · in use by a run" : ""}
              {p.id === phones?.default_phone_id ? " · default" : ""}
            </option>
          ))}
          {form.phone_id && !(phones?.phones ?? []).some((p) => p.id === form.phone_id) ? (
            <option value={form.phone_id}>{form.phone_id} (not in the DeviceFarm list)</option>
          ) : null}
        </select>
        {phones?.error ? <small className="muted">Phone list unavailable: {phones.error}</small> : null}
      </label>
      <label>
        Time zone (IANA, e.g. Europe/London)
        <input value={form.timezone} onChange={(e) => setForm({ ...form, timezone: e.target.value })} />
      </label>
      <fieldset>
        <legend>Operating days</legend>
        {DAYS.map((d, i) => (
          <label key={d} className="check">
            <input
              type="checkbox"
              checked={form.operating_days.includes(i)}
              onChange={(e) =>
                setForm({
                  ...form,
                  operating_days: e.target.checked
                    ? [...form.operating_days, i].sort()
                    : form.operating_days.filter((x) => x !== i),
                })
              }
            />
            {d}
          </label>
        ))}
      </fieldset>
      <div className="settings-grid">
        {NUMBER_FIELDS.map(([key, label]) => (
          <label key={key}>
            {label}
            <input
              type="number"
              value={form[key]}
              onChange={(e) => setForm({ ...form, [key]: Number(e.target.value) })}
            />
          </label>
        ))}
      </div>
      <label className="check">
        <input
          type="checkbox"
          checked={form.watch_enabled}
          onChange={(e) => setForm({ ...form, watch_enabled: e.target.checked })}
        />
        Watch selected videos on the DeviceFarm phone (bounded research window, then playback is stopped)
      </label>
      <label className="check">
        <input
          type="checkbox"
          checked={form.watch_full_video}
          disabled={!form.watch_enabled}
          onChange={(e) => setForm({ ...form, watch_full_video: e.target.checked })}
        />
        Watch the whole video (up to the &quot;max video minutes&quot; limit) instead of a short window
      </label>
      <label className="check">
        <input
          type="checkbox"
          checked={form.device_search_enabled}
          onChange={(e) => setForm({ ...form, device_search_enabled: e.target.checked })}
        />
        Search each query in the YouTube app on the phone; the app&apos;s order decides what is analysed first
      </label>
      <label className="check">
        <input
          type="checkbox"
          checked={form.suggestions_when_quota_out}
          disabled={!form.watch_enabled}
          onChange={(e) => setForm({ ...form, suggestions_when_quota_out: e.target.checked })}
        />
        When the YouTube quota budget is used up, keep researching from YouTube&apos;s suggestions on the phone
        (no quota; uses phone minutes)
      </label>
      <label className="check">
        <input
          type="checkbox"
          checked={form.suggestions_every_session}
          disabled={!form.watch_enabled}
          onChange={(e) => setForm({ ...form, suggestions_every_session: e.target.checked })}
        />
        Follow YouTube&apos;s suggestions on the phone at the end of every session, with the analyses and watch
        time left (with NexLev, each pick is identified before the tap)
      </label>
      <label className="check">
        <input
          type="checkbox"
          checked={form.skip_shorts}
          onChange={(e) => setForm({ ...form, skip_shorts: e.target.checked })}
        />
        Skip Shorts (videos of 3 minutes or less, or tagged #shorts)
      </label>
      <label className="check">
        <input
          type="checkbox"
          checked={form.english_only}
          onChange={(e) => setForm({ ...form, english_only: e.target.checked })}
        />
        English videos only (YouTube&apos;s language for the video, or the title when YouTube gives none)
      </label>
      <label className="check">
        <input
          type="checkbox"
          checked={form.nexlev_discovery}
          onChange={(e) => setForm({ ...form, nexlev_discovery: e.target.checked })}
        />
        Also find videos with NexLev: its live YouTube search, and the breakout videos of channels already saved
        (no YouTube quota; needs the NexLev sign-in below, or NEXLEV_API_KEY on the worker)
      </label>
      <NexLevAccountCard />
      <label className="check">
        <input
          type="checkbox"
          checked={form.device_navigation_enabled}
          onChange={(e) => setForm({ ...form, device_navigation_enabled: e.target.checked })}
        />
        Let the phone tap and swipe to skip ads and close pop-ups (like, subscribe, comment and share are always blocked)
      </label>
      <label className="check">
        <input
          type="checkbox"
          checked={form.device_read_transcript}
          disabled={!form.device_navigation_enabled}
          onChange={(e) => setForm({ ...form, device_read_transcript: e.target.checked })}
        />
        Open the description and read the video&apos;s transcript on the phone
      </label>
      <label className="check">
        <input
          type="checkbox"
          checked={form.comment_drafts_enabled}
          onChange={(e) => setForm({ ...form, comment_drafts_enabled: e.target.checked })}
        />
        Generate comment drafts for human review (never posted automatically)
      </label>
    </>
  );
}
