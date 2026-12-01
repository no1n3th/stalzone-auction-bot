import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api, DealsSummary, Notification } from "../api";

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

export default function DashboardPage() {
  const [summary, setSummary] = useState<DealsSummary | null>(null);
  const [events, setEvents] = useState<Notification[]>([]);

  useEffect(() => {
    api.dealsSummary().then(setSummary).catch(() => setSummary(null));
    api.notifications(8).then(setEvents).catch(() => setEvents([]));
  }, []);

  return (
    <div className="space-y-6">
      <h1 className="text-2xl font-semibold">Обзор</h1>

      <div className="grid grid-cols-2 gap-4 md:grid-cols-4">
        <StatCard label="Реализованный профит" value={summary ? fmt(summary.realized_profit) : "—"} accent />
        <StatCard label="ROI" value={summary ? `${summary.roi_pct}%` : "—"} />
        <StatCard label="Текущий баланс" value={summary ? fmt(summary.balance) : "—"} />
        <StatCard label="Прогноз баланса" value={summary ? fmt(summary.projected_balance) : "—"} />
      </div>

      <section className="card anim-card p-5">
        <div className="mb-3 flex items-center justify-between">
          <h2 className="font-medium">Последние сигналы</h2>
          <Link to="/feed" className="text-sm text-aqua transition-opacity hover:opacity-75">
            Вся лента →
          </Link>
        </div>
        {events.length === 0 ? (
          <p className="text-sm text-mist/50">Пока тихо. Сканер работает — сигналы появятся здесь.</p>
        ) : (
          <ul className="divide-y divide-mist/5">
            {events.map((e, i) => (
              <li key={e.id} className="anim-feed-item flex items-center gap-3 py-2 text-sm" style={{ animationDelay: `${i * 40}ms` }}>
                <span className="badge">{EVENT_LABEL[e.event_type] ?? e.event_type}</span>
                <span className="truncate">{String(e.payload.title ?? e.item_id)}</span>
                <span className="ml-auto text-xs text-mist/40">
                  {new Date(e.created_at).toLocaleString("ru-RU")}
                </span>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}

function StatCard({ label, value, accent = false }: { label: string; value: string; accent?: boolean }) {
  return (
    <div className="card anim-card p-4">
      <div className="text-xs uppercase tracking-wide text-mist/50">{label}</div>
      <div className={`mt-1 text-xl font-semibold ${accent ? "text-aqua" : ""}`}>{value}</div>
    </div>
  );
}

function fmt(v: number): string {
  return `${v.toLocaleString("ru-RU", { maximumFractionDigits: 0 })} ₽`;
}
