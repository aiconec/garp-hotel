import { lazy, Suspense, useEffect, useRef, useState, type RefObject } from "react"
import {
  ArrowUpRight,
  Check,
  ChevronDown,
  ChevronsUpDown,
  Globe,
  GraduationCap,
  KeyRound,
  LayoutGrid,
  LockKeyhole,
  LogOut,
  Menu,
  Moon,
  Plus,
  Scale,
  Search,
  Settings as SettingsIcon,
  Sun,
  UserRound,
  X,
} from "lucide-react"
import { NavLink, Outlet, useLocation, useNavigate } from "react-router-dom"
import UpdateNag from "./components/UpdateNag"
import ErrorBoundary from "./components/ErrorBoundary"
import SetupNag from "./components/SetupNag"
import { Avatar } from "./components/ui/avatar"
import { Button } from "./components/ui/button"
import {
  appForPath,
  appHome,
  useConnectedApps,
  itemVisible,
  visibleApps,
  type AppDef,
  type AppNavItem,
} from "./lib/apps"
import ConnectedAppIcon from "./components/ConnectedAppIcon"
import {
  call,
  enabledModules,
  getCurrentProperty,
  myProperties,
  setCurrentProperty,
  type PropertyRow,
} from "./lib/api"
import { asset } from "./lib/asset"
import { BRAND_NAME, LICENCES_URL } from "./lib/brand"
import { useAuth } from "./lib/auth"
import { subscribeRealtime } from "./lib/realtime"
import { getTheme, setTheme } from "./lib/theme"
import { setLang } from "./lib/dir"
import { useOfferedLanguages, useT } from "./lib/i18n"
import { loadLocale } from "./lib/money"
import { cn } from "./lib/utils"
import { useKiosk } from "./lib/kiosk"
import { getSiteInfo, versionLabel } from "./lib/siteInfo"
import AlertSettings from "./components/AlertSettings"
import NotificationHost from "./components/NotificationHost"
import NotificationBell from "./components/NotificationBell"
import CashierPinDialog from "./components/CashierPinDialog"
import { useCashierAuth } from "./lib/cashierAuth"
import GuidedTours from "./tours/GuidedTours"
import { openGuides } from "./tours/events"


// On-demand UI kept out of the entry chunk: the booking dialog opens on
// request; the palette and help panel load right after the shell paints.
const BookingDialog = lazy(() =>
  import("./components/BookingDialog").then((m) => ({ default: m.BookingDialog })),
)
const CommandPalette = lazy(() =>
  import("./components/CommandPalette").then((m) => ({ default: m.CommandPalette })),
)
const HelpPanel = lazy(() => import("./components/HelpPanel"))

export interface BookingInitial {
  room_type?: string
  /** a specific room (a vacant tape chart cell); used while room_type matches */
  room?: string
  room_number?: string
  date?: string
  guest?: string
  guest_name?: string
  phone?: string
  stays?: number
  adults?: number
  children?: number
  walkIn?: boolean
}

export interface ShellContext {
  refreshKey: number
  canBook: boolean
  openBooking: (initial: BookingInitial) => void
  /** The property's enabled_modules (empty = all; undefined while loading) -
   *  the same filter the sidebar and MCP apply. */
  modules?: string[]
}

// fallback for Reservation: Handle Stays (kamra.api.create_booking / walk_in)
const BOOKING_ROLES = [
  "Front Desk",
  "Hotel Agent",
  "Hotel Admin",
  "System Manager",
  "Administrator",
]

/** Close a popover on an outside click or Escape. */
function useDismiss(
  ref: RefObject<HTMLElement | null>,
  open: boolean,
  close: () => void,
) {
  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) close()
    }
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && close()
    window.addEventListener("mousedown", onDown)
    window.addEventListener("keydown", onKey)
    return () => {
      window.removeEventListener("mousedown", onDown)
      window.removeEventListener("keydown", onKey)
    }
  }, [ref, open, close])
}

/** An app opens on its first in-app route this user may see, and stays the
 *  current app there (state.app) even when another app lists the same page. */
function useOpenApp(after: () => void) {
  const navigate = useNavigate()
  const { roles, can } = useAuth()
  return (app: AppDef) => {
    after()
    const home = appHome(app, roles, can)
    if (home) navigate(home, { state: { app: app.id } })
  }
}

