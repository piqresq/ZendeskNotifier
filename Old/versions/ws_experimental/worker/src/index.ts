import { ZendeskNotifierHub, hubIdFromName } from "./hub";
import type { Env, TicketOpenMessage, TicketNotOpenMessage, ZendeskWebhook } from "./types";

export { ZendeskNotifierHub };

const USER_EMAIL_FIELD_KEY = "e_mail";

// Flip to true for detailed per-comment / per-request logging visible via `wrangler tail`.
const VERBOSE = true;

// If the latest public comment was authored by this user, skip the OPEN broadcast entirely.
// Set to "" to disable.
const SKIP_AUTHOR_ID = "15275652186396";

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    const method = request.method;

    if (url.pathname === "/webhook" && method === "POST") {
      return handleWebhook(request, env);
    }

    if (url.pathname === "/ws" && method === "GET") {
      const id = hubIdFromName(env.HUB);
      const stub = env.HUB.get(id);
      return stub.fetch(request);
    }

    if (url.pathname === "/scan" && method === "GET") {
      return handleScan(url, env);
    }

    if (url.pathname === "/users" && method === "GET") {
      return handleUsers(env);
    }

    if (url.pathname === "/enrich" && method === "GET") {
      return handleEnrichSingle(url, env);
    }

    if (url.pathname.startsWith("/tickets/") && method === "PUT") {
      return handleTicketUpdate(url, request, env);
    }

    if (url.pathname === "/" || url.pathname === "/health") {
      return Response.json({
        ok: true,
        service: "zendesk-notifier-hub",
        routes: [
          "POST /webhook",
          "GET  /ws",
          "GET  /scan?assignee_ids=1,2",
          "GET  /enrich?ticket_id=X&requester_id=Y",
          "GET  /users",
          "PUT  /tickets/{id}/status",
        ],
      });
    }

    return new Response("Not found", { status: 404 });
  },
};

// ---------------------------------------------------------------------------
// Zendesk helpers
// ---------------------------------------------------------------------------

function zendeskAuth(env: Env): string {
  return "Basic " + btoa(`${env.ZENDESK_EMAIL}/token:${env.ZENDESK_TOKEN}`);
}

function zendeskHeaders(env: Env): Record<string, string> {
  return { Authorization: zendeskAuth(env), Accept: "application/json" };
}

async function zendeskGet(env: Env, path: string): Promise<Response> {
  return fetch(`https://${env.ZENDESK_SUBDOMAIN}.zendesk.com${path}`, {
    headers: zendeskHeaders(env),
  });
}

