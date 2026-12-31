import { API_BASE } from '../api';
import { PAGE_KEYS } from '../lib/appUtils';
import { DashboardIcon, JobsIcon, LibrariesIcon, LogoutIcon, LogsIcon, SettingsIcon } from './icons';
import { Btn, StatusDot } from './ui';

const PAGE_ICONS = {
  dashboard: DashboardIcon,
  libraries: LibrariesIcon,
  jobs: JobsIcon,
  logs: LogsIcon,
  settings: SettingsIcon,
};

function NavLink({ page, active, onNavigate, className, iconClassName }) {
  const Icon = PAGE_ICONS[page];
  return (
    <a
      href={`#${page}`}
      aria-current={active ? 'page' : undefined}
      className={className}
      onClick={(event) => {
        // Leave "open in new tab" and friends to the browser.
        if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        // Navigation goes through the app so unsaved changes can stop it.
        event.preventDefault();
        onNavigate(page);
      }}
    >
      <Icon className={iconClassName} />
      <span className="truncate">{PAGE_KEYS[page]}</span>
    </a>
  );
}

function Sidebar({ activePage, onNavigate, username, onLogout }) {
  return (
    <aside className="sticky top-0 hidden h-dvh w-52 shrink-0 flex-col border-r border-line bg-panel lg:flex">
      <div className="flex h-12 shrink-0 items-center gap-2.5 px-4">
        <img src={`${API_BASE}/branding/logo`} alt="" className="h-6 w-6 object-contain" />
        <span className="text-title font-semibold text-fg">Optimizarr</span>
      </div>
      <nav aria-label="Primary navigation" className="flex flex-1 flex-col gap-0.5 overflow-y-auto p-2">
        {Object.keys(PAGE_KEYS).map((page) => (
          <NavLink
            key={page}
            page={page}
            active={activePage === page}
            onNavigate={onNavigate}
            iconClassName="h-4.5 w-4.5 shrink-0"
            className={`flex items-center gap-2.5 rounded-control px-2.5 py-2 text-body font-medium ${
              activePage === page
                ? 'bg-accent-soft text-accent'
                : 'text-fg-secondary hover:bg-raised hover:text-fg'
            }`}
          />
        ))}
      </nav>
      <div className="flex shrink-0 items-center justify-between gap-2 border-t border-line p-3">
        <span className="min-w-0 truncate text-meta text-fg-secondary" title={username ?? undefined}>{username}</span>
        <Btn variant="ghost" size="sm" className="gap-1.5" onClick={onLogout}>
          <LogoutIcon className="h-4 w-4" />
          Logout
        </Btn>
      </div>
    </aside>
  );
}

function StatusBar({ title, connectionStatus, refreshing, activeCount, queueCount, username, onLogout }) {
  return (
    <header className="sticky top-0 z-30 flex h-12 shrink-0 items-center gap-3 border-b border-line bg-page px-3 sm:gap-4 sm:px-4 lg:px-6">
      <h1 className="min-w-0 flex-1 truncate text-title font-semibold text-fg">{title}</h1>
      {refreshing && (
        <span role="status" className="text-meta text-accent max-sm:sr-only">Syncing</span>
      )}
      <StatusDot status={connectionStatus} />
      <span aria-label={`Active jobs: ${activeCount}`} className="shrink-0 text-meta tabular-nums text-fg-muted">
        Active <span className="font-semibold text-fg">{activeCount}</span>
      </span>
      <span aria-label={`Queue items: ${queueCount}`} className="shrink-0 text-meta tabular-nums text-fg-muted">
        Queue <span className="font-semibold text-fg">{queueCount}</span>
      </span>
      {/* The sidebar carries these on large screens. */}
      <span className="max-w-32 truncate text-meta text-fg-secondary max-sm:hidden lg:hidden">{username}</span>
      <Btn variant="ghost" size="sm" className="-mr-2 px-2 lg:hidden" aria-label="Logout" title="Logout" onClick={onLogout}>
        <LogoutIcon className="h-5 w-5" />
      </Btn>
    </header>
  );
}

function BottomTabs({ activePage, onNavigate }) {
  return (
    <nav
      aria-label="Primary navigation"
      className="fixed inset-x-0 bottom-0 z-40 grid grid-cols-5 border-t border-line bg-panel pb-[env(safe-area-inset-bottom)] lg:hidden"
    >
      {Object.keys(PAGE_KEYS).map((page) => (
        <NavLink
          key={page}
          page={page}
          active={activePage === page}
          onNavigate={onNavigate}
          iconClassName="h-5 w-5"
          className={`flex h-14 min-w-0 flex-col items-center justify-center gap-0.5 text-label font-medium -outline-offset-2 ${
            activePage === page ? 'text-accent' : 'text-fg-muted hover:text-fg'
          }`}
        />
      ))}
    </nav>
  );
}

/**
 * The frame around every signed-in page: sidebar (large screens) or bottom tab
 * bar (small ones), a 3rem sticky status bar, and the page itself as children.
 * Anything a page makes sticky must clear the status bar: use `top-15`.
 */
export default function AppShell({
  activePage,
  onNavigate,
  title,
  username,
  onLogout,
  connectionStatus,
  refreshing = false,
  activeCount = 0,
  queueCount = 0,
  children,
}) {
  return (
    <div className="flex min-h-dvh">
      <Sidebar activePage={activePage} onNavigate={onNavigate} username={username} onLogout={onLogout} />
      <div className="flex min-w-0 flex-1 flex-col">
        <StatusBar
          title={title ?? PAGE_KEYS[activePage]}
          connectionStatus={connectionStatus}
          refreshing={refreshing}
          activeCount={activeCount}
          queueCount={queueCount}
          username={username}
          onLogout={onLogout}
        />
        <main className="min-w-0 flex-1 p-3 pb-20 sm:p-4 sm:pb-20 lg:p-6">{children}</main>
      </div>
      <BottomTabs activePage={activePage} onNavigate={onNavigate} />
    </div>
  );
}