function SearchShortcut() {
  const { t } = useT()
  const isMac = /Mac|iP(hone|ad|od)/.test(navigator.platform)
  const combo = isMac ? "⌘K" : "Ctrl+K"
  return (
    <button
      onClick={() => window.dispatchEvent(new Event("kamra:open-palette"))}
      title={t("Search: find a guest or booking, or jump anywhere - press {combo}", { combo: isMac ? "⌘ Command" : "Ctrl" + " + K" })}
      aria-label={t("Open search")}
      className="flex w-full min-w-0 items-center gap-2 rounded-lg border border-zinc-200 bg-zinc-50/70 px-3 py-2 text-sm text-zinc-400 hover:bg-zinc-100 hover:text-zinc-600"
    >
      <Search className="size-4 shrink-0" aria-hidden />
      <span className="truncate whitespace-nowrap">{t("Search guests, bookings, screens, settings…")}</span>
      <kbd className="ml-auto hidden shrink-0 rounded border border-zinc-200 bg-white px-1.5 py-0.5 text-[10px] font-semibold text-zinc-500 xl:inline">
        {combo}
      </kbd>
    </button>
  )
}

/** Account menu: theme, profile, settings, licences, guided tours, sign out -
 *  keeps the top bar's room for the booking button at every width. */
function AccountMenu({
  user,
  onSignOut,
}: {
  user: string
  onSignOut: () => void
}) {
  const { t } = useT()
  const navigate = useNavigate()
  const [open, setOpen] = useState(false)
  const { status: pinStatus, refresh: refreshPinStatus } = useCashierAuth()
  const [settingPin, setSettingPin] = useState(false)
  const [dark, setDark] = useState(() =>
    document.documentElement.classList.contains("dark"),
  )
  const ref = useRef<HTMLDivElement>(null)
  useDismiss(ref, open, () => setOpen(false))

  const go = (to: string) => {
    setOpen(false)
    navigate(to)
  }

  const itemCls =
    "flex w-full items-center gap-2.5 rounded-md px-2.5 py-2 text-sm text-zinc-700 hover:bg-zinc-50"

  return (
    <div className="relative" ref={ref} data-tour="account">
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-label={t("Account menu")}
        aria-expanded={open}
        aria-haspopup="menu"
        title={user}
        className="inline-flex max-w-[11rem] items-center gap-1.5 rounded-lg px-1.5 py-1 text-zinc-600 hover:bg-zinc-100 hover:text-zinc-900"
      >
        <Avatar name={user} className="size-7 text-[10px]" />
        <span className="hidden min-w-0 truncate text-xs font-medium sm:inline">
          {user}
        </span>
        <ChevronDown className="hidden size-3.5 shrink-0 text-zinc-400 sm:block" aria-hidden />
      </button>
      {open && (
        <div
          role="menu"
          className="absolute end-0 top-10 z-50 w-56 rounded-lg border border-zinc-200 bg-white p-1.5 shadow-lg ring-1 ring-black/5"
        >
          <p className="truncate px-2.5 py-1.5 text-xs font-medium text-zinc-500">
            {user}
          </p>
          <div className="my-1 border-t border-zinc-100" />
          <button
            type="button"
            role="menuitem"
            className={itemCls}
            onClick={() => {
              setTheme(dark ? "light" : "dark")
              setDark(!dark)
            }}
          >
            {dark ? (
              <Sun className="size-4 shrink-0 text-zinc-500" aria-hidden />
            ) : (
              <Moon className="size-4 shrink-0 text-zinc-500" aria-hidden />
            )}
            <span className="min-w-0 flex-1 text-start">
              {dark ? t("Switch to light mode") : t("Switch to dark mode")}
            </span>
            {getTheme() === "system" ? (
              <span className="text-[10px] text-zinc-400">{t("System")}</span>
            ) : null}
          </button>
          <button
            type="button"
            role="menuitem"
            className={itemCls}
            onClick={() => go("/settings/appearance")}
          >
            <UserRound className="size-4 shrink-0 text-zinc-500" aria-hidden />
            {t("Profile")}
          </button>
          <button
            type="button"
            role="menuitem"
            className={itemCls}
            onClick={() => go("/settings/general")}
          >
            <SettingsIcon className="size-4 shrink-0 text-zinc-500" aria-hidden />
            {t("Settings")}
          </button>
          <button
            type="button"
            role="menuitem"
            className={itemCls}
            onClick={() => go("/update-password")}
          >
            <KeyRound className="size-4 shrink-0 text-zinc-500" aria-hidden />
            {t("Change password")}
          </button>
          {pinStatus?.approves && (
            <button
              type="button"
              role="menuitem"
              className={itemCls}
              onClick={() => {
                setOpen(false)
                setSettingPin(true)
              }}
            >
              <LockKeyhole className="size-4 shrink-0 text-zinc-500" aria-hidden />
              {t("Set my cashier PIN")}
            </button>
          )}
          <button
            type="button"
            role="menuitem"
            className={itemCls}
            onClick={() => {
              setOpen(false)
              openGuides()
            }}
          >
            <GraduationCap className="size-4 shrink-0 text-zinc-500" aria-hidden />
            {t("Guided tours")}
          </button>
          {/* AGPL-3.0 §5(d)/§13: the licences page carries the copyright, the
              no-warranty notice and the offer of this version's source. */}
          <a
            href={LICENCES_URL}
            target="_blank"
            rel="noreferrer"
            role="menuitem"
            className={itemCls}
            onClick={() => setOpen(false)}
          >
            <Scale className="size-4 shrink-0 text-zinc-500" aria-hidden />
            {t("Licences")}
          </a>
          <div className="my-1 border-t border-zinc-100" />
          <button
            type="button"
            role="menuitem"
            className={itemCls}
            onClick={() => {
              setOpen(false)
              onSignOut()
            }}
          >
            <LogOut className="size-4 shrink-0 text-zinc-500" aria-hidden />
            {t("Sign out")}
          </button>
        </div>
      )}
      {settingPin && (
        <CashierPinDialog onClose={() => setSettingPin(false)}
          onSaved={() => { setSettingPin(false); void refreshPinStatus() }} />
      )}
    </div>
  )
}

