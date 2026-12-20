import { NavLink, Link } from "react-router-dom";
import { Sun, Moon, Settings, HelpCircle, Sparkles } from "lucide-react";
import { useThemeStore } from "@/hooks/useTheme";

const NAV_ITEMS = [
  { to: "/dashboard", label: "Dashboard" },
  { to: "/ingest", label: "Ingest" },
  { to: "/data", label: "Data" },
  { to: "/topology", label: "Topology" },
  { to: "/datasets", label: "Datasets" },
  { to: "/batches", label: "Batches" },
  { to: "/assistant", label: "Assistant", ai: true },
] as const;

const AI_GRADIENT_ID = "lumen-ai-gradient";

/**
 * Sparkles stroked with a blue → violet → lavender gradient (lighter stops in
 * dark mode), with a soft glow on hover. Static: no animation.
 */
function AiSparkles() {
  return (
    <>
      <svg width="0" height="0" aria-hidden="true" className="absolute">
        <defs>
          <linearGradient id={AI_GRADIENT_ID} x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" className="[stop-color:#2563eb] dark:[stop-color:#60a5fa]" />
            <stop offset="55%" className="[stop-color:#7c3aed] dark:[stop-color:#a78bfa]" />
            <stop offset="100%" className="[stop-color:#a78bfa] dark:[stop-color:#ddd6fe]" />
          </linearGradient>
        </defs>
      </svg>
      <Sparkles
        size={14}
        strokeWidth={2}
        color={`url(#${AI_GRADIENT_ID})`}
        aria-hidden="true"
        className="
          shrink-0 transition-[filter] duration-200
          group-hover:brightness-110
          group-hover:drop-shadow-[0_0_4px_rgba(124,58,237,0.35)]
          dark:group-hover:drop-shadow-[0_0_6px_rgba(167,139,250,0.55)]
        "
      />
    </>
  );
}

/** The Assistant label in the same palette as AiSparkles: deeper in light mode, brighter in dark. */
function AiLabel({ children }: { children: string }) {
  return (
    <span
      className="
        bg-linear-to-r bg-clip-text text-transparent
        from-[#2563eb] via-[#6d28d9] to-[#8b5cf6]
        dark:from-[#60a5fa] dark:via-[#a78bfa] dark:to-[#ddd6fe]
        transition-[filter] duration-200
        group-hover:brightness-110
        group-hover:drop-shadow-[0_0_4px_rgba(124,58,237,0.3)]
        dark:group-hover:drop-shadow-[0_0_6px_rgba(167,139,250,0.5)]
      "
    >
      {children}
    </span>
  );
}

export function NavBar({ onShowShortcuts }: { onShowShortcuts?: () => void }) {
  const { theme, toggle } = useThemeStore();

  return (
    <header
      className="
        flex h-14 items-center border-b px-6
        border-zinc-200 bg-white
        dark:border-zinc-800 dark:bg-zinc-950
      "
    >
      <NavLink
        to="/"
        className="mr-8 text-base font-semibold tracking-tight text-zinc-900 dark:text-zinc-100"
      >
        Lumen
      </NavLink>

      <nav className="flex items-center gap-1">
        {NAV_ITEMS.map((item) => (
          <NavLink
            key={item.to}
            to={item.to}
            className={({ isActive }) =>
              `
              relative px-3 py-1.5 text-sm font-medium
              transition-colors duration-150 rounded-md
              ${"ai" in item ? "group inline-flex items-center gap-1.5" : ""}
              ${
                isActive
                  ? "text-zinc-900 bg-zinc-100 dark:text-zinc-100 dark:bg-zinc-800/80"
                  : "text-zinc-500 hover:text-zinc-700 hover:bg-zinc-100 dark:text-zinc-500 dark:hover:text-zinc-300 dark:hover:bg-zinc-800/40"
              }
            `.trim()
            }
          >
            {({ isActive }) => (
              <>
                {"ai" in item ? (
                  <>
                    <AiSparkles />
                    <AiLabel>{item.label}</AiLabel>
                  </>
                ) : (
                  item.label
                )}
                {isActive && (
                  <span className="absolute bottom-0 left-3 right-3 h-px bg-blue-500" />
                )}
              </>
            )}
          </NavLink>
        ))}
      </nav>

      <div className="ml-auto flex items-center gap-1">
        {onShowShortcuts && (
          <button
            onClick={onShowShortcuts}
            className="
              flex h-8 w-8 items-center justify-center rounded-full
              transition-colors duration-150
              text-zinc-400 hover:bg-zinc-100 hover:text-zinc-700
              dark:text-zinc-500 dark:hover:bg-zinc-800 dark:hover:text-zinc-300
            "
            aria-label="Keyboard shortcuts"
            title="Keyboard shortcuts (Shift+?)"
          >
            <HelpCircle size={16} />
          </button>
        )}
        <Link
          to="/settings"
          className="
            flex h-8 w-8 items-center justify-center rounded-full
            transition-colors duration-150
            text-zinc-400 hover:bg-zinc-100 hover:text-zinc-700
            dark:text-zinc-500 dark:hover:bg-zinc-800 dark:hover:text-zinc-300
          "
          aria-label="Settings"
          title="Settings"
        >
          <Settings size={16} />
        </Link>
        <button
          onClick={toggle}
          className="
            flex h-8 w-8 items-center justify-center rounded-full
            transition-colors duration-150
            text-zinc-400 hover:bg-zinc-100 hover:text-zinc-700
            dark:text-zinc-500 dark:hover:bg-zinc-800 dark:hover:text-zinc-300
          "
          aria-label={`Switch to ${theme === "dark" ? "light" : "dark"} mode`}
          title={`Switch to ${theme === "dark" ? "light" : "dark"} mode`}
        >
          {theme === "dark" ? <Sun size={16} /> : <Moon size={16} />}
        </button>
      </div>
    </header>
  );
}
