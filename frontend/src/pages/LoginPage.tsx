import { FormEvent, useState } from "react";
import { api, User } from "../api";

export default function LoginPage({ onLogin }: { onLogin: (u: User) => void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [mode, setMode] = useState<"login" | "register">("login");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      const user =
        mode === "login" ? await api.login(username, password) : await api.register(username, password);
      onLogin(user);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Ошибка");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="flex min-h-full items-center justify-center bg-base px-4">
      <form onSubmit={submit} className="card anim-card w-full max-w-sm p-8">
        <div className="mb-6 flex items-center gap-2 text-xl font-semibold">
          <span className="live-dot" />
          Stal<span className="text-aqua">zone</span>
        </div>
        <label className="mb-1 block text-sm text-mist/60">Логин</label>
        <input
          className="input mb-4 w-full"
          value={username}
          onChange={(e) => setUsername(e.target.value)}
          autoFocus
          required
          minLength={3}
        />
        <label className="mb-1 block text-sm text-mist/60">Пароль</label>
        <input
          className="input mb-4 w-full"
          type="password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          required
          minLength={6}
        />
        {error && (
          <div className="mb-4 rounded-lg border border-red-400/30 bg-red-400/10 px-3 py-2 text-sm text-red-300 anim-feed-item">
            {error}
          </div>
        )}
        <button className="btn btn-primary w-full" disabled={busy}>
          {busy ? "…" : mode === "login" ? "Войти" : "Создать аккаунт"}
        </button>
        <button
          type="button"
          className="mt-3 w-full text-sm text-mist/50 transition-colors hover:text-aqua"
          onClick={() => setMode(mode === "login" ? "register" : "login")}
        >
          {mode === "login" ? "Нет аккаунта? Регистрация" : "Уже есть аккаунт? Войти"}
        </button>
      </form>
    </div>
  );
}
