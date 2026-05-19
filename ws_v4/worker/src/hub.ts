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
      const pair = new WebSocketPair();
      const [client, server] = Object.values(pair);
      this.ctx.acceptWebSocket(server);
      return new Response(null, { status: 101, webSocket: client });
    }

    return new Response("Not found", { status: 404 });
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

    for (const ws of sockets) {
      if (!this.shouldDeliver(ws, msg.assignee_id)) continue;
      try {
        ws.send(payload);
        sent++;
      } catch {
        // stale socket
      }
    }

    return Response.json({ ok: true, sent, connected: sockets.length });
  }

  /**
   * No subscription attachment → receive all events.
   * Subscribed with non-empty assignee_ids → only if ticket assignee matches one of them.
   * Subscribed with empty assignee_ids → no events (nothing selected to monitor).
   */
  private shouldDeliver(ws: WebSocket, ticketAssigneeId: string | null): boolean {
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

    if (ticketAssigneeId == null || ticketAssigneeId === "") return false;
    return ids.includes(ticketAssigneeId);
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
  }

  async webSocketClose(): Promise<void> {
    // hibernation API: sockets are removed automatically
  }
}

export function hubIdFromName(ns: DurableObjectNamespace): DurableObjectId {
  return ns.idFromName(HUB_INSTANCE_NAME);
}
