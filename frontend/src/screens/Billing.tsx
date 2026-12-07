
import { useCallback, useEffect, useRef, useState } from "react"
import { MoonStar } from "lucide-react"
import { Link, useNavigate } from "react-router-dom"
import { call, getCurrentProperty } from "../lib/api"
import { listResource, type Row } from "../lib/resource"
import { auditHistory, type RunRow } from "../lib/eod"
import { Badge } from "../components/ui/badge"
import { Button } from "../components/ui/button"
import { cur, fmtMoney, moneyLocale, fmtAmount } from "../lib/money"
import { DataTable } from "../components/ui/data-table"
import { useT, uiDateLocale } from "../lib/i18n"
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "../components/ui/card"

const inr = (n: unknown) =>
  fmtAmount(n ?? 0)

const fmtDate = (d: unknown) =>
  d
    ? new Date(String(d) + "T00:00:00").toLocaleDateString(uiDateLocale(moneyLocale()), {
        day: "2-digit",
        month: "short",
        year: "numeric",
      })
    : "-"
const fmtWhen = (d: unknown) =>
  d
    ? new Date(String(d).replace(" ", "T").slice(0, 19)).toLocaleString(
        uiDateLocale(moneyLocale()),
        { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" },
      )
    : ""

type GuestOwing = {
  folio: string; guest_name: string; balance: number; reservation: string
  status: string; check_in_date: string; check_out_date: string
}

/** Room number per reservation for the folios shown. A folio without a
 *  stay (walk-in restaurant, city ledger) simply has none. */
async function roomNumbers(folios: Row[]): Promise<Record<string, string>> {
  const stays = [...new Set(folios.map((f) => String(f.reservation ?? "")).filter(Boolean))]
  if (!stays.length) return {}
  const reservations = await listResource("Reservation", {
    fields: ["name", "room"],
    filters: [["name", "in", stays]],
    limit: stays.length,
  })
  const roomIds = [...new Set(reservations.map((r) => String(r.room ?? "")).filter(Boolean))]
  if (!roomIds.length) return {}
  const rooms = await listResource("Room", {
    fields: ["name", "room_number"],
    filters: [["name", "in", roomIds]],
    limit: roomIds.length,
  })
  const numberOf = new Map(rooms.map((r) => [r.name, String(r.room_number ?? "")]))
  const out: Record<string, string> = {}
  for (const r of reservations) {
    const n = numberOf.get(String(r.room ?? ""))
    if (n) out[r.name] = n
  }
  return out
}

export default function Billing() {
  const { t, tn } = useT()
  const [folios, setFolios] = useState<Row[]>([])
  // reservation -> room number: the desk finds a bill by room, not folio id
  // null while loading, so "-" only ever means "no room on this stay"
  const [roomOf, setRoomOf] = useState<Record<string, string> | null>(null)
  const loadSeq = useRef(0)
  const [auditRuns, setAuditRuns] = useState<RunRow[]>([])
  const [owing, setOwing] = useState<GuestOwing[]>([])
  const navigate = useNavigate()

  const load = useCallback(() => {
    const seq = ++loadSeq.current
    listResource("Folio", {
      fields: [
        "name", "guest_name", "reservation", "status", "invoice_number",
        "grand_total", "payments_total", "balance",
      ],
      filters: [["property", "=", getCurrentProperty()]],
      orderBy: "modified desc",
    }).then((rows) => {
      if (seq !== loadSeq.current) return // a newer load is on its way
      setFolios(rows)
      // the room column is a lookup aid: if it fails, the list still works
      // and the column shows "-"
      setRoomOf(null)
      roomNumbers(rows)
        .catch(() => ({}))
        .then((map) => { if (seq === loadSeq.current) setRoomOf(map) })
    })
    // departed guests who still owe: the desk chases these, not credit control
    call<GuestOwing[]>("kamra.receivables.guests_owing", { property: getCurrentProperty() })
      .then(setOwing).catch(() => setOwing([]))
    auditHistory(getCurrentProperty(), 8)
      .then(setAuditRuns)
      .catch(() => setAuditRuns([]))
  }, [])

  useEffect(load, [load])

  return (
    <div className="space-y-4">
      <Card data-tour="billing-audit">
        <CardHeader>
          <div>
            <CardTitle>{t("Night Audit")}</CardTitle>
            <p className="mt-0.5 text-xs text-zinc-400">
              {t("Clear what is open, post room and tax, roll the business date and print the audit pack. Runs automatically every night at the time set in Settings.")}
            </p>
          </div>
          <Button onClick={() => navigate(`/end-of-day/${encodeURIComponent(getCurrentProperty())}`)}>
            <MoonStar className="size-4" aria-hidden />
            {t("Open Night Audit")}
          </Button>
        </CardHeader>
        {auditRuns.length > 0 && (
          <CardContent className="pt-0">
            <div className="mb-1.5 flex items-center justify-between">
              <span className="text-xs font-medium uppercase tracking-wider text-zinc-400">
                {t("Recent runs")}
              </span>
              <button type="button" className="text-xs text-brand-700 hover:underline" onClick={() => navigate("/end-of-day")}>
                {t("All audits")}
              </button>
            </div>
            <ul className="divide-y divide-zinc-100 text-sm">
              {auditRuns.map((r) => (
                <li
                  key={r.name}
                  className="flex flex-wrap items-center justify-between gap-x-3 gap-y-0.5 py-1.5"
                >
                  <span className="w-28 font-medium">
                    {fmtDate(r.business_date)}
                  </span>
                  <span className="flex-1 text-zinc-500">
                    {tn(Number(r.room_charges_posted) || 0, "{n} night", "{n} nights")}
                    {` · ${cur()}${inr(r.amount_posted)} · `}
                    {tn(Number(r.folios_opened) || 0, "{n} folio", "{n} folios")}
                    {" · "}
                    {tn(Number(r.no_shows_flagged) || 0, "{n} no-show", "{n} no-shows")}
                    {Number(r.late_arrivals_held) > 0 &&
                      ` · ${t("{n} late arrival(s) held", { n: Number(r.late_arrivals_held) })}`}
                    {Number(r.exceptions) > 0 &&
                      ` · ${t("{n} exception(s)", { n: Number(r.exceptions) })}`}
                  </span>
                  <span className="text-xs text-zinc-400">
                    {t("ran {when}", { when: fmtWhen(r.creation) })}
                  </span>
                  {r.has_pack ? (
                    <button
                      type="button"
                      className="text-xs text-brand-700 hover:underline"
                      onClick={() => navigate(`/end-of-day/pack/${encodeURIComponent(r.name)}`)}
                    >
                      {t("View audit pack")}
                    </button>
                  ) : (
                    <span className="text-xs text-zinc-300">{t("No pack")}</span>
                  )}
                </li>
              ))}
            </ul>
          </CardContent>
        )}
      </Card>

      <Card data-tour="billing-pos">
        <CardHeader>
          <div>
            <CardTitle>{t("POS")}</CardTitle>
            <p className="mt-0.5 text-xs text-zinc-400">
              {t("Open the POS, reconcile cash and close the session under Finance → POS. Collections live there now.")}
            </p>
          </div>
          <Button variant="outline" onClick={() => navigate("/cashier")}>
            {t("Open POS")}
          </Button>
        </CardHeader>
      </Card>

      {owing.length ? (
        <Card>
          <CardHeader>
            <div>
              <CardTitle>{t("Guests left owing")}</CardTitle>
              <p className="mt-0.5 text-xs text-zinc-400">{t("Departed stays with a balance. Open the folio to take the payment or move it to a company.")}</p>
            </div>
          </CardHeader>
          <CardContent>
            <DataTable<GuestOwing>
              id="billing.guests_owing" exportName="guests-left-owing" rows={owing} rowKey={(g) => g.folio}
              onRowClick={(g) => navigate(`/billing/${encodeURIComponent(g.folio)}`)}
              columns={[
                { key: "guest_name", label: t("Guest"), render: (g) => <span className="font-medium">{g.guest_name}</span> },
                { key: "reservation", label: t("Booking"), render: (g) => <span className="font-mono text-xs">{g.reservation}</span> },
                { key: "check_in_date", label: t("Stay"), render: (g) => <span className="text-xs text-zinc-500">{g.check_in_date} → {g.check_out_date}</span> },
                { key: "status", label: t("Status"), render: (g) => <span className="text-xs">{t(g.status)}</span> },
                { key: "balance", label: t("Owed"), align: "right", render: (g) => <span className="font-medium">{fmtMoney(g.balance)}</span> },
              ]}
            />
          </CardContent>
        </Card>
      ) : null}

      <Card data-tour="billing-folios">
        <CardHeader>
          <CardTitle>{t("Folios")}</CardTitle>
          <span className="text-xs text-zinc-400">
            {t("Click a folio to post charges, settle and print the GST invoice")}
          </span>
        </CardHeader>
        <CardContent>
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-zinc-200 text-left text-xs font-medium uppercase tracking-wider text-zinc-500">
                  <th className="py-2 pr-4">{t("Room")}</th>
                  <th className="py-2 pr-4">{t("Guest")}</th>
                  <th className="py-2 pr-4">{t("Status")}</th>
                  <th className="py-2 pr-4">{t("Total {cur}", { cur: cur() })}</th>
                  <th className="py-2 pr-4">{t("Paid {cur}", { cur: cur() })}</th>
                  <th className="py-2 pr-4">{t("Balance {cur}", { cur: cur() })}</th>
                  <th className="py-2 pr-4">{t("Folio")}</th>
                  <th className="py-2 pr-4">{t("Invoice")}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-zinc-100">
                {folios.map((f) => (
                  <tr
                    key={f.name}
                    className="cursor-pointer hover:bg-zinc-50"
                    data-tour="billing-folio-row"
                    onClick={() => navigate(`/billing/${encodeURIComponent(f.name)}`)}
                  >
                    <td className="whitespace-nowrap py-2.5 pr-4 font-semibold">
                      {roomOf ? (roomOf[String(f.reservation ?? "")] ?? "-") : "…"}
                    </td>
                    <td className="whitespace-nowrap py-2.5 pr-4 font-medium">
                      {/* the guest name is the link: it reads well to a screen
                          reader and lets keyboard users open the folio */}
                      <Link
                        to={`/billing/${encodeURIComponent(f.name)}`}
                        onClick={(e) => e.stopPropagation()}
                        className="rounded hover:underline focus-visible:outline-2 focus-visible:outline-brand-600"
                      >
                        {String(f.guest_name || f.name)}
                      </Link>
                    </td>
                    <td className="whitespace-nowrap py-2.5 pr-4">
                      <Badge tone={f.status === "Open" ? "amber" : "green"}>
                        {t(String(f.status))}
                      </Badge>
                    </td>
                    <td className="whitespace-nowrap py-2.5 pr-4">{cur()}{inr(f.grand_total)}</td>
                    <td className="whitespace-nowrap py-2.5 pr-4">{cur()}{inr(f.payments_total)}</td>
                    <td className="whitespace-nowrap py-2.5 pr-4 font-medium">
                      {Number(f.balance) > 0 ? (
                        <span className="text-amber-600">{cur()}{inr(f.balance)}</span>
                      ) : (
                        <span className="text-emerald-600">{cur()}0</span>
                      )}
                    </td>
                    <td className="whitespace-nowrap py-2.5 pr-4 text-xs text-zinc-500">{f.name}</td>
                    <td className="whitespace-nowrap py-2.5 pr-4 text-zinc-500">
                      {String(f.invoice_number ?? "-")}
                    </td>
                  </tr>
                ))}
                {folios.length === 0 && (
                  <tr>
                    <td colSpan={8} className="py-6 text-center text-zinc-400">
                      {t("No folios yet - they open automatically at check-in.")}
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </CardContent>
      </Card>
    </div>
  )
}
