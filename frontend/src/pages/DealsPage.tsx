import { useEffect, useMemo, useState } from "react";
import { api, Deal, ItemSearchResult } from "../api";

type SortKey = "created_at" | "buy_price" | "item_id";

const QUALITY = ["Обычная", "Необычная", "Редкая", "Особая", "Исключительная", "Легендарная"];

export default function DealsPage() {
  const [deals, setDeals] = useState<Deal[]>([]);
  const [filter, setFilter] = useState<string>("");
  const [itemFilter, setItemFilter] = useState("");
  const [sortKey, setSortKey] = useState<SortKey>("created_at");
  const [sortAsc, setSortAsc] = useState(false);
  const [showForm, setShowForm] = useState(false);
  const [error, setError] = useState("");

  const reload = () => {
    api
      .listDeals({ status: filter || undefined, item_id: itemFilter || undefined })
      .then(setDeals)
      .catch((e) => setError(String(e)));
  };

  useEffect(reload, [filter, itemFilter]);

  const sorted = useMemo(() => {
    const arr = [...deals];
    arr.sort((a, b) => {
      const va = a[sortKey] ?? "";
      const vb = b[sortKey] ?? "";
      const cmp = va < vb ? -1 : va > vb ? 1 : 0;
      return sortAsc ? cmp : -cmp;
    });
    return arr;
  }, [deals, sortKey, sortAsc]);

  const toggleSort = (key: SortKey) => {
    if (sortKey === key) setSortAsc((v) => !v);
    else setSortKey(key);
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-2xl font-semibold">Сделки</h1>
        <div className="ml-auto flex items-center gap-2">
          <select className="input text-sm" value={filter} onChange={(e) => setFilter(e.target.value)}>
            <option value="">Все статусы</option>
            <option value="open">Открытые</option>
            <option value="closed">Закрытые</option>
          </select>
          <input
            className="input w-40 text-sm"
            placeholder="item_id фильтр"
            value={itemFilter}
            onChange={(e) => setItemFilter(e.target.value)}
          />
          <button className="btn btn-primary text-sm" onClick={() => setShowForm((v) => !v)}>
            + Сделка
          </button>
        </div>
      </div>

      {showForm && (
        <NewDealForm
          onCreated={() => {
            setShowForm(false);
            reload();
          }}
        />
      )}
      {error && <div className="card border-red-400/40 p-3 text-sm text-red-300">{error}</div>}

      <div className="card anim-card overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-mist/10 text-left text-xs uppercase text-mist/50">
              <Th label="Предмет" active={sortKey === "item_id"} asc={sortAsc} onClick={() => toggleSort("item_id")} />
              <th className="px-4 py-3">Редкость</th>
              <th className="px-4 py-3">Заточка</th>
              <th className="px-4 py-3">Кол-во</th>
              <Th label="Покупка" active={sortKey === "buy_price"} asc={sortAsc} onClick={() => toggleSort("buy_price")} />
              <th className="px-4 py-3">Продажа</th>
              <th className="px-4 py-3">Профит</th>
              <th className="px-4 py-3">Статус</th>
              <Th label="Создана" active={sortKey === "created_at"} asc={sortAsc} onClick={() => toggleSort("created_at")} />
              <th className="px-4 py-3" />
            </tr>
          </thead>
          <tbody>
            {sorted.map((deal, i) => (
              <DealRow key={deal.id} deal={deal} index={i} onChanged={reload} />
            ))}
            {sorted.length === 0 && (
              <tr>
                <td colSpan={10} className="px-4 py-8 text-center text-mist/45">
                  Сделок нет. Добавьте первую — кнопка «+ Сделка».
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function Th({ label, active, asc, onClick }: { label: string; active: boolean; asc: boolean; onClick: () => void }) {
  return (
    <th className="cursor-pointer select-none px-4 py-3 transition-colors hover:text-aqua" onClick={onClick}>
      {label} {active ? (asc ? "↑" : "↓") : ""}
    </th>
  );
}

function DealRow({ deal, index, onChanged }: { deal: Deal; index: number; onChanged: () => void }) {
  const [editing, setEditing] = useState(false);
  const [buyPrice, setBuyPrice] = useState(String(deal.buy_price));
  const [note, setNote] = useState(deal.note);
  const [busy, setBusy] = useState(false);

  const save = async () => {
    setBusy(true);
    try {
      await api.updateDeal(deal.id, deal.version, { buy_price: Number(buyPrice), note });
      setEditing(false);
      onChanged();
    } finally {
      setBusy(false);
    }
  };

  const close = async () => {
    const price = window.prompt("Цена продажи (за штуку):");
    if (!price) return;
    await api.closeDeal(deal.id, deal.version, Number(price));
    onChanged();
  };

  const remove = async () => {
    if (!window.confirm("Удалить сделку?")) return;
    await api.deleteDeal(deal.id);
    onChanged();
  };

  return (
    <tr className="row-anim border-b border-mist/5 anim-feed-item" style={{ animationDelay: `${Math.min(index * 25, 300)}ms` }}>
      <td className="px-4 py-2.5 font-medium">{deal.item_id}</td>
      <td className="px-4 py-2.5 text-mist/70">{QUALITY[deal.rarity] ?? deal.rarity}</td>
      <td className="px-4 py-2.5">+{deal.upgrade}</td>
      <td className="px-4 py-2.5">{deal.amount}</td>
      <td className="px-4 py-2.5">
        {editing ? (
          <input className="input w-24 px-2 py-1 text-sm" value={buyPrice} onChange={(e) => setBuyPrice(e.target.value)} />
        ) : (
          deal.buy_price.toLocaleString("ru-RU")
        )}
      </td>
      <td className="px-4 py-2.5">{deal.sell_price?.toLocaleString("ru-RU") ?? "—"}</td>
      <td className={`px-4 py-2.5 ${deal.net_profit != null && deal.net_profit >= 0 ? "text-aqua" : "text-red-300"}`}>
        {deal.net_profit != null ? `${deal.net_profit.toLocaleString("ru-RU")} (${deal.roi_pct}%)` : "—"}
      </td>
      <td className="px-4 py-2.5">
        <span className={`badge ${deal.status === "open" ? "border-aqua/40 text-aqua" : "text-mist/50"}`}>
          {deal.status === "open" ? "открыта" : "закрыта"}
        </span>
      </td>
      <td className="px-4 py-2.5 text-xs text-mist/45">{new Date(deal.created_at).toLocaleDateString("ru-RU")}</td>
      <td className="px-4 py-2.5">
        <div className="flex gap-1.5">
          {editing ? (
            <button className="btn btn-primary px-2 py-1 text-xs" disabled={busy} onClick={save}>
              OK
            </button>
          ) : (
            <button className="btn btn-ghost px-2 py-1 text-xs" onClick={() => setEditing(true)}>
              ✎
            </button>
          )}
          {deal.status === "open" && (
            <button className="btn btn-ghost px-2 py-1 text-xs" onClick={close}>
              Продать
            </button>
          )}
          <button className="btn btn-ghost px-2 py-1 text-xs text-red-300/80" onClick={remove}>
            ✕
          </button>
        </div>
      </td>
    </tr>
  );
}

function NewDealForm({ onCreated }: { onCreated: () => void }) {
  const [itemId, setItemId] = useState("");
  const [suggestions, setSuggestions] = useState<ItemSearchResult[]>([]);
  const [rarity, setRarity] = useState(0);
  const [upgrade, setUpgrade] = useState(0);
  const [amount, setAmount] = useState(1);
  const [buyPrice, setBuyPrice] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (itemId.length < 2) {
      setSuggestions([]);
      return;
    }
    const t = window.setTimeout(() => {
      api.searchItems(itemId).then(setSuggestions).catch(() => setSuggestions([]));
    }, 250);
    return () => window.clearTimeout(t);
  }, [itemId]);

  const submit = async () => {
    setBusy(true);
    try {
      await api.createDeal({ item_id: itemId, rarity, upgrade, amount, buy_price: Number(buyPrice), note });
      onCreated();
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="card anim-card grid grid-cols-2 gap-3 p-4 md:grid-cols-6">
      <div className="relative col-span-2">
        <input className="input w-full text-sm" placeholder="Предмет (поиск)" value={itemId} onChange={(e) => setItemId(e.target.value)} />
        {suggestions.length > 0 && (
          <div className="card absolute z-10 mt-1 max-h-40 w-full overflow-y-auto p-1">
            {suggestions.map((s) => (
              <button
                key={s.item_id}
                className="block w-full rounded px-2 py-1 text-left text-sm transition-colors hover:bg-aqua/10"
                onClick={() => {
                  setItemId(s.item_id);
                  setSuggestions([]);
                }}
              >
                {s.name} <span className="text-mist/40">({s.item_id})</span>
              </button>
            ))}
          </div>
        )}
      </div>
      <select className="input text-sm" value={rarity} onChange={(e) => setRarity(Number(e.target.value))}>
        {QUALITY.map((q, i) => (
          <option key={q} value={i}>
            {q}
          </option>
        ))}
      </select>
      <input className="input text-sm" type="number" min={0} max={15} value={upgrade} onChange={(e) => setUpgrade(Number(e.target.value))} placeholder="+ заточка" />
      <input className="input text-sm" type="number" min={1} value={amount} onChange={(e) => setAmount(Number(e.target.value))} placeholder="Кол-во" />
      <input className="input text-sm" type="number" min={0} value={buyPrice} onChange={(e) => setBuyPrice(e.target.value)} placeholder="Цена покупки" />
      <input className="input col-span-2 text-sm md:col-span-4" value={note} onChange={(e) => setNote(e.target.value)} placeholder="Заметка (необязательно)" />
      <button className="btn btn-primary col-span-2 text-sm" disabled={busy || !itemId || !buyPrice} onClick={submit}>
        Добавить сделку
      </button>
    </div>
  );
}
