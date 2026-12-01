import { useEffect, useMemo, useState } from "react";
import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { api, Artifact, DailyPrice } from "../api";

export default function MarketPage() {
  const [artifacts, setArtifacts] = useState<Artifact[]>([]);
  const [query, setQuery] = useState("");
  const [category, setCategory] = useState<string>("all");
  const [selected, setSelected] = useState<Artifact | null>(null);
  const [prices, setPrices] = useState<DailyPrice[]>([]);
  const [forecast, setForecast] = useState<number[]>([]);
  const [minPrice, setMinPrice] = useState<number | null>(null);
  const [loadingChart, setLoadingChart] = useState(false);

  useEffect(() => {
    api.artifacts().then(setArtifacts).catch(() => setArtifacts([]));
  }, []);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return artifacts.filter(
      (a) =>
        (category === "all" || a.category === category) &&
        (!q || a.name.toLowerCase().includes(q) || a.item_id.includes(q)),
    );
  }, [artifacts, query, category]);

  function select(a: Artifact) {
    setSelected(a);
    setLoadingChart(true);
    setPrices([]);
    setForecast([]);
    setMinPrice(null);
    const quality = a.min_quality ?? 0;
    const upgrade = a.upgrades.length ? Math.min(...a.upgrades) : 0;
    Promise.allSettled([
      api.dailyPrices(a.item_id, quality, upgrade).then(setPrices),
      api.forecast(a.item_id, quality, upgrade).then((r) => setForecast(r.forecast)),
      api.marketPrice(a.item_id, quality, upgrade).then((m) => setMinPrice(m.min_price)),
    ]).finally(() => setLoadingChart(false));
  }

  const chartData = useMemo(() => {
    const base = prices.map((p) => ({
      day: p.day.slice(5),
      avg: p.avg_price,
      volume: p.volume,
      forecast: null as number | null,
    }));
    if (forecast.length && base.length) {
      const last = base[base.length - 1];
      forecast.forEach((v, i) => {
        base.push({
          day: `+${i + 1}`,
          avg: null as unknown as number,
          volume: 0,
          forecast: i === 0 ? (last.avg as number) : v,
        });
      });
      base[base.length - forecast.length - 1].forecast = base[base.length - forecast.length - 1].avg;
    }
    return base;
  }, [prices, forecast]);

  return (
    <div className="space-y-6">
      <h1 className="text-2xl font-semibold">Рынок</h1>

      <div className="card anim-card flex flex-wrap items-center gap-3 p-4">
        <input
          className="input max-w-xs flex-1"
          placeholder="Поиск по названию или id…"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
        <div className="flex gap-2">
          {["all", "liquid", "illiquid"].map((c) => (
            <button
              key={c}
              className={`btn ${category === c ? "btn-primary" : "btn-ghost"}`}
              onClick={() => setCategory(c)}
            >
              {c === "all" ? "Все" : c === "liquid" ? "Ликвид" : "Неликвид"}
            </button>
          ))}
        </div>
        <span className="ml-auto text-xs text-mist/40">{filtered.length} предметов</span>
      </div>

      <div className="grid gap-6 lg:grid-cols-5">
        <section className="card anim-card max-h-[560px] overflow-y-auto p-2 lg:col-span-2">
          {filtered.length === 0 ? (
            <p className="p-4 text-sm text-mist/50">Ничего не найдено.</p>
          ) : (
            <ul>
              {filtered.map((a, i) => (
                <li key={a.item_id} className="anim-feed-item" style={{ animationDelay: `${Math.min(i, 20) * 25}ms` }}>
                  <button
                    onClick={() => select(a)}
                    className={`row-anim flex w-full items-center gap-3 rounded-xl px-3 py-2 text-left text-sm ${
                      selected?.item_id === a.item_id ? "bg-aqua/10 ring-1 ring-aqua/40" : ""
                    }`}
                  >
                    <span className={`badge ${a.category === "liquid" ? "!bg-aqua/15 !text-aqua" : ""}`}>
                      {a.category === "liquid" ? "ликв" : "неликв"}
                    </span>
                    <span className="truncate">{a.name}</span>
                    <span className="ml-auto text-xs text-mist/40">{a.item_id}</span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </section>

        <section className="card anim-card min-h-[420px] p-5 lg:col-span-3">
          {!selected ? (
            <div className="flex h-full min-h-[380px] items-center justify-center text-sm text-mist/40">
              Выберите предмет слева, чтобы увидеть историю цен и прогноз
            </div>
          ) : (
            <>
              <div className="mb-4 flex flex-wrap items-baseline gap-3">
                <h2 className="text-lg font-medium">{selected.name}</h2>
                <span className="text-xs text-mist/40">
                  {selected.item_id} · порог {selected.profit_threshold_pct ?? "по таблице"}%
                </span>
                <span className="ml-auto text-sm">
                  {minPrice != null ? (
                    <>
                      мин. на ауке: <span className="font-semibold text-aqua">{fmt(minPrice)}</span>
                    </>
                  ) : (
                    <span className="text-mist/40">мин. цена: —</span>
                  )}
                </span>
              </div>
              {loadingChart ? (
                <div className="skeleton h-[320px] w-full rounded-xl" />
              ) : chartData.length === 0 ? (
                <div className="flex h-[320px] items-center justify-center text-sm text-mist/40">
                  Истории продаж пока нет — накапливается сканером
                </div>
              ) : (
                <div className="anim-feed-item h-[320px]">
                  <ResponsiveContainer width="100%" height="100%">
                    <AreaChart data={chartData} margin={{ top: 8, right: 8, left: 8, bottom: 0 }}>
                      <defs>
                        <linearGradient id="avgFill" x1="0" y1="0" x2="0" y2="1">
                          <stop offset="0%" stopColor="#98ebe8" stopOpacity={0.35} />
                          <stop offset="100%" stopColor="#98ebe8" stopOpacity={0.02} />
                        </linearGradient>
                      </defs>
                      <CartesianGrid stroke="#cbe3f0" strokeOpacity={0.06} vertical={false} />
                      <XAxis
                        dataKey="day"
                        tick={{ fill: "#cbe3f0", opacity: 0.45, fontSize: 11 }}
                        tickLine={false}
                        axisLine={false}
                      />
                      <YAxis
                        tick={{ fill: "#cbe3f0", opacity: 0.45, fontSize: 11 }}
                        tickLine={false}
                        axisLine={false}
                        width={90}
                        tickFormatter={(v: number) => fmt(v)}
                      />
                      <Tooltip
                        contentStyle={{
                          background: "#202021",
                          border: "1px solid rgba(152,235,232,0.25)",
                          borderRadius: 12,
                          color: "#cbe3f0",
                          fontSize: 12,
                        }}
                        formatter={(v: unknown, name: unknown) => [
                          typeof v === "number" ? fmt(v) : "—",
                          name === "avg" ? "средняя" : "прогноз",
                        ]}
                      />
                      <Area
                        type="monotone"
                        dataKey="avg"
                        stroke="#98ebe8"
                        strokeWidth={2}
                        fill="url(#avgFill)"
                        isAnimationActive
                        animationDuration={700}
                        dot={false}
                        activeDot={{ r: 3 }}
                      />
                      {forecast.length > 0 && (
                        <Area
                          type="monotone"
                          dataKey="forecast"
                          stroke="#cbe3f0"
                          strokeDasharray="5 4"
                          strokeWidth={1.5}
                          fill="none"
                          isAnimationActive
                          animationDuration={700}
                          dot={false}
                        />
                      )}
                    </AreaChart>
                  </ResponsiveContainer>
                </div>
              )}
            </>
          )}
        </section>
      </div>
    </div>
  );
}

function fmt(v: number): string {
  return `${v.toLocaleString("ru-RU", { maximumFractionDigits: 0 })} ₽`;
}
