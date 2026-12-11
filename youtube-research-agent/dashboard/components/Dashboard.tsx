"use client";

import { useCallback, useEffect, useState } from "react";

import {
  api,
  compact,
  when,
  type Campaign,
  type AgentSettings,
  type CampaignDetail,
  type Device,
  type Status,
} from "@/lib/api";
import { ActivityPanel, DraftsPanel, HistoryPanel, ReportsPanel, SettingsFields, SettingsPanel, VideosPanel } from "./Panels";

const POLL_MS = 10_000;

type Tab = "videos" | "drafts" | "history" | "reports" | "activity" | "settings";

export default function Dashboard() {
  const [status, setStatus] = useState<Status | null>(null);
  const [campaigns, setCampaigns] = useState<Campaign[] | null>(null);
  const [selected, setSelected] = useState<number | null>(null);
  const [detail, setDetail] = useState<CampaignDetail | null>(null);
  const [tab, setTab] = useState<Tab>("videos");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [creating, setCreating] = useState(false);
  const [tick, setTick] = useState(0);

  const refresh = useCallback(async () => {
    try {
      const [s, list] = await Promise.all([api<Status>("/status"), api<Campaign[]>("/campaigns")]);
      setStatus(s);
      setCampaigns(list);
      const id = selected ?? list[0]?.id ?? null;
      if (id !== selected) setSelected(id);
      setDetail(id ? await api<CampaignDetail>(`/campaigns/${id}`) : null);
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    }
    setTick((t) => t + 1);
  }, [selected]);

  useEffect(() => {
    refresh();
    const t = setInterval(refresh, POLL_MS);
    return () => clearInterval(t);
  }, [refresh]);

  async function act(fn: () => Promise<unknown>) {
    setBusy(true);
    try {
      await fn();
      await refresh();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const c = detail?.campaign;

  return (
    <main className="page">
      <header className="topbar">
        <div>
          <h1>YouTube Niche Research Agent</h1>
          <p className="muted">The agent researches; it never likes or subscribes, and a comment is posted only when you approve it.</p>
        </div>
        <div className="topbar-right">
          {campaigns && campaigns.length > 0 && (
            <select
              aria-label="Campaign"
              value={selected ?? ""}
              onChange={(e) => {
                setSelected(Number(e.target.value));
                setDetail(null);
              }}
            >
              {campaigns.map((x) => (
                <option key={x.id} value={x.id}>
                  #{x.id} · {x.name}
                </option>
              ))}
            </select>
          )}
          <button className="secondary" onClick={() => setCreating(true)}>
            New campaign
          </button>
        </div>
      </header>

      {error && (
        <div className="banner error" role="alert">
          <span aria-hidden>⚠</span> {error}
          <button className="link" onClick={() => setError(null)}>
            Dismiss
          </button>
        </div>
      )}

      {status && <IntegrationBanner status={status} />}

      {(creating || (campaigns && campaigns.length === 0)) && (
        <NewCampaign
          onCancel={campaigns && campaigns.length > 0 ? () => setCreating(false) : undefined}
          onCreated={async (id) => {
            setCreating(false);
            setSelected(id);
            await refresh();
          }}
        />
      )}

      {detail && c && (
        <>
          <section className="grid-3">
            <DeviceCard device={status?.device ?? null} onCheck={() => act(() => api("/device/check", { method: "POST" }))} />
            <PhoneScreenCard />
            <AgentCard detail={detail} busy={busy} act={act} />
            <SampleCard detail={detail} act={act} />
          </section>

          <section className="tiles" aria-label="Totals">
            <Tile label="Videos discovered" value={detail.stats.discovered} />
            <Tile label="Videos analysed" value={detail.stats.analysed} />
            <Tile label="Saved" value={detail.stats.saved} />
            <Tile label="Worth analysing" value={detail.stats.analyse} />
            <Tile label="Skipped" value={detail.stats.skipped} />
            <Tile label="Drafts awaiting approval" value={detail.stats.drafts_pending} highlight={detail.stats.drafts_pending > 0} />
          </section>

          <section className="card">
            <h2>Today</h2>
            <div className="meters">
              <Meter label="Sessions" value={detail.today.sessions} max={detail.today.limits.sessions} />
              <Meter label="Discovered" value={detail.today.discovered} max={detail.today.limits.discovered} />
              <Meter label="Analysed" value={detail.today.analysed} max={detail.today.limits.analysed} />
              <Meter label="Watched on device" value={detail.today.watched} max={detail.today.limits.watched} />
              <Meter label="YouTube quota units" value={detail.today.youtube_units} max={detail.today.limits.youtube_units} />
            </div>
          </section>

          <nav className="tabs" role="tablist">
            {(
              [
                ["videos", "Videos"],
                ["drafts", `Comment drafts (${detail.stats.drafts_pending})`],
                ["history", "Research history"],
                ["reports", "Daily reports"],
                ["activity", "Activity log"],
                ["settings", "Settings"],
              ] as [Tab, string][]
            ).map(([key, label]) => (
              <button
                key={key}
                role="tab"
                aria-selected={tab === key}
                className={tab === key ? "tab active" : "tab"}
                onClick={() => setTab(key)}
              >
                {label}
              </button>
            ))}
          </nav>

          <section className="card">
            {tab === "videos" && <VideosPanel campaignId={c.id} tick={tick} />}
            {tab === "drafts" && <DraftsPanel campaignId={c.id} tick={tick} onChange={refresh} />}
            {tab === "history" && <HistoryPanel campaignId={c.id} tick={tick} />}
            {tab === "reports" && <ReportsPanel campaignId={c.id} tick={tick} />}
            {tab === "activity" && <ActivityPanel campaignId={c.id} tick={tick} />}
            {tab === "settings" && <SettingsPanel campaignId={c.id} settings={detail.settings} onSaved={refresh} />}
          </section>
        </>
      )}
    </main>
  );
}

function IntegrationBanner({ status }: { status: Status }) {
  const missing: string[] = [];
  if (!status.integrations.claude_configured) missing.push("ANTHROPIC_API_KEY");
  if (!status.integrations.youtube_configured) missing.push("YOUTUBE_API_KEY");
  if (!status.integrations.device_configured) missing.push("DEVICE_ADB_ADDRESS (optional; without it videos are analysed from metadata only)");
  if (missing.length === 0) return null;
  return (
    <div className="banner warning" role="status">
      <span aria-hidden>⚠</span> Not configured: {missing.join(", ")}. Set these in the backend environment.
    </div>
  );
}

const DEVICE_LABEL: Record<Device["status"], [string, string]> = {
  connected: ["good", "Connected"],
  disconnected: ["critical", "Disconnected"],
  error: ["critical", "Error"],
  unknown: ["neutral", "Not checked yet"],
  not_configured: ["warning", "Not configured"],
};

function StatusPill({ kind, label }: { kind: string; label: string }) {
  const icon = kind === "good" ? "●" : kind === "critical" ? "✕" : kind === "warning" ? "▲" : "○";
  return (
    <span className={`pill ${kind}`}>
      <span aria-hidden>{icon}</span> {label}
    </span>
  );
}

function DeviceCard({ device, onCheck }: { device: Device | null; onCheck: () => void }) {
  if (!device) return <div className="card">No device</div>;
  const [kind, label] = DEVICE_LABEL[device.status];
  return (
    <div className="card">
      <h2>Device</h2>
      <StatusPill kind={kind} label={label} />
      <dl className="kv">
        <dt>Provider</dt>
        <dd>{device.provider}</dd>
        <dt>ADB address</dt>
        <dd>{device.adb_address ?? "—"}</dd>
        <dt>Model</dt>
        <dd>{device.model ? `${device.model} · Android ${device.android_version ?? "?"}` : "—"}</dd>
        <dt>Last seen</dt>
        <dd>{when(device.last_seen_at)}</dd>
      </dl>
      {device.last_error && <p className="small muted">{device.last_error}</p>}
      <button className="secondary" onClick={onCheck}>
        Reconnect / check
      </button>
    </div>
  );
}

type Progress = { state: "queued" | "running" | "finished"; message: string; at: string; started_at: string } | null;

const PROGRESS_LABEL: Record<string, [string, string]> = {
  queued: ["warning", "Queued"],
  running: ["good", "Running now"],
  finished: ["neutral", "Last run"],
};

/** What the current run is doing, updated every 3 s. */
function RunProgress({ campaignId }: { campaignId: number }) {
  const [p, setP] = useState<Progress>(null);

  useEffect(() => {
    let stopped = false;
    const load = async () => {
      try {
        const next = await api<Progress>(`/campaigns/${campaignId}/progress`);
        if (!stopped) setP(next);
      } catch {
        /* the status banner already reports a backend problem */
      }
    };
    load();
    const t = setInterval(load, SCREEN_POLL_MS);
    return () => {
      stopped = true;
      clearInterval(t);
    };
  }, [campaignId]);

  if (!p) return null;
  const [kind, label] = PROGRESS_LABEL[p.state] ?? ["neutral", p.state];
  return (
    <div className="progress-line" aria-live="polite">
      <StatusPill kind={kind} label={label} />
      <span className="small">{p.message}</span>
      <span className="small muted">
        {p.state === "finished" ? `finished ${when(p.at)}` : `since ${when(p.started_at)}`}
      </span>
    </div>
  );
}

type ScreenInfo = { captured_at: string; transport: string | null } | null;

const SCREEN_POLL_MS = 3_000;
const LIVE_FOR_S = 60;

/** Latest screenshot the agent took on the phone (no extra phone usage). */
function PhoneScreenCard() {
  const [info, setInfo] = useState<ScreenInfo>(null);
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    let stopped = false;
    const load = async () => {
      try {
        const next = await api<ScreenInfo>("/device/screen/info");
        if (!stopped) setInfo(next);
      } catch {
        /* the status banner already reports a backend problem */
      }
      if (!stopped) setNow(Date.now());
    };
    load();
    const t = setInterval(load, SCREEN_POLL_MS);
    return () => {
      stopped = true;
      clearInterval(t);
    };
  }, []);

  const age = info ? Math.max(0, Math.round((now - Date.parse(info.captured_at)) / 1000)) : null;
  const live = age !== null && age <= LIVE_FOR_S;
  return (
    <div className="card">
      <h2>Phone screen</h2>
      {info ? (
        <>
          <StatusPill kind={live ? "good" : "neutral"} label={live ? "Live" : "Last seen"} />
          <p className="small muted">
            {age !== null && age < 120 ? `${age}s ago` : when(info.captured_at)}
            {info.transport ? ` · via ${info.transport}` : ""}
          </p>
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img
            className="phone-screen"
            src={`/api/device/screen?t=${encodeURIComponent(info.captured_at)}`}
            alt="Latest screenshot from the research phone"
          />
        </>
      ) : (
        <p className="small muted">
          No screen yet. It appears while the agent watches a video, and is kept for 15 minutes. To see
          every step live, open the phone on devicefarm.io during a run.
        </p>
      )}
    </div>
  );
}

