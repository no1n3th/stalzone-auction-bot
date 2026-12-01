import { useCallback, useEffect, useRef, useState } from "react";
import { api, Notification } from "../api";

const EVENT_LABEL: Record<string, string> = {
  lot: "Лот",
  mid_lot: "Средняя заточка",
  dump: "Дамп",
  meta_exit: "Выход из меты",
  meta_enter: "Вход в мету",
  season_prewarn: "Скоро сезон",
  season_start: "Сезон начался",
  season_end: "Сезон завершён",
  seasonal_drop: "Сезонное падение",
  season_dip_buy: "Dip-buy",
};

const EVENT_FILTERS: [string, string][] = [
  ["", "Все"],
  ["lot", "Лоты"],
  ["mid_lot", "Средняя заточка"],
  ["dump", "Дампы"],
  ["meta_exit", "Выход из меты"],
  ["meta_enter", "Вход в мету"],
  ["seasonal_drop", "Сезонное"],
  ["season_dip_buy", "Dip-buy"],
];

const PAGE_SIZE = 50;

export default function FeedPage() {
  const [events, setEvents] = useState<Notification[]>([]);
  const [filter, setFilter] = useState("");
  const [loading, setLoading] = useState(true);
  const [hasMore, setHasMore] = useState(true);
  const seen = useRef(new Set<number>());

  const load = useCallback(
    (limit: number, replace: boolean) => {
      setLoading(true);
      api
        .notifications(limit, filter || undefined)
        .then((rows) => {
          if (replace) seen.current = new Set();
          const fresh = rows.filter((r) => !seen.current.has(r.id));
          fresh.forEach((r) => seen.current.add(r.id));
          setEvents((prev) => (replace ? rows : [...prev, ...fresh]));
          setHasMore(rows.length >= limit);
        })
        .catch(() => undefined)
        .finally(() => setLoading(false));
    },
    [filter],
  );

  useEffect(() => {
    load(PAGE_SIZE, true);
  }, [load]);

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-2xl font-semibold">Лента событий</h1>
        <span className="live-dot ml-1" title="обновляется вживую" />
        <div className="ml-auto flex flex-wrap gap-2">
          {EVENT_FILTERS.map(([value, label]) => (
            <button
              key={value}
              className={`btn ${filter === value ? "btn-primary" : "btn-ghost"}`}
              onClick={() => setFilter(value)}
            >
              {label}
            </button>
          ))}
        </div>
      </div>

      <section className="card anim-card p-5">
        {events.length === 0 && !loading ? (
          <p className="text-sm text-mist/50">Событий по этому фильтру пока нет.</p>
        ) : (
          <ul className="divide-y divide-mist/5">
            {events.map((e, i) => (
              <li
                key={e.id}
                className="anim-feed-item flex flex-wrap items-center gap-3 py-3 text-sm"
                style={{ animationDelay: `${Math.min(i, 25) * 30}ms` }}
              >
                <span className="badge">{EVENT_LABEL[e.event_type] ?? e.event_type}</span>
                <div className="min-w-0">
                  <div className="truncate font-medium">{String(e.payload.title ?? e.item_id)}</div>
                  <PayloadLine payload={e.payload} />
                </div>
                <span className="ml-auto whitespace-nowrap text-xs text-mist/40">
                  {new Date(e.created_at).toLocaleString("ru-RU")}
                </span>
              </li>
            ))}
          </ul>
        )}
        {loading && <div className="skeleton mt-3 h-10 w-full rounded-xl" />}
        {!loading && hasMore && events.length > 0 && (
          <button
            className="btn btn-ghost mt-4 w-full"
            onClick={() => load(events.length + PAGE_SIZE, true)}
          >
            Показать ещё
          </button>
        )}
      </section>
    </div>
  );
}

function PayloadLine({ payload }: { payload: Record<string, unknown> }) {
  const price = payload.price;
  const profit = payload.profit_pct ?? payload.profit_next;
  return (
    <div className="mt-0.5 flex flex-wrap gap-x-3 text-xs text-mist/50">
      {typeof price === "number" && <span>цена {fmt(price)}</span>}
      {typeof profit === "number" && <span className="text-aqua">+{profit.toFixed(1)}%</span>}
      {typeof payload.quality === "number" && <span>кач. {payload.quality}</span>}
      {typeof payload.upgrade === "number" && payload.upgrade > 0 && (
        <span>+{payload.upgrade}</span>
      )}
    </div>
  );
}

function fmt(v: number): string {
  return `${v.toLocaleString("ru-RU", { maximumFractionDigits: 0 })} ₽`;
}
