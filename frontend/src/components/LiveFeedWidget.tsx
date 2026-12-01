import { useEffect, useRef, useState } from "react";

interface FeedEvent {
  event_type: string;
  item_id: string;
  title: string;
  fields: Record<string, unknown>;
  detected_at: string;
}

const EVENT_EMOJI: Record<string, string> = {
  lot: "💰",
  mid_lot: "🔧",
  dump: "📉",
  meta_exit: "🚪",
  meta_enter: "🚀",
  season_prewarn: "⏳",
  season_start: "🌸",
  season_end: "🍂",
  seasonal_drop: "🧊",
  season_dip_buy: "🛒",
};

/** Live feed widget: floating panel with the latest WS events. */
export default function LiveFeedWidget() {
  const [events, setEvents] = useState<FeedEvent[]>([]);
  const [open, setOpen] = useState(false);
  const [connected, setConnected] = useState(false);
  const wsRef = useRef<WebSocket | null>(null);

  useEffect(() => {
    let cancelled = false;
    let retryTimer: number | undefined;

    const connect = () => {
      const proto = window.location.protocol === "https:" ? "wss" : "ws";
      const ws = new WebSocket(`${proto}://${window.location.host}/api/ws/feed`);
      wsRef.current = ws;
      ws.onopen = () => setConnected(true);
      ws.onmessage = (msg) => {
        try {
          const event = JSON.parse(msg.data as string) as FeedEvent;
          setEvents((prev) => [event, ...prev].slice(0, 15));
        } catch {
          /* ignore malformed frames */
        }
      };
      ws.onclose = () => {
        setConnected(false);
        if (!cancelled) {
          retryTimer = window.setTimeout(connect, 5000);
        }
      };
    };
    connect();
    return () => {
      cancelled = true;
      if (retryTimer) window.clearTimeout(retryTimer);
      wsRef.current?.close();
    };
  }, []);

  return (
    <div className="fixed bottom-4 right-4 z-30 w-80">
      <button
        onClick={() => setOpen((v) => !v)}
        className="card ml-auto flex items-center gap-2 px-4 py-2 text-sm"
      >
        <span className={`live-dot ${connected ? "" : "opacity-30"}`} />
        Live-лента
        {events.length > 0 && (
          <span className="badge border-aqua/40 text-aqua">{events.length}</span>
        )}
      </button>
      <div
        className={`mt-2 origin-bottom-right transition-all duration-300 ease-smooth ${
          open ? "scale-100 opacity-100" : "pointer-events-none scale-95 opacity-0"
        }`}
      >
        <div className="card max-h-96 overflow-y-auto p-3">
          {events.length === 0 ? (
            <p className="p-2 text-sm text-mist/50">Событий пока нет — ждём сигналы…</p>
          ) : (
            events.map((e, i) => (
              <div key={`${e.detected_at}-${i}`} className="anim-feed-item border-b border-mist/5 px-2 py-2 text-sm last:border-0">
                <div className="flex items-center gap-2">
                  <span>{EVENT_EMOJI[e.event_type] ?? "🔔"}</span>
                  <span className="truncate font-medium">{e.title}</span>
                </div>
                <div className="mt-0.5 text-xs text-mist/45">
                  {new Date(e.detected_at).toLocaleTimeString("ru-RU")}
                </div>
              </div>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
