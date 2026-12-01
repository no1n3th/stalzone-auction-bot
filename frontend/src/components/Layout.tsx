import { NavLink, Outlet } from "react-router-dom";
import { api, User } from "../api";
import LiveFeedWidget from "./LiveFeedWidget";

interface Props {
  user: User;
  onLogout: () => void;
}

const LINKS = [
  { to: "/", label: "Обзор" },
  { to: "/deals", label: "Сделки" },
  { to: "/market", label: "Рынок" },
  { to: "/feed", label: "Лента" },
];

export default function Layout({ user, onLogout }: Props) {
  return (
    <div className="min-h-full bg-base text-mist">
      <header className="sticky top-0 z-20 border-b border-mist/10 bg-base/85 backdrop-blur">
        <div className="mx-auto flex max-w-6xl items-center gap-4 px-4 py-3">
          <div className="flex items-center gap-2 font-semibold tracking-wide">
            <span className="live-dot" />
            <span>
              Stal<span className="text-aqua">zone</span>
            </span>
          </div>
          <nav className="ml-4 flex gap-1">
            {LINKS.map((l) => (
              <NavLink key={l.to} to={l.to} end={l.to === "/"} className={({ isActive }) => `nav-link ${isActive ? "active" : ""}`}>
                {l.label}
              </NavLink>
            ))}
            {user.is_admin && (
              <NavLink to="/admin" className={({ isActive }) => `nav-link ${isActive ? "active" : ""}`}>
                Админ
              </NavLink>
            )}
          </nav>
          <div className="ml-auto flex items-center gap-3">
            <span className="text-sm text-mist/60">{user.username}</span>
            <button
              className="btn btn-ghost text-sm"
              onClick={() => {
                void api.logout().finally(onLogout);
              }}
            >
              Выйти
            </button>
          </div>
        </div>
      </header>
      <main className="mx-auto max-w-6xl px-4 py-6 anim-page">
        <Outlet />
      </main>
      <LiveFeedWidget />
    </div>
  );
}
