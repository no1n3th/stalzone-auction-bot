import { useEffect, useState } from "react";
import { AdminStats, api, User } from "../api";

export default function AdminPage() {
  const [stats, setStats] = useState<AdminStats | null>(null);
  const [flags, setFlags] = useState<Record<string, boolean>>({});
  const [config, setConfig] = useState<Record<string, string>>({});
  const [users, setUsers] = useState<User[]>([]);
  const [newFlag, setNewFlag] = useState("");
  const [newKey, setNewKey] = useState("");
  const [newValue, setNewValue] = useState("");
  const [message, setMessage] = useState<string | null>(null);

  function reload() {
    api.adminStats().then(setStats).catch(() => setStats(null));
    api.getFlags().then(setFlags).catch(() => setFlags({}));
    api.getConfig().then(setConfig).catch(() => setConfig({}));
    api.listUsers().then(setUsers).catch(() => setUsers([]));
  }

  useEffect(reload, []);

  async function flash(fn: () => Promise<unknown>, ok: string) {
    try {
      await fn();
      setMessage(ok);
      reload();
    } catch (e) {
      setMessage(e instanceof Error ? e.message : "Ошибка");
    }
    window.setTimeout(() => setMessage(null), 3000);
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center gap-3">
        <h1 className="text-2xl font-semibold">Администрирование</h1>
        {message && <span className="badge anim-feed-item">{message}</span>}
      </div>

      <div className="grid grid-cols-2 gap-4 md:grid-cols-3 lg:grid-cols-6">
        <Stat label="Строк истории" value={stats?.history_rows} />
        <Stat label="Предметов в истории" value={stats?.history_items} />
        <Stat label="DLQ ожидает" value={stats?.dlq_pending} warn={(stats?.dlq_pending ?? 0) > 0} />
        <Stat label="Пользователей" value={stats?.users} />
        <Stat label="Сделок" value={stats?.deals} />
        <Stat label="WS-клиентов" value={stats?.ws_clients} />
      </div>

      <div className="grid gap-6 lg:grid-cols-2">
        <section className="card anim-card p-5">
          <h2 className="mb-3 font-medium">Фичефлаги</h2>
          <ul className="space-y-2">
            {Object.entries(flags).map(([name, enabled], i) => (
              <li
                key={name}
                className="anim-feed-item flex items-center gap-3 text-sm"
                style={{ animationDelay: `${i * 30}ms` }}
              >
                <button
                  role="switch"
                  aria-checked={enabled}
                  onClick={() => flash(() => api.setFlag(name, !enabled), `${name}: ${!enabled ? "вкл" : "выкл"}`)}
                  className={`relative h-6 w-11 shrink-0 rounded-full transition-colors duration-300 ${
                    enabled ? "bg-aqua/80" : "bg-mist/15"
                  }`}
                >
                  <span
                    className={`absolute top-0.5 h-5 w-5 rounded-full bg-base shadow transition-transform duration-300 ease-smooth ${
                      enabled ? "translate-x-[22px]" : "translate-x-0.5"
                    }`}
                  />
                </button>
                <span className="truncate">{name}</span>
              </li>
            ))}
            {Object.keys(flags).length === 0 && (
              <li className="text-sm text-mist/40">Флагов пока нет — создайте первый.</li>
            )}
          </ul>
          <div className="mt-4 flex gap-2">
            <input
              className="input flex-1"
              placeholder="имя флага"
              value={newFlag}
              onChange={(e) => setNewFlag(e.target.value)}
            />
            <button
              className="btn btn-primary"
              disabled={!newFlag.trim()}
              onClick={() =>
                flash(() => api.setFlag(newFlag.trim(), true), `${newFlag.trim()}: вкл`)
              }
            >
              Добавить
            </button>
          </div>
        </section>

        <section className="card anim-card p-5">
          <h2 className="mb-3 font-medium">Конфигурация</h2>
          <ul className="max-h-56 space-y-2 overflow-y-auto pr-1">
            {Object.entries(config).map(([key, value], i) => (
              <li
                key={key}
                className="anim-feed-item flex items-center gap-2 text-sm"
                style={{ animationDelay: `${i * 20}ms` }}
              >
                <span className="w-44 shrink-0 truncate text-mist/60">{key}</span>
                <input
                  className="input flex-1 !py-1 text-xs"
                  defaultValue={value}
                  onBlur={(e) => {
                    if (e.target.value !== value) {
                      flash(() => api.setConfig(key, e.target.value), `${key} сохранён`);
                    }
                  }}
                />
              </li>
            ))}
            {Object.keys(config).length === 0 && (
              <li className="text-sm text-mist/40">Переопределений нет — действуют значения из .env.</li>
            )}
          </ul>
          <div className="mt-4 flex gap-2">
            <input
              className="input w-40"
              placeholder="ключ"
              value={newKey}
              onChange={(e) => setNewKey(e.target.value)}
            />
            <input
              className="input flex-1"
              placeholder="значение"
              value={newValue}
              onChange={(e) => setNewValue(e.target.value)}
            />
            <button
              className="btn btn-primary"
              disabled={!newKey.trim()}
              onClick={() =>
                flash(() => api.setConfig(newKey.trim(), newValue), `${newKey.trim()} сохранён`)
              }
            >
              Задать
            </button>
          </div>
        </section>
      </div>

      <div className="grid gap-6 lg:grid-cols-2">
        <section className="card anim-card p-5">
          <h2 className="mb-3 font-medium">Очередь Discord (DLQ)</h2>
          <p className="mb-4 text-sm text-mist/50">
            Недоставленные уведомления:{" "}
            <span className={stats && stats.dlq_pending > 0 ? "font-semibold text-red-300" : "text-aqua"}>
              {stats?.dlq_pending ?? "—"}
            </span>
          </p>
          <button
            className="btn btn-primary"
            onClick={() => flash(async () => {
              const r = await api.replayDlq();
              setMessage(`DLQ: отправлено ${r.sent}, ошибок ${r.failed}`);
            }, "DLQ обработан")}
          >
            Переотправить сейчас
          </button>
        </section>

        <section className="card anim-card p-5">
          <h2 className="mb-3 font-medium">Пользователи</h2>
          <ul className="divide-y divide-mist/5">
            {users.map((u, i) => (
              <li
                key={u.username}
                className="anim-feed-item flex items-center gap-3 py-2 text-sm"
                style={{ animationDelay: `${i * 30}ms` }}
              >
                <span className="font-medium">{u.username}</span>
                {u.is_admin && <span className="badge !bg-aqua/15 !text-aqua">admin</span>}
                <button
                  className="btn btn-ghost ml-auto !py-1 !text-xs text-red-300"
                  onClick={() => {
                    if (window.confirm(`Удалить пользователя ${u.username}?`)) {
                      flash(() => api.deleteUser(u.username), `${u.username} удалён`);
                    }
                  }}
                >
                  Удалить
                </button>
              </li>
            ))}
          </ul>
        </section>
      </div>
    </div>
  );
}

function Stat({ label, value, warn = false }: { label: string; value?: number; warn?: boolean }) {
  return (
    <div className="card anim-card p-4">
      <div className="text-xs uppercase tracking-wide text-mist/50">{label}</div>
      <div className={`mt-1 text-xl font-semibold ${warn ? "text-red-300" : ""}`}>
        {value ?? "—"}
      </div>
    </div>
  );
}
