import type { Env, HubOutboundMessage, SocketAttachment } from "./types";

const HUB_INSTANCE_NAME = "zendesknotifier";

export class ZendeskNotifierHub implements DurableObject {
  constructor(
    private readonly ctx: DurableObjectState,
    _env: Env
  ) {}

  async fetch(request: Request): Promise<Response> {
    const url = new URL(request.url);

    if (url.pathname === "/broadcast" && request.method === "POST") {
      return this.handleBroadcast(request);
    }

    const upgrade = request.headers.get("Upgrade");
    if (upgrade?.toLowerCase() === "websocket") {
      // Identify the connecting client so post-mortem log review can tell
      // "the user's tray app" from "a colleague's app" / a stale session.
      // CF-Connecting-IP is set by Cloudflare's edge for real-client IP.
      const ua = request.headers.get("User-Agent") ?? "(none)";
      const ip = request.headers.get("CF-Connecting-IP")
        ?? request.headers.get("X-Forwarded-For")
        ?? "(none)";
      console.log(`[hub] ws upgrade ua="${ua}" ip=${ip} connected_before=${this.ctx.getWebSockets().length}`);

      const pair = new WebSocketPair();
      const [client, server] = Object.values(pair);
      this.ctx.acceptWebSocket(server);
      return new Response(null, { status: 101, webSocket: client });
    }

    return new Response("Not found", { status: 404 });
  }

  /**
   * Returns a short, log-safe description of the subscriber filter attached
   * to a socket. Used in broadcast-skipped and close logs so the operator can
   * see *why* a delivery was filtered without cross-referencing subscribe
   * events by hand.
   */
  private describeFilter(ws: WebSocket): string {
    let raw: unknown;
    try {
      raw = ws.deserializeAttachment();
    } catch {
      return "(attachment_error)";
    }
    if (raw == null || raw === "") return "(no_subscription)";
    try {
      const att = JSON.parse(raw as string) as SocketAttachment;
      const ids = Array.isArray(att.assignee_ids) ? att.assignee_ids : [];
      return `[${ids.join(",")}]`;
    } catch {
      return "(bad_attachment)";
    }
  }

  private async handleBroadcast(request: Request): Promise<Response> {
    let msg: HubOutboundMessage;
    try {
      msg = (await request.json()) as HubOutboundMessage;
    } catch {
      return new Response("Invalid JSON", { status: 400 });
    }

    if (msg.type !== "ticket.open" && msg.type !== "ticket.not_open") {
      return new Response("Invalid message type", { status: 400 });
    }

    const payload = JSON.stringify(msg);
    const sockets = this.ctx.getWebSockets();
    let sent = 0;
    let failed = 0;

    let skipped = 0;
    // Capture filters of skipped sockets (first N) so the broadcast log
    // explains *why* delivery was filtered out without requiring a separate
    // query for the matching subscribe event.
    const SKIP_FILTER_SAMPLE = 5;
    const skippedFilters: string[] = [];
    for (const ws of sockets) {
      if (!this.shouldDeliver(ws, msg)) {
        skipped++;
        if (skippedFilters.length < SKIP_FILTER_SAMPLE) {
          skippedFilters.push(this.describeFilter(ws));
        }
        continue;
      }
      try {
        ws.send(payload);
        sent++;
      } catch (err) {
        failed++;
        console.error(`[hub] ws.send failed for ticket=${msg.ticket_id}: ${err}`);
        try { ws.close(1011, "send failed"); } catch { /* already closed */ }
      }
    }

    const bta = ("broadcast_to_all" in msg && msg.broadcast_to_all) ? " broadcast_to_all" : "";
    const skipDetail = skipped > 0
      ? ` skipped_filters=${skippedFilters.join("|")}${skipped > skippedFilters.length ? "..." : ""}`
      : "";
    console.log(`[hub] broadcast ticket=${msg.ticket_id} type=${msg.type} assignee=${msg.assignee_id ?? "(null)"}${bta}: sent=${sent} skipped=${skipped} failed=${failed} connected=${sockets.length}${skipDetail}`);
    return Response.json({ ok: true, sent, skipped, failed, connected: sockets.length });
  }

  /**
   * No subscription attachment → receive all events.
   * Subscribed with non-empty assignee_ids → only if ticket assignee matches one of them.
   * Subscribed with empty assignee_ids → no events (nothing selected to monitor).
   *
   * Real non-open cleanup events can be broadcast broadly so every client gets a
   * chance to drop stale local SLA state even if Zendesk omitted or changed the
   * assignee id in the webhook payload.
   */
  private shouldDeliver(ws: WebSocket, msg: HubOutboundMessage): boolean {
    if (
      msg.type === "ticket.not_open"
      && (msg.broadcast_to_all || msg.assignee_id == null || msg.assignee_id === "")
    ) {
      return true;
    }

    const raw = ws.deserializeAttachment();
    if (raw == null || raw === "") return true;

    let attachment: SocketAttachment;
    try {
      attachment = JSON.parse(raw as string) as SocketAttachment;
    } catch {
      return true;
    }

    const ids = attachment.assignee_ids;
    if (!Array.isArray(ids)) return true;
    if (ids.length === 0) return false;

    if (msg.assignee_id == null || msg.assignee_id === "") return false;
    return ids.includes(msg.assignee_id);
  }

  async webSocketMessage(ws: WebSocket, message: string | ArrayBuffer): Promise<void> {
    if (typeof message !== "string") return;

    let data: unknown;
    try {
      data = JSON.parse(message);
    } catch {
      return;
    }

    if (!data || typeof data !== "object") return;
    const rec = data as Record<string, unknown>;
    if (rec.type !== "subscribe") return;

    const raw = rec.assignee_ids;
    const assignee_ids = Array.isArray(raw) ? raw.map((id) => String(id)) : [];
    const attachment: SocketAttachment = { assignee_ids };
    ws.serializeAttachment(JSON.stringify(attachment));
    console.log(`[hub] subscribe: assignee_ids=[${assignee_ids.join(",")}] count=${assignee_ids.length}`);
  }

  async webSocketClose(ws: WebSocket, code: number, reason: string, wasClean: boolean): Promise<void> {
    // Logging the filter that was attached to this socket lets the operator
    // tie a close event back to the corresponding `[hub] subscribe` line
    // without having to scan a wide window of unrelated subscribes.
    const filter = this.describeFilter(ws);
    const remaining = this.ctx.getWebSockets().length;
    console.log(`[hub] socket closed: code=${code} reason=${reason} clean=${wasClean} filter=${filter} connected_after=${remaining}`);
  }

  async webSocketError(ws: WebSocket, error: unknown): Promise<void> {
    console.error(`[hub] socket error:`, error);
    try { ws.close(1011, "error"); } catch { /* already closed */ }
  }
}

export function hubIdFromName(ns: DurableObjectNamespace): DurableObjectId {
  return ns.idFromName(HUB_INSTANCE_NAME);
}