const STATE_KIND: Record<string, string> = {
  researching: "good",
  waiting_for_next_session: "neutral",
  outside_operating_hours: "neutral",
  daily_limit_reached: "warning",
  youtube_quota_exhausted: "warning",
  needs_sample: "warning",
  error: "critical",
  inactive: "neutral",
};

function AgentCard({
  detail,
  busy,
  act,
}: {
  detail: CampaignDetail;
  busy: boolean;
  act: (fn: () => Promise<unknown>) => void;
}) {
  const c = detail.campaign;
  const post = (action: string) => () => act(() => api(`/campaigns/${c.id}/${action}`, { method: "POST" }));
  return (
    <div className="card">
      <h2>Agent</h2>
      <div className="row">
        <StatusPill kind={c.status === "running" ? "good" : c.status === "paused" ? "warning" : "neutral"} label={c.status} />
        {c.status === "running" && (
          <StatusPill kind={STATE_KIND[c.agent_state] ?? "neutral"} label={c.agent_state.replaceAll("_", " ")} />
        )}
      </div>
      {c.agent_state_detail && <p className="small">{c.agent_state_detail}</p>}
      <RunProgress campaignId={c.id} />
      <p className="small muted">Last session finished: {when(c.last_session_finished_at)}</p>
      <div className="buttons">
        <button disabled={busy || !(c.status === "idle" || c.status === "stopped")} onClick={post("start")}>
          Start
        </button>
        <button className="secondary" disabled={busy || c.status !== "running"} onClick={post("pause")}>
          Pause
        </button>
        <button className="secondary" disabled={busy || c.status !== "paused"} onClick={post("resume")}>
          Resume
        </button>
        <button className="danger" disabled={busy || !(c.status === "running" || c.status === "paused")} onClick={post("stop")}>
          Stop
        </button>
        <button className="link" disabled={busy || c.status !== "running"} onClick={post("run-now")}>
          Run a session now
        </button>
      </div>
    </div>
  );
}