/** Language beside the account menu: switches every screen at once. */
function LanguageToggle() {
  const { t, lang } = useT()
  const langs = useOfferedLanguages()
  return (
    <label
      title={t("Language")}
      className="relative flex items-center gap-1 rounded-lg p-1.5 text-zinc-400 focus-within:ring-2 focus-within:ring-brand-600 hover:bg-zinc-100 hover:text-zinc-700"
    >
      <Globe className="size-4 shrink-0" aria-hidden />
      {/* phones: only the globe shows; the (invisible) select still covers
          it, so tapping it opens the language list. Keeps the top bar to
          one row at 320px (WCAG 1.4.10 Reflow). */}
      <select
        aria-label={t("Language")}
        value={lang}
        onChange={(e) => setLang(e.target.value)}
        className="max-w-[6rem] cursor-pointer bg-transparent text-xs outline-none max-sm:absolute max-sm:inset-0 max-sm:max-w-none max-sm:opacity-0"
      >
        {langs.map((l) => (
          <option key={l.code} value={l.code}>
            {l.nativeLabel}
          </option>
        ))}
      </select>
    </label>
  )
}

/** App switcher in the top bar: quiet grid, one accent for the current app.
 *  Shown only while the sidebar is a drawer; beside the rail, the rail's
 *  header does the same job. */
function AppSwitcher({
  apps,
  current,
  className,
}: {
  apps: AppDef[]
  current: AppDef
  className?: string
}) {
  const { t } = useT()
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLDivElement>(null)
  const connected = useConnectedApps()
  useDismiss(ref, open, () => setOpen(false))
  const go = useOpenApp(() => setOpen(false))

  return (
    <div className={cn("relative", className)} ref={ref} data-tour="app-switcher">
      <button
        onClick={() => setOpen((o) => !o)}
        aria-label={t("Switch app")}
        title={t("Switch app")}
        className="flex size-8 items-center justify-center rounded-md text-zinc-500 hover:bg-zinc-100 hover:text-zinc-800"
      >
        <LayoutGrid className="size-4" strokeWidth={1.75} aria-hidden />
      </button>
      {open && (
        <div className="absolute left-0 top-10 z-50 w-64 rounded-lg border border-zinc-200 bg-white p-1.5 shadow-lg ring-1 ring-black/5">
          <div className="grid grid-cols-3 gap-0.5">
            {apps.map((app) => {
              const active = app.id === current.id
              return (
                <button
                  key={app.id}
                  onClick={() => go(app)}
                  className={cn(
                    "flex flex-col items-center gap-1.5 rounded-md px-1.5 py-2.5 text-center transition-colors",
                    active ? "bg-zinc-100" : "hover:bg-zinc-50",
                  )}
                >
                  <span
                    className={cn(
                      "flex size-9 items-center justify-center rounded-md border",
                      active
                        ? "border-brand-200 bg-brand-50 text-brand-700"
                        : "border-zinc-200 bg-white text-zinc-600",
                    )}
                  >
                    <app.icon className="size-4" strokeWidth={1.75} aria-hidden />
                  </span>
                  <span
                    className={cn(
                      "text-[11px] font-medium leading-tight",
                      active ? "text-zinc-900" : "text-zinc-600",
                    )}
                  >
                    {t(app.name)}
                  </span>
                </button>
              )
            })}
          </div>
          {connected.length > 0 && (
            <div className="mt-1 grid grid-cols-3 gap-0.5 border-t border-zinc-100 pt-1">
              {connected.map((app) => (
                <a
                  key={app.app_id}
                  href={app.url}
                  target="_blank"
                  rel="noreferrer"
                  onClick={() => setOpen(false)}
                  className="flex flex-col items-center gap-1.5 rounded-md px-1.5 py-2.5 text-center transition-colors hover:bg-zinc-50"
                >
                  <span className="flex size-9 items-center justify-center rounded-md border border-zinc-200 bg-white text-zinc-600">
                    <ConnectedAppIcon src={app.icon} />
                  </span>
                  <span className="text-[11px] font-medium leading-tight text-zinc-600">
                    {app.name}
                  </span>
                </a>
              ))}
            </div>
          )}
          <NavLink
            to="/apps"
            onClick={() => setOpen(false)}
            className="mt-1 block rounded-md px-3 py-2 text-center text-xs font-medium text-zinc-500 hover:bg-zinc-50 hover:text-zinc-800"
          >
            {t("View all apps")}
          </NavLink>
        </div>
      )}
    </div>
  )
}

