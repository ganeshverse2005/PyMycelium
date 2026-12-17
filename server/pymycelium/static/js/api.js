// HTTP client: request de-duplication, an in-memory LRU, and per-channel cancellation so that
// rapid clicks never race (only the latest graph request for a channel survives).
// Session token (VS Code extension mode). Arrives once in the URL fragment, is kept for this tab
// only, and is scrubbed from the address bar so it never lands in browser history.
let TOKEN = "";
try { TOKEN = sessionStorage.getItem("pymycelium-token") || ""; } catch { /* storage blocked */ }
{
  const h = new URLSearchParams(location.hash.slice(1));
  if (h.get("t")) {
    TOKEN = h.get("t");
    try { sessionStorage.setItem("pymycelium-token", TOKEN); } catch { /* ignore */ }
    h.delete("t");
    history.replaceState(null, "", `${location.pathname}${location.search}${h.toString() ? "#" + h : ""}`);
  }
}
const auth = () => (TOKEN ? { "x-pyviz-token": TOKEN } : {});
async function fail(r) {
  if (r.status === 401) throw new Error("Session expired. Run PyMycelium again from VS Code.");
  throw new Error((await r.json().catch(() => ({}))).detail || `HTTP ${r.status}`);
}

const lru = new Map();
const LRU_MAX = 120;
const inflight = new Map();
const channels = new Map();

function remember(key, value) {
  lru.set(key, value);
  if (lru.size > LRU_MAX) lru.delete(lru.keys().next().value);
}

export function clearCache() { lru.clear(); }

export async function getJSON(url, { channel, cache = true } = {}) {
  if (cache && lru.has(url)) {
    const v = lru.get(url); lru.delete(url); lru.set(url, v); return v;
  }
  if (inflight.has(url)) return inflight.get(url);
  let signal;
  if (channel) {
    channels.get(channel)?.abort();
    const ctl = new AbortController();
    channels.set(channel, ctl);
    signal = ctl.signal;
  }
  const p = fetch(url, { signal, headers: auth() }).then(async (r) => {
    if (!r.ok) await fail(r);
    return r.json();
  }).then((v) => { if (cache) remember(url, v); return v; })
    .finally(() => inflight.delete(url));
  inflight.set(url, p);
  return p;
}

export async function postJSON(url, body) {
  const r = await fetch(url, { method: "POST", headers: { "content-type": "application/json", ...auth() }, body: JSON.stringify(body) });
  if (!r.ok) await fail(r);
  return r.json().catch(() => ({}));
}

export async function postForm(url, form) {
  const r = await fetch(url, { method: "POST", body: form, headers: auth() });
  if (!r.ok) await fail(r);
  return r.json().catch(() => ({}));
}

/** Follow a server job over SSE (falls back to polling). Resolves with the job result. */
export function followJob(job, onProgress) {
  return new Promise((resolve, reject) => {
    const finish = (s) => {
      if (s.status === "done") resolve(s.result);
      else if (s.status === "error") reject(new Error(s.error || "Analysis failed"));
    };
    if (job.status !== "running") return finish(job);
    let es;
    try { es = new EventSource(`/api/jobs/${job.id}/events${TOKEN ? "?t=" + encodeURIComponent(TOKEN) : ""}`); } catch { es = null; }
    if (!es) return poll();
    es.onmessage = (ev) => {
      const s = JSON.parse(ev.data);
      onProgress(s);
      if (s.status !== "running") { es.close(); finish(s); }
    };
    es.onerror = () => { es.close(); poll(); };
    function poll() {
      const t = setInterval(async () => {
        try {
          const s = await getJSON(`/api/jobs/${job.id}`, { cache: false });
          onProgress(s);
          if (s.status !== "running") { clearInterval(t); finish(s); }
        } catch (e) { clearInterval(t); reject(e); }
      }, 700);
    }
  });
}

export const P = (pid) => ({
  summary: () => getJSON(`/api/p/${pid}/summary`),
  tree: (path) => getJSON(`/api/p/${pid}/tree?path=${encodeURIComponent(path)}`),
  file: (path) => getJSON(`/api/p/${pid}/file?path=${encodeURIComponent(path)}`),
  node: (id) => getJSON(`/api/p/${pid}/node?id=${encodeURIComponent(id)}`, { channel: "node" }),
  at: (path, line) => getJSON(`/api/p/${pid}/at?path=${encodeURIComponent(path)}&line=${line}`, { cache: false }),
  search: (q) => getJSON(`/api/p/${pid}/search?q=${encodeURIComponent(q)}`, { channel: "search" }),
  usageSearch: (q, scope = "global") => getJSON(`/api/p/${pid}/usages/search?q=${encodeURIComponent(q)}&scope=${encodeURIComponent(scope)}`, { channel: "usearch" }),
  usages: (key, scope = "global") => getJSON(`/api/p/${pid}/usages?key=${encodeURIComponent(key)}&scope=${encodeURIComponent(scope)}`, { channel: "usages" }),
  anomalies: (scope = "global") => getJSON(`/api/p/${pid}/anomalies?scope=${encodeURIComponent(scope)}`),
  stats: (scope = "global") => getJSON(`/api/p/${pid}/stats?scope=${encodeURIComponent(scope)}`),
  graph: (params) => getJSON(`/api/p/${pid}/graph?${new URLSearchParams(params)}`, { channel: "graph" }),
});