async function zendeskPut(env: Env, path: string, body: unknown): Promise<Response> {
  return fetch(`https://${env.ZENDESK_SUBDOMAIN}.zendesk.com${path}`, {
    method: "PUT",
    headers: { ...zendeskHeaders(env), "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

// ---------------------------------------------------------------------------
// Requester cache (module-level, survives across requests in the same isolate)
// ---------------------------------------------------------------------------

interface CachedRequester {
  email?: string;
  name?: string;
  ts: number;
}

const REQUESTER_CACHE_TTL_MS = 8 * 60 * 60 * 1000;
const requesterCache = new Map<string, CachedRequester>();

function getCachedRequester(id: string): CachedRequester | null {
  const entry = requesterCache.get(id);
  if (!entry) return null;
  if (Date.now() - entry.ts > REQUESTER_CACHE_TTL_MS) {
    requesterCache.delete(id);
    return null;
  }
  return entry;
}

// ---------------------------------------------------------------------------
// Enrichment (shared by /webhook and /scan)
// ---------------------------------------------------------------------------

// Delay before fetching comments — gives Zendesk time to update chat transcripts.
// Set to 0 to disable.
const ENRICH_DELAY_MS = 0;

// Delay applied to incoming OPEN webhooks before enrichment + broadcast. Gives Zendesk time
// to finalise chat transcripts. Set to 0 to disable.
const WEBHOOK_DELAY_MS = 0;
const sleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

// Tracks in-flight OPEN webhook delays so a subsequent non-open webhook can cancel them.
const pendingOpen = new Map<string, { cancelled: boolean }>();

interface EnrichmentResult {
  requester_email?: string;
  requester_name?: string;
  latest_comment_body?: string;
  latest_comment_channel?: string;
  latest_comment_author_id?: string;
}

async function enrichTicket(
  env: Env,
  ticketId: string,
  requesterId: string | null,
): Promise<EnrichmentResult> {
  const t0 = Date.now();
  const result: EnrichmentResult = {};
  if (VERBOSE) console.log(`[enrich] start ticket=${ticketId} requester=${requesterId}`);

  if (ENRICH_DELAY_MS > 0) {
    await sleep(ENRICH_DELAY_MS);
  }

  const fetches: Promise<void>[] = [];

  if (requesterId) {
    const cached = getCachedRequester(requesterId);
    if (cached) {
      if (VERBOSE) console.log(`[enrich] requester cache HIT id=${requesterId} email=${cached.email ?? "-"} name=${cached.name ?? "-"}`);
      result.requester_email = cached.email;
      result.requester_name = cached.name;
    } else {
      fetches.push(
        zendeskGet(env, `/api/v2/users/${requesterId}.json`)
          .then(async (r) => {
            if (VERBOSE) console.log(`[enrich] user API status=${r.status} ticket=${ticketId}`);
            if (!r.ok) {
              console.error(`[enrich] user API failed: ${r.status} ${r.statusText}`);
              return;
            }
            const data = (await r.json()) as Record<string, unknown>;
            const user = data.user as Record<string, unknown> | undefined;
            if (!user) return;
            const name = String(user.name ?? "").trim();
            if (name) result.requester_name = name;
            const uf = user.user_fields as Record<string, unknown> | undefined;
            if (uf) {
              const email = String(uf[USER_EMAIL_FIELD_KEY] ?? "").trim();
              if (email && email.includes("@")) {
                result.requester_email = email;
              }
            }
            requesterCache.set(requesterId, {
              email: result.requester_email,
              name: result.requester_name,
              ts: Date.now(),
            });
            if (VERBOSE) console.log(`[enrich] user result (cached): email=${result.requester_email ?? "(none)"} name=${result.requester_name ?? "(none)"}`);
          })
          .catch((e) => { console.error(`[enrich] user fetch error ticket=${ticketId}:`, e); }),
      );
    }
  }

  fetches.push(
    zendeskGet(env, `/api/v2/tickets/${ticketId}/comments.json?sort_order=desc&per_page=5`)
      .then(async (r) => {
        if (VERBOSE) console.log(`[enrich] comments API status=${r.status} ticket=${ticketId}`);
        if (!r.ok) {
          console.error(`[latest-comment] ticket=${ticketId} API_ERROR status=${r.status} ${r.statusText}`);
          return;
        }
        const data = (await r.json()) as Record<string, unknown>;
        const comments = data.comments as Array<Record<string, unknown>> | undefined;
        if (!Array.isArray(comments) || comments.length === 0) {
          if (VERBOSE) console.log(`[latest-comment] ticket=${ticketId} NO_COMMENTS`);
          return;
        }
        if (VERBOSE) {
          console.log(`[latest-comment] ticket=${ticketId} received ${comments.length} comment(s) (desc order, newest first)`);
          for (let j = 0; j < comments.length; j++) {
            const cj = comments[j];
            const bj = String(cj.body ?? "").trim();
            const vj = (cj.via ?? {}) as Record<string, unknown>;
            console.log(`[latest-comment] ticket=${ticketId} ALL[${j}] id=${cj.id ?? "?"} author=${cj.author_id} public=${cj.public !== false} ch=${String(vj.channel ?? "") || "-"} body_len=${bj.length} body=${JSON.stringify(bj)}`);
          }
        }
        for (let i = 0; i < comments.length; i++) {
          const c = comments[i];
          const via = (c.via ?? {}) as Record<string, unknown>;
          const channel = String(via.channel ?? "");
          const authorId = c.author_id;
          const rawBody = String(c.body ?? "").trim();

          if (authorId === -1 && channel === "chat_transcript") {
            result.latest_comment_body = rawBody;
            result.latest_comment_channel = "chat_transcript";
            result.latest_comment_author_id = String(authorId);
            if (VERBOSE) console.log(`[latest-comment] ticket=${ticketId} → SELECTED [${i}] rule=chat_transcript`);
            return;
          }
          if (c.public === false) {
            if (VERBOSE) console.log(`[latest-comment] ticket=${ticketId} → SKIP [${i}] reason=private`);
            continue;
          }
          if (rawBody) {
            result.latest_comment_body = rawBody;
            result.latest_comment_channel = channel || undefined;
            result.latest_comment_author_id = String(authorId);
            if (VERBOSE) console.log(`[latest-comment] ticket=${ticketId} → SELECTED [${i}] rule=first_public_nonempty`);
            return;
          }
          if (VERBOSE) console.log(`[latest-comment] ticket=${ticketId} → SKIP [${i}] reason=empty_body`);
        }
        if (VERBOSE) console.log(`[latest-comment] ticket=${ticketId} NO_MATCH none of ${comments.length} comment(s) passed rules`);
      })
      .catch((e) => { console.error(`[enrich] comments fetch error ticket=${ticketId}:`, e); }),
  );

  await Promise.all(fetches);
  console.log(
    `[enrich] done ticket=${ticketId} ${Date.now() - t0}ms email=${result.requester_email ?? "-"} name=${result.requester_name ?? "-"} comment_ch=${result.latest_comment_channel ?? "-"} body_len=${result.latest_comment_body?.length ?? 0}`,
  );
  return result;
}

// ---------------------------------------------------------------------------
// POST /webhook  — Zendesk status-changed & agent-assignment-changed events
// ---------------------------------------------------------------------------

async function handleWebhook(request: Request, env: Env): Promise<Response> {
  let body: unknown;
  try {
    body = await request.json();
  } catch {
    console.error("[webhook] invalid JSON body");
    return new Response("Invalid JSON", { status: 400 });
  }

  if (!isZendeskWebhook(body)) {
    console.error("[webhook] payload failed validation");
    return new Response("Invalid payload", { status: 400 });
  }

  if (body.type === "zen:event-type:ticket.agent_assignment_changed") {
    return handleAssignmentChanged(body, env);
  }

  if (body.type !== "zen:event-type:ticket.status_changed") {
    return Response.json({ ok: true, ignored: "event_type" });
  }

  const current = String(body.event.current || "").toUpperCase();
  const d = body.detail;
  const assignee = d.assignee_id != null ? String(d.assignee_id) : null;
  const requester = d.requester_id != null ? String(d.requester_id) : null;

  console.log(`[webhook] ticket=${d.id} status=${current} assignee=${assignee} requester=${requester}`);

  const base = {
    ticket_id: String(d.id),
    assignee_id: assignee,
    requester_id: requester,
    subject: d.subject != null ? String(d.subject) : "",
    status: d.status != null ? String(d.status) : body.event.current,
    time: body.time,
    zendesk_event_id: body.id,
  };

  const ticketKey = String(d.id);
  let outbound: TicketOpenMessage | TicketNotOpenMessage;

  if (current === "OPEN") {
    if (WEBHOOK_DELAY_MS > 0) {
      const token = { cancelled: false };
      pendingOpen.set(ticketKey, token);
      await sleep(WEBHOOK_DELAY_MS);
      pendingOpen.delete(ticketKey);
      if (token.cancelled) {
        console.log(`[webhook] ticket=${d.id} OPEN cancelled — non-open arrived during delay`);
        return Response.json({ ok: true, cancelled: true });
      }
    }

    const e = await enrichTicket(env, base.ticket_id, requester);

    if (SKIP_AUTHOR_ID && e.latest_comment_author_id === SKIP_AUTHOR_ID) {
      console.log(`[webhook] ticket=${d.id} SKIPPED — latest comment by author ${SKIP_AUTHOR_ID}`);
      return Response.json({ ok: true, skipped: "author_filter" });
    }

    outbound = {
      type: "ticket.open", ...base,
      requester_email: e.requester_email,
      requester_name: e.requester_name,
      latest_comment_body: e.latest_comment_body,
      latest_comment_channel: e.latest_comment_channel,
    };
  } else {
    const pending = pendingOpen.get(ticketKey);
    if (pending) {
      pending.cancelled = true;
      console.log(`[webhook] ticket=${d.id} cancelling pending OPEN (status now ${current})`);
    }
    outbound = { type: "ticket.not_open", ...base };
  }

  return broadcastToHub(env, outbound, String(d.id));
}

// ---------------------------------------------------------------------------
// Agent assignment changed — reassigned OPEN tickets
// ---------------------------------------------------------------------------

async function handleAssignmentChanged(body: ZendeskWebhook, env: Env): Promise<Response> {
  const d = body.detail;
  const ticketStatus = String(d.status ?? "").toUpperCase();
  const prevAssignee = body.event.previous;
  const newAssignee = String(body.event.current || "");
  const requester = d.requester_id != null ? String(d.requester_id) : null;

  console.log(`[webhook:assign] ticket=${d.id} subject=${JSON.stringify(d.subject ?? "")} status=${ticketStatus} prev_assignee=${prevAssignee ?? "(none)"} new_assignee=${newAssignee} requester=${requester}`);

  if (ticketStatus !== "OPEN") {
    console.log(`[webhook:assign] ticket=${d.id} IGNORED — status ${ticketStatus} is not OPEN`);
    return Response.json({ ok: true, ignored: "not_open" });
  }

  if (!prevAssignee) {
    console.log(`[webhook:assign] ticket=${d.id} IGNORED — fresh assignment (no previous agent)`);
    return Response.json({ ok: true, ignored: "fresh_assignment" });
  }

  console.log(`[webhook:assign] ticket=${d.id} REASSIGNMENT detected — notifying prev agent then new agent`);

  const cleanup: TicketNotOpenMessage = {
    type: "ticket.not_open",
    ticket_id: String(d.id),
    assignee_id: prevAssignee,
    requester_id: requester,
    subject: d.subject != null ? String(d.subject) : "",
    status: "reassigned",
    time: body.time,
    zendesk_event_id: body.id,
  };
  console.log(`[webhook:assign] ticket=${d.id} broadcasting ticket.not_open for prev_assignee=${prevAssignee}`);
  await broadcastToHub(env, cleanup, String(d.id));

  const e = await enrichTicket(env, String(d.id), requester);
  console.log(`[webhook:assign] ticket=${d.id} enrichment: email=${e.requester_email ?? "-"} name=${e.requester_name ?? "-"} comment_ch=${e.latest_comment_channel ?? "-"} body_len=${e.latest_comment_body?.length ?? 0}`);

  const outbound: TicketOpenMessage = {
    type: "ticket.open",
    ticket_id: String(d.id),
    assignee_id: newAssignee,
    requester_id: requester,
    subject: d.subject != null ? String(d.subject) : "",
    status: d.status != null ? String(d.status) : "open",
    time: body.time,
    zendesk_event_id: body.id,
    requester_email: e.requester_email,
    requester_name: e.requester_name,
    latest_comment_body: e.latest_comment_body,
    latest_comment_channel: e.latest_comment_channel,
  };

  console.log(`[webhook:assign] ticket=${d.id} broadcasting ticket.open for new_assignee=${newAssignee}`);
  return broadcastToHub(env, outbound, String(d.id));
}

// ---------------------------------------------------------------------------
// Hub broadcast helper
// ---------------------------------------------------------------------------

async function broadcastToHub(
  env: Env,
  outbound: TicketOpenMessage | TicketNotOpenMessage,
  ticketId: string,
): Promise<Response> {
  const id = hubIdFromName(env.HUB);
  const stub = env.HUB.get(id);
  const resp = await stub.fetch(new Request("https://do/broadcast", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(outbound),
  }));
  console.log(`[webhook] broadcast dispatched ticket=${ticketId} type=${outbound.type}`);
  return resp;
}

// ---------------------------------------------------------------------------
// GET /scan?assignee_ids=1,2  — startup open-ticket scan with enrichment
// ---------------------------------------------------------------------------

interface ScanTicket {
  ticket_id: string;
  subject: string;
  status: string;
  assignee_id: string | null;
  requester_id: string | null;
  updated_at: string;
  requester_email?: string;
  requester_name?: string;
  latest_comment_body?: string;
  latest_comment_channel?: string;
}

async function handleScan(url: URL, env: Env): Promise<Response> {
  const raw = url.searchParams.get("assignee_ids") ?? "";
  const ids = raw.split(",").map((s) => s.trim()).filter(Boolean);
  if (ids.length === 0) {
    return Response.json({ error: "assignee_ids query param required" }, { status: 400 });
  }
  console.log(`[scan] start assignee_ids=[${ids.join(",")}]`);
  const t0 = Date.now();

  const ticketMap = new Map<string, Record<string, unknown>>();

  for (const aid of ids) {
    const q = encodeURIComponent(`type:ticket status:open assignee_id:${aid}`);
    let pageUrl: string | null = `/api/v2/search.json?query=${q}`;
    while (pageUrl) {
      const r = await zendeskGet(env, pageUrl);
      console.log(`[scan] search status=${r.status} assignee=${aid}`);
      if (!r.ok) break;
      const data = (await r.json()) as Record<string, unknown>;
      const results = data.results as Array<Record<string, unknown>> | undefined;
      if (Array.isArray(results)) {
        for (const t of results) {
          const tid = String(t.id ?? "");
          if (tid && String(t.status ?? "").toLowerCase() === "open") {
            ticketMap.set(tid, t);
          }
        }
      }
      const next = data.next_page as string | null | undefined;
      if (next) {
        const u = new URL(next);
        pageUrl = u.pathname + u.search;
      } else {
        pageUrl = null;
      }
    }
  }

  console.log(`[scan] found ${ticketMap.size} unique open ticket(s)`);

  const enriched: ScanTicket[] = [];
  const entries = [...ticketMap.entries()];

  const BATCH = 5;
  for (let i = 0; i < entries.length; i += BATCH) {
    const batch = entries.slice(i, i + BATCH);
    const results = await Promise.all(
      batch.map(async ([tid, t]) => {
        const reqId = t.requester_id != null ? String(t.requester_id) : null;
        const e = await enrichTicket(env, tid, reqId);
        const st: ScanTicket = {
          ticket_id: tid,
          subject: String(t.subject ?? ""),
          status: String(t.status ?? "open"),
          assignee_id: t.assignee_id != null ? String(t.assignee_id) : null,
          requester_id: reqId,
          updated_at: String(t.updated_at ?? ""),
          requester_email: e.requester_email,
          requester_name: e.requester_name,
          latest_comment_body: e.latest_comment_body,
          latest_comment_channel: e.latest_comment_channel,
        };
        return st;
      }),
    );
    enriched.push(...results);
  }

  const elapsed = Date.now() - t0;
  console.log(`[scan] done ${enriched.length} ticket(s) enriched in ${elapsed}ms`);
  return Response.json({ tickets: enriched });
}

// ---------------------------------------------------------------------------
// GET /enrich?ticket_id=X&requester_id=Y  — single-ticket enrichment refresh
// ---------------------------------------------------------------------------

async function handleEnrichSingle(url: URL, env: Env): Promise<Response> {
  const ticketId = url.searchParams.get("ticket_id") ?? "";
  const requesterId = url.searchParams.get("requester_id") || null;
  if (!ticketId) {
    return Response.json({ error: "ticket_id query param required" }, { status: 400 });
  }
  console.log(`[enrich-single] ticket=${ticketId} requester=${requesterId}`);
  const e = await enrichTicket(env, ticketId, requesterId);
  return Response.json({
    ticket_id: ticketId,
    requester_email: e.requester_email,
    requester_name: e.requester_name,
    latest_comment_body: e.latest_comment_body,
    latest_comment_channel: e.latest_comment_channel,
  });
}

// ---------------------------------------------------------------------------
// GET /users  — all active agents + admins
// ---------------------------------------------------------------------------

async function handleUsers(env: Env): Promise<Response> {
  console.log("[users] fetching agents+admins");
  const users: Array<{ id: number; name: string; email: string }> = [];
  let pageUrl: string | null = "/api/v2/users.json?role[]=agent&role[]=admin";

  while (pageUrl) {
    const r = await zendeskGet(env, pageUrl);
    console.log(`[users] page status=${r.status}`);
    if (!r.ok) break;
    const data = (await r.json()) as Record<string, unknown>;
    const list = data.users as Array<Record<string, unknown>> | undefined;
    if (Array.isArray(list)) {
      for (const u of list) {
        const email = String(u.email ?? "").trim();
        if (u.active && (u.role === "agent" || u.role === "admin") && email) {
          users.push({
            id: Number(u.id),
            name: String(u.name ?? ""),
            email,
          });
        }
      }
    }
    const next = data.next_page as string | null | undefined;
    if (next) {
      const u = new URL(next);
      pageUrl = u.pathname + u.search;
    } else {
      pageUrl = null;
    }
  }

  console.log(`[users] returning ${users.length} user(s)`);
  return Response.json({ users });
}

// ---------------------------------------------------------------------------
// PUT /tickets/{id}/status  — set ticket status (pending / hold / etc.)
// ---------------------------------------------------------------------------

async function handleTicketUpdate(url: URL, request: Request, env: Env): Promise<Response> {
  const match = url.pathname.match(/^\/tickets\/(\d+)\/status$/);
  if (!match) {
    return new Response("Expected /tickets/{id}/status", { status: 400 });
  }
  const ticketId = match[1];

  let body: Record<string, unknown>;
  try {
    body = (await request.json()) as Record<string, unknown>;
  } catch {
    return new Response("Invalid JSON", { status: 400 });
  }

  const status = String(body.status ?? "");
  if (!status) {
    return Response.json({ error: "status field required" }, { status: 400 });
  }

  const comment = typeof body.comment === "string" ? body.comment.trim() : "";
  console.log(`[ticket-update] ticket=${ticketId} status=${status} comment=${comment ? "yes" : "none"}`);
  if (comment) {
    console.log(`[ticket-update] comment body: ${comment}`);
  }
  const ticket: Record<string, unknown> = { status };
  if (comment) {
    ticket.comment = { body: comment, public: true };
  }
  console.log(`[ticket-update] zendesk payload: ${JSON.stringify({ ticket })}`);
  const r = await zendeskPut(env, `/api/v2/tickets/${ticketId}.json`, { ticket });

  const text = await r.text();
  console.log(`[ticket-update] zendesk response status=${r.status} ticket=${ticketId}`);
  if (!r.ok) {
    console.log(`[ticket-update] zendesk error body: ${text}`);
    return Response.json({ ok: false, zendesk_status: r.status, detail: text }, { status: 502 });
  }

  console.log(`[ticket-update] success ticket=${ticketId} status=${status}`);
  return Response.json({ ok: true, ticket_id: ticketId, status });
}

// ---------------------------------------------------------------------------
// Validation
// ---------------------------------------------------------------------------

function isZendeskWebhook(x: unknown): x is ZendeskWebhook {
  if (!x || typeof x !== "object") return false;
  const o = x as Record<string, unknown>;
  if (typeof o.id !== "string" || typeof o.type !== "string" || typeof o.time !== "string")
    return false;
  if (!o.event || typeof o.event !== "object") return false;
  const e = o.event as Record<string, unknown>;
  if (typeof e.current !== "string") return false;
  if (!o.detail || typeof o.detail !== "object") return false;
  const d = o.detail as Record<string, unknown>;
  if (d.id === undefined || d.id === null) return false;
  return true;
}
