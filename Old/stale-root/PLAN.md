## Zendesk Notifier — Webhook + Durable Object Plan

### Goal
Eliminate frequent Zendesk polling and instead deliver near-real-time notifications to **all running app instances** when Zendesk signals ticket state changes.

### Zendesk configuration
- **Webhook event type**: `zen:event-type:ticket.status_changed`
- **Filter rule**: trigger notification only when `payload.event.current === "OPEN"`
- **Authentication / verification**: none (as configured). Note: this is less secure; acceptable for internal/private endpoints only.

### Cloudflare Worker design
We use Cloudflare Workers + a single Durable Object (DO) as a realtime hub.

- **`POST /webhook`**
  - Receives Zendesk webhook POST payload.
  - Validates JSON.
  - Filters to `type === "zen:event-type:ticket.status_changed"` and `event.current === "OPEN"`.
  - Creates a small message:
    - `ticket_id`, `assignee_id`, `subject`, `status`, `time`, `zendesk_event_id`
  - Forwards it to the DO’s broadcast endpoint.

- **`GET /ws` (WebSocket upgrade)**
  - Tray app instances connect via WebSocket.
  - Each client may send:
    - `{ "type": "subscribe", "assignee_ids": ["123", "456"] }`
  - If subscribed, the DO filters broadcasts to only those `assignee_id`s. If not subscribed, client receives all events.

- **Durable Object (`/broadcast`)**
  - Holds active WebSocket connections.
  - Broadcasts messages to all clients (or filtered subscribers).
  - Uses `serializeAttachment` / `deserializeAttachment` so subscriptions survive hibernation.

### Cloudflare naming rules (critical)
Cloudflare uses **two** names:

- **Binding name** (what your Worker code accesses via `env.<binding>`):
  - Example: `HUB`, `MY_DURABLE_OBJECT`, or your current `zendesknotification_MyDurableObject`
  - Must match exactly what you reference in code.

- **Class name** (the exported DO class name in your Worker code):
  - Must be a valid JavaScript identifier (letters/numbers/underscore; **no hyphens**).
  - Must match the `export class <ClassName> { ... }` in code **exactly**.

Also:
- **DO instance name** is the string you pass to `idFromName(...)` (e.g. `"zendesknotifier"`). This is what Data Studio asks for when browsing a DO instance by name.

### Client (tray app) changes (high level)
- Replace polling loop with:
  - Connect to `wss://<worker>/ws`
  - Send `subscribe` with the selected assignee IDs (Zendesk user IDs) the client monitors
  - On receiving `ticket.open`, trigger the same toast notification flow as today

### Notes / known trade-offs
- Webhooks are “best effort” and can be duplicated or missed. If you need correctness, add:
  - idempotency (dedupe by Zendesk webhook invocation/event id)
  - a periodic reconciliation (lightweight API sync) or startup sync

