export interface Env {
  HUB: DurableObjectNamespace;
  ZENDESK_SUBDOMAIN: string;
  ZENDESK_EMAIL: string;
  ZENDESK_TOKEN: string;
}

/** Outbound message to tray clients */
export interface TicketOpenMessage {
  type: "ticket.open";
  ticket_id: string;
  assignee_id: string | null;
  requester_id: string | null;
  subject: string;
  status: string;
  time: string;
  zendesk_event_id: string;
  requester_email?: string;
  requester_name?: string;
  latest_comment_body?: string;
  latest_comment_channel?: string;
}

export interface TicketNotOpenMessage {
  type: "ticket.not_open";
  ticket_id: string;
  assignee_id: string | null;
  requester_id: string | null;
  subject: string;
  status: string;
  time: string;
  zendesk_event_id: string;
}

export type HubOutboundMessage = TicketOpenMessage | TicketNotOpenMessage;

export interface TicketStatusUpdateRequest {
  status: string;
  comment?: string;
  public_comment?: boolean;
}

/** Zendesk webhook payload — covers status_changed and agent_assignment_changed */
export interface ZendeskWebhook {
  id: string;
  type: string;
  time: string;
  event: {
    current: string;
    previous?: string;
  };
  detail: {
    id: string;
    assignee_id?: string | null;
    requester_id?: string | null;
    subject?: string | null;
    status?: string | null;
  };
}

export interface SubscribeMessage {
  type: "subscribe";
  assignee_ids: string[];
}

export interface SocketAttachment {
  assignee_ids: string[];
}
