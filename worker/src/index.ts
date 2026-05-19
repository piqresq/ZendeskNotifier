import { ZendeskNotifierHub, hubIdFromName } from "./hub";
import type {
  Env,
  TicketCommentRequest,
  TicketOpenMessage,
  TicketNotOpenMessage,
  TicketStatusUpdateRequest,
  ZendeskWebhook,
} from "./types";

export { ZendeskNotifierHub };

const USER_EMAIL_FIELD_KEY = "e_mail";

// Flip to true for detailed per-comment / per-request logging visible via `wrangler tail`.
const VERBOSE = false;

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

    if (url.pathname.startsWith("/tickets/") && method === "POST") {
      return handleTicketComment(url, request, env);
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
          "POST /tickets/{id}/comment",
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

const ENRICH_RETRY_DELAYS_MS = [1500, 3000];

async function zendeskGetWithRetry(env: Env, path: string, label: string): Promise<Response> {
  let lastErr: unknown;
  for (let attempt = 0; attempt <= ENRICH_RETRY_DELAYS_MS.length; attempt++) {
    try {
      const r = await zendeskGet(env, path);
      if (r.ok || attempt === ENRICH_RETRY_DELAYS_MS.length) return r;
      console.error(`[${label}] attempt ${attempt + 1} HTTP ${r.status} — retrying`);
    } catch (e) {
      lastErr = e;
      if (attempt === ENRICH_RETRY_DELAYS_MS.length) break;
      console.error(`[${label}] attempt ${attempt + 1} fetch error — retrying: ${e}`);
    }
    await sleep(ENRICH_RETRY_DELAYS_MS[attempt]);
  }
  throw lastErr;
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

// Tracks very recent OPEN broadcast outcomes in this Worker isolate. Zendesk
// can emit `status_changed OPEN` and `agent_assignment_changed` as separate
// webhooks for the same newly-assigned ticket. If the status webhook already
// delivered a targeted open, the fresh assignment webhook should not duplicate
// the toast. If the status webhook had assignee_id=null / sent=0, the fresh
// assignment webhook must rebroadcast because it contains the missing assignee.
const RECENT_OPEN_BROADCAST_TTL_MS = 2 * 60 * 1000;
interface RecentOpenBroadcast {
  assignee_id: string | null;
  sent: number | null;
  ts: number;
}
const recentOpenBroadcasts = new Map<string, RecentOpenBroadcast>();

function cleanupRecentOpenBroadcasts(now = Date.now()): void {
  for (const [ticketId, entry] of recentOpenBroadcasts) {
    if (now - entry.ts > RECENT_OPEN_BROADCAST_TTL_MS) {
      recentOpenBroadcasts.delete(ticketId);
    }
  }
}

function getRecentOpenBroadcast(ticketId: string): RecentOpenBroadcast | null {
  const now = Date.now();
  cleanupRecentOpenBroadcasts(now);
  const entry = recentOpenBroadcasts.get(ticketId);
  if (!entry || now - entry.ts > RECENT_OPEN_BROADCAST_TTL_MS) {
    recentOpenBroadcasts.delete(ticketId);
    return null;
  }
  return entry;
}

function summarizeWebhookPayload(x: unknown): string {
  if (!x || typeof x !== "object") {
    return JSON.stringify({ payload_type: x === null ? "null" : typeof x });
  }
  const o = x as Record<string, unknown>;
  const event = o.event && typeof o.event === "object" ? o.event as Record<string, unknown> : null;
  const detail = o.detail && typeof o.detail === "object" ? o.detail as Record<string, unknown> : null;
  return JSON.stringify({
    payload_type: Array.isArray(x) ? "array" : "object",
    top_level_keys: Object.keys(o).slice(0, 12),
    type: typeof o.type === "string" ? o.type : null,
    id_type: typeof o.id,
    time_type: typeof o.time,
    event_keys: event ? Object.keys(event).slice(0, 8) : [],
    event_current_type: event ? typeof event.current : "missing",
    event_previous_type: event && "previous" in event ? typeof event.previous : "missing",
    detail_keys: detail ? Object.keys(detail).slice(0, 12) : [],
    detail_id_type: detail ? typeof detail.id : "missing",
    detail_status_type: detail && "status" in detail ? typeof detail.status : "missing",
    detail_assignee_type: detail && "assignee_id" in detail ? typeof detail.assignee_id : "missing",
  });
}

interface EnrichmentResult {
  requester_email?: string;
  requester_name?: string;
  latest_comment_body?: string;
  latest_comment_channel?: string;
  latest_comment_author_id?: string;
  // ISO timestamp of the selected public comment. Used downstream so the
  // client can compute "waiting since" age and pick the right toast type
  // (new / SLA / EXPIRED) when a reassigned-OPEN ticket reaches a new
  // assignee long after the requester's last message.
  latest_comment_created_at?: string;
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
        zendeskGetWithRetry(env, `/api/v2/users/${requesterId}.json`, `enrich-user ticket=${ticketId}`)
          .then(async (r) => {
            if (VERBOSE) console.log(`[enrich] user API status=${r.status} ticket=${ticketId}`);
            if (!r.ok) {
              console.error(`[enrich] user API failed after retries: ${r.status} ${r.statusText}`);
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
          .catch((e) => { console.error(`[enrich] user fetch failed after retries ticket=${ticketId}:`, e); }),
      );
    }
  }

  fetches.push(
    zendeskGetWithRetry(env, `/api/v2/tickets/${ticketId}/comments.json?sort_order=desc&per_page=5`, `enrich-comments ticket=${ticketId}`)
      .then(async (r) => {
        if (VERBOSE) console.log(`[enrich] comments API status=${r.status} ticket=${ticketId}`);
        if (!r.ok) {
          console.error(`[latest-comment] ticket=${ticketId} API_ERROR after retries status=${r.status} ${r.statusText}`);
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

          const createdAt = typeof c.created_at === "string" ? c.created_at : undefined;
          if (authorId === -1 && channel === "chat_transcript") {
            result.latest_comment_body = rawBody;
            result.latest_comment_channel = "chat_transcript";
            result.latest_comment_author_id = String(authorId);
            result.latest_comment_created_at = createdAt;
            if (VERBOSE) console.log(`[latest-comment] ticket=${ticketId} → SELECTED [${i}] rule=chat_transcript created_at=${createdAt ?? "-"}`);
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
            result.latest_comment_created_at = createdAt;
            if (VERBOSE) console.log(`[latest-comment] ticket=${ticketId} → SELECTED [${i}] rule=first_public_nonempty created_at=${createdAt ?? "-"}`);
            return;
          }
          if (VERBOSE) console.log(`[latest-comment] ticket=${ticketId} → SKIP [${i}] reason=empty_body`);
        }
        if (VERBOSE) console.log(`[latest-comment] ticket=${ticketId} NO_MATCH none of ${comments.length} comment(s) passed rules`);
      })
      .catch((e) => { console.error(`[enrich] comments fetch failed after retries ticket=${ticketId}:`, e); }),
  );

  await Promise.all(fetches);
  console.log(
    `[enrich] done ticket=${ticketId} ${Date.now() - t0}ms email=${result.requester_email ?? "-"} name=${result.requester_name ?? "-"} comment_ch=${result.latest_comment_channel ?? "-"} body_len=${result.latest_comment_body?.length ?? 0} comment_created_at=${result.latest_comment_created_at ?? "-"}`,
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
    console.error(`[webhook] payload failed validation summary=${summarizeWebhookPayload(body)}`);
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
  if (current === "OPEN" && !assignee) {
    console.warn(
      `[webhook] ticket=${d.id} OPEN has no assignee_id in status_changed payload — targeted delivery may be skipped until an assignment webhook rebroadcasts it`,
    );
  }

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
      latest_comment_created_at: e.latest_comment_created_at,
    };
  } else {
    const pending = pendingOpen.get(ticketKey);
    if (pending) {
      pending.cancelled = true;
      console.log(`[webhook] ticket=${d.id} cancelling pending OPEN (status now ${current})`);
    }
    outbound = { type: "ticket.not_open", ...base, broadcast_to_all: true };
  }

  return broadcastToHub(env, outbound, String(d.id));
}

// ---------------------------------------------------------------------------
// Agent assignment changed — reassigned OPEN tickets
// ---------------------------------------------------------------------------

async function handleAssignmentChanged(body: ZendeskWebhook, env: Env): Promise<Response> {
  const d = body.detail;
  const ticketStatus = String(d.status ?? "").toUpperCase();
  const prevAssignee = body.event.previous != null ? String(body.event.previous) : null;
  const newAssignee = String(body.event.current || "");
  const requester = d.requester_id != null ? String(d.requester_id) : null;

  console.log(`[webhook:assign] ticket=${d.id} subject=${JSON.stringify(d.subject ?? "")} status=${ticketStatus} prev_assignee=${prevAssignee ?? "(none)"} new_assignee=${newAssignee} requester=${requester}`);

  if (!prevAssignee) {
    const freshAssignmentMsg = `[webhook:assign] ticket=${d.id} IGNORED — fresh assignment (no previous agent) status=${ticketStatus} new_assignee=${newAssignee}`;
    if (ticketStatus === "OPEN") {
      const recentOpen = getRecentOpenBroadcast(String(d.id));
      if (
        recentOpen
        && recentOpen.assignee_id === newAssignee
        && recentOpen.sent != null
        && recentOpen.sent > 0
      ) {
        console.log(
          `[webhook:assign] ticket=${d.id} fresh OPEN assignment already delivered by recent status_changed OPEN `
          + `(assignee=${newAssignee} sent=${recentOpen.sent}) — skipping duplicate`,
        );
        return Response.json({ ok: true, ignored: "fresh_assignment_duplicate" });
      }
      console.warn(`[webhook:assign] ticket=${d.id} FRESH OPEN assignment — rebroadcasting ticket.open for new_assignee=${newAssignee}`);
      const e = await enrichTicket(env, String(d.id), requester);
      console.log(`[webhook:assign] ticket=${d.id} fresh assignment enrichment: email=${e.requester_email ?? "-"} name=${e.requester_name ?? "-"} comment_ch=${e.latest_comment_channel ?? "-"} body_len=${e.latest_comment_body?.length ?? 0}`);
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
        latest_comment_created_at: e.latest_comment_created_at,
      };
      console.log(`[webhook:assign] ticket=${d.id} broadcasting ticket.open for fresh new_assignee=${newAssignee}`);
      return broadcastToHub(env, outbound, String(d.id));
    } else {
      console.log(freshAssignmentMsg);
    }
    return Response.json({ ok: true, ignored: "fresh_assignment" });
  }

  // Non-OPEN reassignment (e.g. ticket is pending/hold): still send cleanup
  // to the previous assignee so their client drops SLA/toasts, but skip the
  // ticket.open broadcast since the ticket isn't open.
  if (ticketStatus !== "OPEN") {
    console.log(`[webhook:assign] ticket=${d.id} REASSIGNMENT while ${ticketStatus} — sending cleanup to prev_assignee=${prevAssignee}`);
    const cleanup: TicketNotOpenMessage = {
      type: "ticket.not_open",
      ticket_id: String(d.id),
      assignee_id: prevAssignee,
      requester_id: requester,
      subject: d.subject != null ? String(d.subject) : "",
      status: "reassigned",
      time: body.time,
      zendesk_event_id: body.id,
      broadcast_to_all: true,
    };
    return broadcastToHub(env, cleanup, String(d.id));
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
    latest_comment_created_at: e.latest_comment_created_at,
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
  let hubSent: number | null = null;
  let hubSkipped: number | null = null;
  let hubFailed: number | null = null;
  let hubConnected: number | null = null;
  try {
    const clone = resp.clone();
    const body = await clone.json() as Record<string, unknown>;
    hubSent = typeof body.sent === "number" ? body.sent : null;
    hubSkipped = typeof body.skipped === "number" ? body.skipped : null;
    hubFailed = typeof body.failed === "number" ? body.failed : null;
    hubConnected = typeof body.connected === "number" ? body.connected : null;
  } catch { /* non-JSON response — ignore */ }
  const bta = "broadcast_to_all" in outbound ? ` broadcast_to_all=${(outbound as TicketNotOpenMessage).broadcast_to_all}` : "";
  const hubResult = ` hub_status=${resp.status} hub_sent=${hubSent ?? "?"} hub_skipped=${hubSkipped ?? "?"} hub_failed=${hubFailed ?? "?"} hub_connected=${hubConnected ?? "?"}`;
  const assignee = outbound.assignee_id ?? "(null)";
  if (!resp.ok) {
    console.error(`[broadcast] ticket=${ticketId} type=${outbound.type} assignee=${assignee}${bta}${hubResult}`);
  } else {
    console.log(`[broadcast] ticket=${ticketId} type=${outbound.type} assignee=${assignee}${bta}${hubResult}`);
  }
  if (outbound.type === "ticket.open") {
    cleanupRecentOpenBroadcasts();
    recentOpenBroadcasts.set(ticketId, {
      assignee_id: outbound.assignee_id ?? null,
      sent: hubSent,
      ts: Date.now(),
    });
  }
  if (
    outbound.type === "ticket.open"
    && (outbound.assignee_id == null || outbound.assignee_id === "")
    && hubSent === 0
  ) {
    console.warn(
      `[broadcast] ticket=${ticketId} ticket.open had no assignee_id and reached 0 subscribed clients — a later assignment webhook must rebroadcast it to notify the agent`,
    );
  }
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
  latest_comment_created_at?: string;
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
      let r: Response;
      try {
        r = await zendeskGet(env, pageUrl);
      } catch (e) {
        console.error(`[scan] search request failed assignee=${aid} path=${pageUrl}:`, e);
        return Response.json(
          { ok: false, error: "scan_search_failed", assignee_id: aid },
          { status: 502 },
        );
      }
      console.log(`[scan] search status=${r.status} assignee=${aid}`);
      if (!r.ok) {
        const detail = await r.text().catch(() => "");
        console.error(`[scan] search failed assignee=${aid} status=${r.status} detail=${detail.slice(0, 300)}`);
        return Response.json(
          { ok: false, error: "scan_search_failed", assignee_id: aid, zendesk_status: r.status },
          { status: 502 },
        );
      }

      let data: Record<string, unknown>;
      try {
        data = (await r.json()) as Record<string, unknown>;
      } catch (e) {
        console.error(`[scan] invalid search JSON assignee=${aid} path=${pageUrl}:`, e);
        return Response.json(
          { ok: false, error: "scan_invalid_json", assignee_id: aid },
          { status: 502 },
        );
      }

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
        try {
          const u = new URL(next);
          pageUrl = u.pathname + u.search;
        } catch (e) {
          console.error(`[scan] invalid next_page assignee=${aid} value=${JSON.stringify(next)}:`, e);
          return Response.json(
            { ok: false, error: "scan_invalid_next_page", assignee_id: aid },
            { status: 502 },
          );
        }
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
          latest_comment_created_at: e.latest_comment_created_at,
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
// POST /tickets/{id}/comment  — add public/internal comment without status change
// ---------------------------------------------------------------------------

async function handleTicketComment(url: URL, request: Request, env: Env): Promise<Response> {
  const match = url.pathname.match(/^\/tickets\/(\d+)\/comment$/);
  if (!match) {
    return new Response("Expected /tickets/{id}/comment", { status: 400 });
  }
  const ticketId = match[1];

  let body: TicketCommentRequest;
  try {
    body = (await request.json()) as TicketCommentRequest;
  } catch {
    return new Response("Invalid JSON", { status: 400 });
  }

  const comment = typeof body.comment === "string" ? body.comment.trim() : "";
  if (!comment) {
    return Response.json({ error: "comment field required" }, { status: 400 });
  }

  const publicComment = body.public_comment === true;
  console.log(
    `[ticket-comment] ticket=${ticketId} comment=yes public_comment=${publicComment}`,
  );

  const r = await zendeskPut(env, `/api/v2/tickets/${ticketId}.json`, {
    ticket: {
      comment: {
        body: comment,
        public: publicComment,
      },
    },
  });

  const text = await r.text();
  console.log(`[ticket-comment] zendesk response status=${r.status} ticket=${ticketId}`);

  if (!r.ok) {
    return Response.json({ ok: false, zendesk_status: r.status, detail: text }, { status: 502 });
  }

  return Response.json({
    ok: true,
    ticket_id: ticketId,
    comment_added: true,
    public_comment: publicComment,
  });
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

  let body: TicketStatusUpdateRequest;
  try {
    body = (await request.json()) as TicketStatusUpdateRequest;
  } catch {
    return new Response("Invalid JSON", { status: 400 });
  }

  const status = String(body.status ?? "");
  if (!status) {
    return Response.json({ error: "status field required" }, { status: 400 });
  }

  const comment = typeof body.comment === "string" ? body.comment.trim() : "";
  const publicComment = body.public_comment === true;
  console.log(
    `[ticket-update] ticket=${ticketId} status=${status} comment=${comment ? "yes" : "none"} public_comment=${publicComment}`,
  );
  const ticket: Record<string, unknown> = { status };
  if (comment) {
    ticket.comment = { body: comment, public: publicComment };
  }
  const r = await zendeskPut(env, `/api/v2/tickets/${ticketId}.json`, { ticket });

  const text = await r.text();
  console.log(`[ticket-update] zendesk response status=${r.status} ticket=${ticketId}`);

  if (!r.ok) {
    return Response.json({ ok: false, zendesk_status: r.status, detail: text }, { status: 502 });
  }

  return Response.json({
    ok: true,
    ticket_id: ticketId,
    status,
    comment_added: Boolean(comment),
    public_comment: Boolean(comment) && publicComment,
  });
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