function SampleCard({ detail, act }: { detail: CampaignDetail; act: (fn: () => Promise<unknown>) => void }) {
  const c = detail.campaign;
  const s = detail.active_sample;
  const [editNiche, setEditNiche] = useState(false);
  const [niche, setNiche] = useState(c.niche);
  const [keywords, setKeywords] = useState(c.keywords.join(", "));
  const [newSample, setNewSample] = useState("");
  const profile = c.niche_profile as { detected_niche?: string; target_audience?: string; subtopics?: string[] };

  return (
    <div className="card">
      <h2>Niche &amp; sample</h2>
      {!editNiche ? (
        <>
          <p>
            <strong>{c.niche}</strong>
            {profile.detected_niche && <span className="muted"> · detected: {profile.detected_niche}</span>}
          </p>
          {c.keywords.length > 0 && <p className="small">Keywords: {c.keywords.join(", ")}</p>}
          {profile.target_audience && <p className="small muted">Audience: {profile.target_audience}</p>}
          <button className="link" onClick={() => setEditNiche(true)}>
            Change niche
          </button>
        </>
      ) : (
        <form
          className="stack"
          onSubmit={(e) => {
            e.preventDefault();
            act(async () => {
              await api(`/campaigns/${c.id}`, {
                method: "PATCH",
                body: { niche, keywords: keywords.split(",").map((k) => k.trim()).filter(Boolean) },
              });
              setEditNiche(false);
            });
          }}
        >
          <label>
            Niche
            <input value={niche} onChange={(e) => setNiche(e.target.value)} required minLength={2} />
          </label>
          <label>
            Keywords (comma separated)
            <input value={keywords} onChange={(e) => setKeywords(e.target.value)} />
          </label>
          <p className="small muted">Changing the niche re-analyses the sample and regenerates search queries.</p>
          <div className="buttons">
            <button type="submit">Save niche</button>
            <button type="button" className="secondary" onClick={() => setEditNiche(false)}>
              Cancel
            </button>
          </div>
        </form>
      )}
      <hr />
      {s ? (
        <p className="small">
          Sample:{" "}
          <a href={s.url} target="_blank" rel="noreferrer">
            {s.title ?? s.youtube_video_id}
          </a>{" "}
          <StatusPill kind={s.status === "analysed" ? "good" : s.status === "failed" ? "critical" : "neutral"} label={s.status} />
          {s.error && <span className="muted"> — {s.error}</span>}
        </p>
      ) : (
        <p className="small muted">No sample yet.</p>
      )}
      <form
        className="inline"
        onSubmit={(e) => {
          e.preventDefault();
          act(async () => {
            await api(`/campaigns/${c.id}/samples`, { method: "POST", body: { url: newSample } });
            setNewSample("");
          });
        }}
      >
        <input
          aria-label="Another sample video URL"
          placeholder="Submit another sample video URL"
          value={newSample}
          onChange={(e) => setNewSample(e.target.value)}
          required
        />
        <button type="submit" className="secondary">
          Submit
        </button>
      </form>
      {c.search_queries.length > 0 && (
        <details>
          <summary className="small">{c.search_queries.length} search queries</summary>
          <ul className="small">
            {c.search_queries.map((q) => (
              <li key={q}>{q}</li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

function Tile({ label, value, highlight }: { label: string; value: number; highlight?: boolean }) {
  return (
    <div className={highlight ? "tile highlight" : "tile"}>
      <div className="tile-label">{label}</div>
      <div className="tile-value">{compact(value)}</div>
    </div>
  );
}

function Meter({ label, value, max }: { label: string; value: number; max: number }) {
  const ratio = max > 0 ? Math.min(value / max, 1) : 1;
  const level = ratio >= 1 ? "critical" : ratio >= 0.8 ? "warning" : "ok";
  return (
    <div className="meter">
      <div className="meter-head">
        <span>{label}</span>
        <span>
          {compact(value)} / {compact(max)}
          {level === "critical" && <span className="small"> · limit reached</span>}
        </span>
      </div>
      <div className="meter-track" role="meter" aria-valuemin={0} aria-valuemax={max} aria-valuenow={value} aria-label={label}>
        <div className={`meter-fill ${level}`} style={{ width: `${ratio * 100}%` }} />
      </div>
    </div>
  );
}

function NewCampaign({ onCreated, onCancel }: { onCreated: (id: number) => void; onCancel?: () => void }) {
  const [niche, setNiche] = useState("");
  const [sample, setSample] = useState("");
  const [keywords, setKeywords] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [settings, setSettings] = useState<AgentSettings | null>(null);
  useEffect(() => {
    api<AgentSettings>("/settings/defaults")
      .then(setSettings)
      .catch(() => setSettings(null));
  }, []);
  return (
    <section className="card">
      <h2>Start a research campaign</h2>
      <form
        className="stack"
        onSubmit={async (e) => {
          e.preventDefault();
          setBusy(true);
          setError(null);
          try {
            const c = await api<Campaign>("/campaigns", {
              method: "POST",
              body: {
                niche,
                sample_url: sample,
                keywords: keywords.split(",").map((k) => k.trim()).filter(Boolean),
                ...(settings ? { settings } : {}),
              },
            });
            onCreated(c.id);
          } catch (err) {
            setError((err as Error).message);
          } finally {
            setBusy(false);
          }
        }}
      >
        <label>
          Sample YouTube video URL
          <input value={sample} onChange={(e) => setSample(e.target.value)} placeholder="https://www.youtube.com/watch?v=…" required />
        </label>
        <label>
          Niche or channel topic
          <input value={niche} onChange={(e) => setNiche(e.target.value)} placeholder="e.g. home sourdough baking" required minLength={2} />
        </label>
        <label>
          Keywords (optional, comma separated)
          <input value={keywords} onChange={(e) => setKeywords(e.target.value)} />
        </label>
        {settings ? (
          <details open className="settings">
            <summary>Phone and settings (you can change them later in Settings)</summary>
            <SettingsFields form={settings} setForm={setSettings} />
          </details>
        ) : (
          <p className="small muted">Loading settings… (the campaign starts with the defaults if they don&apos;t load)</p>
        )}
        {error && <p className="error-text">{error}</p>}
        <div className="buttons">
          <button type="submit" disabled={busy}>
            {busy ? "Creating…" : "Create campaign"}
          </button>
          {onCancel && (
            <button type="button" className="secondary" onClick={onCancel}>
              Cancel
            </button>
          )}
        </div>
      </form>
    </section>
  );
}