/** The rail's header: which app you are in, and the way to the others. It
 *  used to be a static label styled like a nav item, so it invited a click
 *  that did nothing. */
function SidebarAppMenu({ apps, current }: { apps: AppDef[]; current: AppDef }) {
  const { t } = useT()
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLDivElement>(null)
  const connected = useConnectedApps()
  useDismiss(ref, open, () => setOpen(false))
  const go = useOpenApp(() => setOpen(false))
  const canSwitch = apps.length > 1 || connected.length > 0

  const face = (
    <>
      <span className="flex size-7 shrink-0 items-center justify-center rounded-md bg-brand-50 text-brand-700">
        <current.icon className="size-4" strokeWidth={1.75} aria-hidden />
      </span>
      <span className="min-w-0 flex-1 truncate text-sm font-semibold text-zinc-900">
        {t(current.name)}
      </span>
    </>
  )

  if (!canSwitch)
    return (
      <div className="mb-4 flex items-center gap-2.5 px-1.5 py-1.5" data-tour="app-menu">
        {face}
      </div>
    )

  return (
    <div className="relative mb-4" ref={ref} data-tour="app-menu">
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-haspopup="menu"
        aria-expanded={open}
        title={t("Switch app")}
        className="flex w-full items-center gap-2.5 rounded-lg border border-zinc-200 bg-white px-1.5 py-1.5 text-start shadow-xs hover:bg-zinc-50"
      >
        {face}
        <ChevronsUpDown className="me-0.5 size-4 shrink-0 text-zinc-400" aria-hidden />
      </button>
      {open && (
        <div
          role="menu"
          aria-label={t("Switch app")}
          className="absolute inset-x-0 top-full z-50 mt-1 max-h-[70vh] overflow-y-auto rounded-lg border border-zinc-200 bg-white p-1 shadow-lg ring-1 ring-black/5"
        >
          {apps.map((app) => {
            const active = app.id === current.id
            return (
              <button
                key={app.id}
                type="button"
                role="menuitem"
                onClick={() => go(app)}
                className={cn(
                  "flex w-full items-center gap-2.5 rounded-md px-2 py-1.5 text-start text-sm",
                  active
                    ? "bg-zinc-100 font-semibold text-zinc-900"
                    : "font-medium text-zinc-600 hover:bg-zinc-50 hover:text-zinc-900",
                )}
              >
                <app.icon
                  className={cn("size-4 shrink-0", active ? "text-brand-600" : "text-zinc-400")}
                  strokeWidth={1.75}
                  aria-hidden
                />
                <span className="min-w-0 flex-1 truncate">{t(app.name)}</span>
                {active && <Check className="size-4 shrink-0 text-brand-600" aria-hidden />}
              </button>
            )
          })}
          {connected.length > 0 && (
            <div className="mt-1 border-t border-zinc-200 pt-1">
              {connected.map((app) => (
                <a
                  key={app.app_id}
                  href={app.url}
                  target="_blank"
                  rel="noreferrer"
                  role="menuitem"
                  title={t("Opens in a new tab")}
                  onClick={() => setOpen(false)}
                  className="flex w-full items-center gap-2.5 rounded-md px-2 py-1.5 text-sm font-medium text-zinc-600 hover:bg-zinc-50 hover:text-zinc-900"
                >
                  <span className="flex size-5 shrink-0 items-center justify-center text-zinc-400">
                    <ConnectedAppIcon src={app.icon} />
                  </span>
                  <span className="min-w-0 flex-1 truncate">{app.name}</span>
                  <ArrowUpRight className="size-3.5 shrink-0 text-zinc-300" aria-hidden />
                </a>
              ))}
            </div>
          )}
          <div className="my-1 border-t border-zinc-200" />
          <NavLink
            to="/apps"
            role="menuitem"
            onClick={() => setOpen(false)}
            className="flex items-center gap-2.5 rounded-md px-2 py-1.5 text-sm font-medium text-zinc-500 hover:bg-zinc-50 hover:text-zinc-900"
          >
            <LayoutGrid className="size-4 shrink-0 text-zinc-400" strokeWidth={1.75} aria-hidden />
            {t("View all apps")}
          </NavLink>
        </div>
      )}
    </div>
  )
}

