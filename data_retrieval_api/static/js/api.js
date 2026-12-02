// fetch, with S8's status codes turned into one error type that carries the
// server's own sentence. Same origin as the page, so no CORS and no URL
// configuration: the API serves both.

export class ApiError extends Error {
  constructor(status, detail, retryAfter = null) {
    super(detail);
    this.status = status;             // 0 = the API could not be reached
    this.detail = detail;
    this.retryAfter = retryAfter;     // seconds, from a 503's Retry-After
  }
}

export function query(params = {}) {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v === null || v === undefined || v === "") continue;
    q.set(k, String(v));
  }
  const s = q.toString();
  return s ? `?${s}` : "";
}

function detailOf(body, status) {
  const d = body && body.detail;
  if (typeof d === "string") return d;
  if (Array.isArray(d)) {                 // FastAPI's request validation list
    return d.map((e) => `${(e.loc || []).slice(1).join(".")}: ${e.msg}`).join("; ");
  }
  return `HTTP ${status}`;
}

async function request(method, path, { params, body, signal } = {}) {
  let res;
  try {
    res = await fetch(path + query(params), {
      method,
      signal,
      cache: "no-store",
      headers: body === undefined ? {} : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (e) {
    if (e.name === "AbortError") throw e;
    throw new ApiError(0, `API unreachable (${e.message})`);
  }
  let doc = null;
  try { doc = await res.json(); } catch { doc = null; }
  if (!res.ok) {
    const ra = Number(res.headers.get("Retry-After"));
    throw new ApiError(res.status, detailOf(doc, res.status), Number.isFinite(ra) && ra > 0 ? ra : null);
  }
  return doc;
}

export const getJSON = (path, params, opts = {}) => request("GET", path, { ...opts, params });
// every POST carries a JSON body, even an empty one: the API refuses anything
// else (415), which is what keeps other sites' forms from starting jobs
export const postJSON = (path, body = {}, opts = {}) => request("POST", path, { ...opts, body });

export const isAbort = (e) => e && e.name === "AbortError";