export default function AppShell() {
  const { user, roles, can, allowed, signOut } = useAuth()
  const { t } = useT()
  const location = useLocation()
  const navigate = useNavigate()
  const [booking, setBooking] = useState<BookingInitial | null>(null)
  const [refreshKey, setRefreshKey] = useState(0)
  const [properties, setProperties] = useState<PropertyRow[]>([])
  const [property, setProperty] = useState(getCurrentProperty())
  const [demoMode, setDemoMode] = useState(false)
  const [build, setBuild] = useState<string | null>(null)
  // co-branding: the hotel's name and logo on top, BizConnect.id Hotel kept beneath
  const [brand, setBrand] = useState<{ name: string | null; logo: string | null }>({ name: null, logo: null })
  // below lg (xl on the floor pages) the sidebar is a drawer behind the menu button
  const [navOpen, setNavOpen] = useState(false)

  useEffect(() => {
    getSiteInfo().then((info) => {
      setBuild(versionLabel(info))
      setBrand({ name: info.brand_name ?? null, logo: info.brand_logo ?? null })
      document.title = info.brand_name ? `${info.brand_name} · ${BRAND_NAME}` : BRAND_NAME
    })
  }, [])

  // Drawer: close when the route changes (tap a nav link).
  useEffect(() => {
    setNavOpen(false)
  }, [location.pathname])

  useEffect(() => {
    if (!navOpen) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setNavOpen(false)
    }
    document.addEventListener("keydown", onKey)
    document.body.style.overflow = "hidden"
    return () => {
      document.removeEventListener("keydown", onKey)
      document.body.style.overflow = ""
    }
  }, [navOpen])

  useEffect(() => {
    myProperties().then((props) => {
      setProperties(props)
      if (props.length === 0) {
        // Fresh install / Frappe Cloud: force setup wizard, not empty Desk.
        if (
          location.pathname !== "/setup" &&
          !location.pathname.startsWith("/setup/")
        ) {
          navigate("/setup", { replace: true })
        }
        return
      }
      if (!props.some((p) => p.name === getCurrentProperty())) {
        setCurrentProperty(props[0].name)
        setProperty(props[0].name)
      }
    })
    call<{ demo_mode: boolean }>("kamra.public_api.site_info")
      .then((info) => setDemoMode(info.demo_mode))
      .catch(() => setDemoMode(false))
  }, [location.pathname, navigate])

  useEffect(() => subscribeRealtime(() => setRefreshKey((k) => k + 1)), [])

  // currency symbol + number locale follow the property's country pack.
  // Staff only: a unit owner's pages carry their own currency.
  const seesLocale = allowed("Property", "view_locale")
  useEffect(() => {
    if (!seesLocale) return
    loadLocale().then(() => setRefreshKey((k) => k + 1))
  }, [property, seesLocale])

  function switchProperty(name: string) {
    setCurrentProperty(name)
    setProperty(name)
  }
  // a screen can switch the property too (the owner view on a phone)
  useEffect(() => {
    const on = (e: Event) => setProperty((e as CustomEvent<string>).detail)
    window.addEventListener("kamra:property", on)
    return () => window.removeEventListener("kamra:property", on)
  }, [])

  // which parts of the product this property runs - undefined until it
  // answers, so nothing flashes in and then disappears
  const [modules, setModules] = useState<string[] | undefined>(undefined)
  // a unit owner has no module list; their one app is always shown
  const seesModules = allowed("Property", "view_modules")
  useEffect(() => {
    if (!seesModules) return
    const load = () =>
      enabledModules()
        .then(setModules)
        .catch(() => setModules(undefined))
    load()
    // Settings → Modules switches one on or off without a reload
    window.addEventListener("kamra:modules-changed", load)
    return () => window.removeEventListener("kamra:modules-changed", load)
  }, [property, seesModules])

  // the in-app assistant runs only where BizConnect.id switched it on for the site
  const [aiAllowed, setAiAllowed] = useState(false)
  useEffect(() => {
    call<{ allowed?: boolean }>("kamra.assistant.assistant_status", { property: getCurrentProperty() })
      .then((s) => setAiAllowed(s.allowed !== false))
      .catch(() => setAiAllowed(false))
  }, [property])

  const apps = visibleApps(roles, modules, can)
  // the app the desk was last in, kept across reloads of a shared page
  const lastApp = useRef<string | undefined>(
    (() => {
      try {
        return sessionStorage.getItem("kamra:app") ?? undefined
      } catch {
        return undefined
      }
    })(),
  )
  // the switcher / launcher / palette name the app they open (state.app)
  const routeApp = appForPath(
    location.pathname, apps,
    (location.state as { app?: string } | null)?.app ?? lastApp.current,
  )
  const currentApp = apps.some((a) => a.id === routeApp.id) ? routeApp : apps[0]
  useEffect(() => {
    if (!currentApp) return
    lastApp.current = currentApp.id
    try {
      sessionStorage.setItem("kamra:app", currentApp.id)
    } catch {
      /* private window: the app still follows the page */
    }
  }, [currentApp])
  const floor = location.pathname === "/pos" || location.pathname === "/kitchen"
  // The till and the kitchen pass need the full width on a 1024px tablet, so
  // their sidebar stays in the drawer until xl.
  const rail = floor
    ? { show: "xl:sticky xl:top-0 xl:flex xl:h-screen xl:overflow-y-auto xl:overscroll-contain", hide: "xl:hidden" }
    : { show: "lg:sticky lg:top-0 lg:flex lg:h-screen lg:overflow-y-auto lg:overscroll-contain", hide: "lg:hidden" }
  const { on: kiosk } = useKiosk()
  const canBook = allowed("Reservation", "handle_stays", BOOKING_ROLES)

  const items = (currentApp?.items ?? []).filter(
    (item) => itemVisible(item, roles, can) && (aiAllowed || item.to !== "/assistant"),
  )

  // Muted icons, dark labels: the eye reads the words, the icon marks the row.
  const itemCls =
    "group flex min-w-0 items-center gap-2.5 rounded-lg px-2.5 py-2 text-sm font-medium"

  const renderItem = (item: AppNavItem) =>
    item.href ? (
      <a
        key={item.href}
        href={item.href}
        target="_blank"
        rel="noreferrer"
        title={t("Opens in a new tab")}
        className={cn(itemCls, "text-zinc-600 hover:bg-zinc-100 hover:text-zinc-900")}
      >
        <item.icon
          className="size-4 shrink-0 text-zinc-400 group-hover:text-zinc-600"
          strokeWidth={1.75}
          aria-hidden
        />
        <span className="truncate">{t(item.label)}</span>
        <ArrowUpRight
          className="ms-auto size-3.5 shrink-0 text-zinc-300 group-hover:text-zinc-500"
          aria-hidden
        />
      </a>
    ) : item.featured ? (
      <NavLink
        key={item.to}
        to={item.to!}
        className={({ isActive }) =>
          cn(
            "my-1 flex items-center gap-2.5 rounded-lg border px-2 py-1.5 text-sm font-semibold transition-colors",
            isActive
              ? "border-brand-700 bg-brand-600 text-white shadow-sm"
              : "border-brand-100 bg-gradient-to-r from-brand-50 to-white text-brand-800 hover:border-brand-200 hover:from-brand-100",
          )
        }
      >
        {({ isActive }) => (
          <>
            <span className={cn(
              "flex size-6 shrink-0 items-center justify-center rounded-md",
              isActive ? "bg-white/20 text-white" : "bg-brand-600 text-white",
            )}>
              <item.icon className="size-3.5" aria-hidden />
            </span>
            <span className="truncate" title={t(item.label)}>{t(item.label)}</span>
            <span className={cn(
              "ml-auto rounded-full px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide",
              isActive ? "bg-white/20 text-white" : "bg-brand-100 text-brand-700",
            )}>{t("AI")}</span>
          </>
        )}
      </NavLink>
    ) : (
      <NavLink
        key={item.to}
        to={item.to!}
        end={item.to === "/"}
        className={({ isActive }) =>
          cn(
            itemCls,
            isActive
              ? "bg-brand-50 text-brand-700"
              : "text-zinc-600 hover:bg-zinc-100 hover:text-zinc-900",
          )
        }
      >
        {({ isActive }) => (
          <>
            <item.icon
              className={cn(
                "size-4 shrink-0",
                isActive ? "text-brand-600" : "text-zinc-400 group-hover:text-zinc-600",
              )}
              strokeWidth={1.75}
              aria-hidden
            />
            <span className="truncate" title={t(item.label)}>{t(item.label)}</span>
          </>
        )}
      </NavLink>
    )

  // consecutive items that share a `group` form one labelled section
  const sections: { label?: string; items: AppNavItem[] }[] = []
  for (const item of items) {
    const last = sections[sections.length - 1]
    if (last && last.label === item.group) last.items.push(item)
    else sections.push({ label: item.group, items: [item] })
  }

  // The hotel's own name and logo on top when it has set them (co-branding);
  // otherwise the stacked BizConnect.id HOTEL wordmark, which fits the rail.
  const navBrand = (
    <NavLink
      to="/"
      end
      aria-label={t("Home")}
      className="flex min-w-0 items-center gap-2.5 rounded-lg px-1.5 outline-none focus-visible:ring-2 focus-visible:ring-brand-600"
    >
      <img src={brand.logo || asset("kamra-mark.svg")} alt="" className="size-7 shrink-0 object-contain" aria-hidden />
      {brand.name ? (
        <span className="min-w-0 leading-tight">
          <span className="block truncate text-sm font-semibold text-zinc-900">{brand.name}</span>
          <span className="block truncate text-[10px] font-semibold tracking-[0.2em] text-brand-600">
            {BRAND_NAME.toUpperCase()}
          </span>
        </span>
      ) : (
        <span className="flex flex-col leading-none text-zinc-900">
          <span className="text-base font-semibold tracking-tight">
            BizConnect<span className="text-brand-600">.id</span>
          </span>
          <span className="mt-1 text-[10px] font-semibold tracking-[0.2em] text-brand-600">
            HOTEL
          </span>
        </span>
      )}
    </NavLink>
  )

  const sidebar = (
    <div className="flex min-h-full flex-col">
      <div className="mb-5 me-8 lg:me-0">{navBrand}</div>

      {currentApp && <SidebarAppMenu apps={apps} current={currentApp} />}

      <nav aria-label={currentApp ? t(currentApp.name) : undefined} data-tour="nav">
        {sections.map((sec, i) => (
          <div key={sec.label ?? `top-${i}`} className={i > 0 ? "mt-5" : undefined}>
            {sec.label && (
              <div className="mb-1 px-2.5 text-[11px] font-semibold uppercase tracking-[0.08em] text-zinc-400">
                {t(sec.label)}
              </div>
            )}
            <div className="space-y-0.5">{sec.items.map(renderItem)}</div>
          </div>
        ))}
      </nav>

      <div className="mt-auto space-y-1 pt-6">
        <AlertSettings />
        <button
          type="button"
          data-tour="guides"
          onClick={() => {
            setNavOpen(false)
            openGuides()
          }}
          className={cn(itemCls, "w-full text-zinc-600 hover:bg-zinc-100 hover:text-zinc-900")}
        >
          <GraduationCap
            className="size-4 shrink-0 text-zinc-400 group-hover:text-zinc-600"
            strokeWidth={1.75}
            aria-hidden
          />
          <span className="truncate">{t("Guides")}</span>
        </button>
      </div>
      {build ? (
        <p
          className="px-2.5 pt-2 text-[11px] text-zinc-400"
          title={t("The Kamra version this site is running")}
        >
          {BRAND_NAME} v{build}
        </p>
      ) : null}
    </div>
  )

  return (
    // Floor pages (POS / Kitchen) get a bounded frame at lg+ so only pane
    // content scrolls; everything else keeps normal page flow.
    <div className={cn("flex min-h-screen flex-col", floor && "lg:h-screen")}>
      <NotificationHost />
      {demoMode && !kiosk && (
        <div className="bg-amber-500 px-4 py-1.5 text-center text-xs font-medium text-amber-950">
          {t("Shared playground, not your hotel. Data is wiped every night.")}
        </div>
      )}
      {!kiosk && !demoMode && <UpdateNag />}
      {!kiosk && !demoMode && properties.some((p) => p.name === property) && <SetupNag />}
      <div className="flex min-h-0 flex-1">
      {!kiosk && (
      <aside className={cn("hidden w-60 shrink-0 flex-col border-e border-zinc-200 bg-white px-3 py-5", rail.show)}>
        {sidebar}
      </aside>
      )}

      {/* Below the rail's breakpoint: the same menu, in a drawer. */}
      {!kiosk && navOpen && (
        <div className={cn("fixed inset-0 z-50", rail.hide)} role="dialog" aria-modal="true" aria-label={t("Menu")}>
          <div
            className="absolute inset-0 bg-black/40 animate-fade-in"
            onClick={() => setNavOpen(false)}
            aria-hidden
          />
          <aside className="absolute inset-y-0 start-0 flex w-64 max-w-[85vw] flex-col overflow-y-auto border-e border-zinc-200 bg-white px-3 py-5 shadow-2xl animate-fade-in">
            <button
              type="button"
              onClick={() => setNavOpen(false)}
              aria-label={t("Close menu")}
              className="absolute end-2 top-4 grid size-9 place-items-center rounded-lg text-zinc-400 hover:bg-zinc-100 hover:text-zinc-700"
            >
              <X className="size-5" aria-hidden />
            </button>
            {sidebar}
          </aside>
        </div>
      )}

      <div className="flex min-w-0 flex-1 flex-col">
        {!kiosk && (
        <header className="sticky top-0 z-40 flex min-w-0 items-center gap-1 border-b border-zinc-200 bg-white/90 px-3 py-2.5 backdrop-blur sm:gap-2 sm:px-4">
          <button
            type="button"
            className={cn("grid size-8 shrink-0 place-items-center rounded-md text-zinc-500 hover:bg-zinc-100 hover:text-zinc-800", rail.hide)}
            data-tour="menu-button"
            aria-label={t("Open menu")}
            title={t("Open menu")}
            aria-expanded={navOpen}
            onClick={() => setNavOpen(true)}
          >
            <Menu className="size-5" strokeWidth={1.75} aria-hidden />
          </button>
          <AppSwitcher apps={apps} current={currentApp ?? apps[0]} className={rail.hide} />
          {properties.length > 1 ? (
            <select
              className="min-w-[4.5rem] max-w-[40vw] grow-[3] truncate rounded-lg border border-zinc-200 bg-white px-2.5 py-1.5 text-sm font-medium focus:outline-2 focus:outline-brand-600 sm:max-w-[15rem] sm:flex-none xl:max-w-[18rem]"
              value={property}
              onChange={(e) => switchProperty(e.target.value)}
              data-tour="property"
              aria-label={t("Property")}
              title={properties.find((p) => p.name === property)?.property_name}
            >
              {properties.map((p) => (
                <option key={p.name} value={p.name}>
                  {p.property_name}
                  {p.city ? ` · ${p.city}` : ""}
                </option>
              ))}
            </select>
          ) : (
            <span className="min-w-0 truncate text-sm font-medium text-zinc-600">
              {properties[0]?.property_name ?? ""}
            </span>
          )}
          <div className="flex min-w-0 flex-1 justify-center px-1 lg:px-2">
            <div className="hidden w-full max-w-md lg:block" data-tour="search">
              <SearchShortcut />
            </div>
            <button
              type="button"
              onClick={() => window.dispatchEvent(new Event("kamra:open-palette"))}
              data-tour="search"
              aria-label={t("Open search")}
              title={t("Open search")}
              className="ms-auto grid size-9 place-items-center rounded-lg text-zinc-500 hover:bg-zinc-100 lg:hidden"
            >
              <Search className="size-4" aria-hidden />
            </button>
          </div>
          <div className="flex shrink-0 items-center gap-0.5 sm:gap-3">
            <NotificationBell property={property} />
            <LanguageToggle />
            {user ? <AccountMenu user={user} onSignOut={signOut} /> : null}
            {canBook && (
              <Button
                onClick={() => setBooking({})}
                data-tour="new-booking"
                aria-label={t("New booking")}
                title={t("New booking")}
                className="max-sm:px-2"
              >
                <Plus className="size-4" aria-hidden />
                <span className="hidden sm:inline">{t("New booking")}</span>
              </Button>
            )}
          </div>
        </header>
        )}

        <main
          key={property}
          className={
            floor
              ? cn(
                  "max-w-none",
                  kiosk
                    ? "h-[100dvh] overflow-hidden p-0"
                    : "min-h-[calc(100dvh-3.5rem)] overflow-auto p-3 lg:min-h-0 lg:flex-1 lg:overflow-hidden",
                )
              : "w-full min-w-0 max-w-none px-3 py-5 sm:px-4 sm:py-6 lg:px-6"
          }
        >
          <ErrorBoundary>
          <Outlet
            context={
              {
                refreshKey,
                canBook,
                modules,
                openBooking: (initial) => {
                  if (canBook) setBooking(initial)
                },
              } satisfies ShellContext
            }
          />
          </ErrorBoundary>
        </main>
      </div>

      {/* Never float over the till / kitchen pass in focus mode. */}
      {!kiosk && (
        <Suspense fallback={null}>
          <HelpPanel />
          <CommandPalette />
        </Suspense>
      )}

      {user && (
        <GuidedTours
          user={user}
          roles={roles}
          can={can}
          modules={modules}
          canBook={canBook}
          multiProperty={properties.length > 1}
          kiosk={kiosk}
          railFrom={floor ? "xl" : "lg"}
        />
      )}

      {booking && canBook && (
        <Suspense fallback={null}>
          <BookingDialog
            initial={booking}
            onClose={() => setBooking(null)}
            onBooked={() => setRefreshKey((k) => k + 1)}
          />
        </Suspense>
      )}

    </div>
    </div>
  )
}
