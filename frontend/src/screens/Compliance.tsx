import { useCallback, useEffect, useState } from "react"
import { Download, ShieldCheck } from "lucide-react"

import { call, getCurrentProperty } from "../lib/api"
import { useAuth } from "../lib/auth"
import { serverError } from "../lib/resource"
import { useLocale, fmtMoney } from "../lib/money"
import { useT } from "../lib/i18n"
import { Button } from "../components/ui/button"
import { Card, CardContent, CardHeader } from "../components/ui/card"

type Row = Record<string, string | number | boolean>
type Col = { header: string; key: string; money?: boolean }

/** Columns in the order the APOA form asks for them. */
const APOA_COLS: Col[] = [
  { header: "Full name", key: "full_name" },
  { header: "Gender", key: "gender" },
  { header: "Date of birth", key: "date_of_birth" },
  { header: "Nationality", key: "nationality" },
  { header: "Document", key: "id_type" },
  { header: "Document number", key: "id_number" },
  { header: "Room", key: "room" },
  { header: "Arrival", key: "arrival" },
  { header: "Departure", key: "departure" },
  { header: "Report by", key: "report_due" },
  { header: "Missing", key: "missing" },
]

const PB1_COLS: Col[] = [
  { header: "Date", key: "date" },
  { header: "Room revenue", key: "room_revenue", money: true },
  { header: "F&B revenue", key: "fnb_revenue", money: true },
  { header: "Other revenue", key: "other_revenue", money: true },
  { header: "Total revenue", key: "total_revenue", money: true },
  { header: "Taxable", key: "taxable", money: true },
  { header: "PB1", key: "pb1", money: true },
]

/** CSV cell: quoted when needed, and a leading = + - @ neutralised so a
 *  guest-typed value can't run as a spreadsheet formula (OWASP CSV
 *  injection). Numbers are written plain. */
function cell(v: unknown): string {
  if (typeof v === "number") return String(v)
  let s = String(v ?? "")
  if (/^[=+\-@\t\r]/.test(s)) s = "'" + s
  return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
}

function downloadCsv(name: string, cols: Col[], rows: Row[], t: (s: string) => string) {
  const csv = [
    cols.map((c) => cell(t(c.header))).join(","),
    ...rows.map((r) => cols.map((c) => cell(r[c.key])).join(",")),
  ].join("\n")
  const blob = new Blob(["﻿" + csv], { type: "text/csv;charset=utf-8" })
  const a = document.createElement("a")
  a.href = URL.createObjectURL(blob)
  a.download = name
  a.click()
  URL.revokeObjectURL(a.href)
}

const isoDay = (d: Date) => d.toISOString().slice(0, 10)

// Who the server lets read each register: kamra.api.foreign_guest_register
// and kamra.api.tax_return. A card is shown only to them.
const APOA_ROLES = ["Front Desk", "Finance", "Hotel Admin", "System Manager", "Administrator"]
const PB1_ROLES = ["Finance", "Hotel Admin", "System Manager", "Administrator"]

function useRegister(method: string, property: string, from: string, to: string, on: boolean) {
  const [rows, setRows] = useState<Row[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const load = useCallback(() => {
    if (!on) return
    setError(null)
    call<Row[]>(method, { property, from_date: from, to_date: to })
      .then(setRows)
      .catch((e) => {
        setRows(null)
        setError(serverError(e))
      })
  }, [method, property, from, to, on])
  useEffect(load, [load])
  return { rows, error }
}

function DateRange(props: {
  from: string
  to: string
  setFrom: (v: string) => void
  setTo: (v: string) => void
}) {
  const { t } = useT()
  return (
    <div className="flex flex-wrap items-end gap-3 text-sm">
      <label className="flex flex-col gap-1">
        <span className="text-zinc-600">{t("From")}</span>
        <input type="date" className="rounded-md border border-zinc-300 px-2 py-1"
               value={props.from} onChange={(e) => props.setFrom(e.target.value)} />
      </label>
      <label className="flex flex-col gap-1">
        <span className="text-zinc-600">{t("To")}</span>
        <input type="date" className="rounded-md border border-zinc-300 px-2 py-1"
               value={props.to} onChange={(e) => props.setTo(e.target.value)} />
      </label>
    </div>
  )
}

function Table({ cols, rows, highlight }: {
  cols: Col[]
  rows: Row[]
  highlight?: (r: Row) => boolean
}) {
  const { t } = useT()
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-left text-sm">
        <thead className="border-b border-zinc-200 text-zinc-500">
          <tr>
            {cols.map((c) => (
              <th key={c.key} scope="col"
                  className={"px-2 py-2 font-medium " + (c.money ? "text-right" : "")}>
                {t(c.header)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i} className={"border-b border-zinc-100 " +
                                   (highlight?.(r) ? "bg-amber-50" : "")}>
              {cols.map((c) => (
                <td key={c.key}
                    className={"whitespace-nowrap px-2 py-1.5 " + (c.money ? "text-right tabular-nums" : "")}>
                  {c.money ? fmtMoney(r[c.key]) : String(r[c.key] ?? "")}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function ApoaCard({ property }: { property: string }) {
  const { t } = useT()
  const today = isoDay(new Date())
  const [from, setFrom] = useState(isoDay(new Date(Date.now() - 864e5)))
  const [to, setTo] = useState(today)
  const { rows, error } = useRegister("kamra.api.foreign_guest_register", property, from, to, true)
  const incomplete = (rows ?? []).filter((r) => r.missing).length
  const overdue = (rows ?? []).filter((r) => r.overdue).length
  return (
    <Card>
      <CardHeader>
        <h2 className="font-semibold">{t("Foreign guests (APOA)")}</h2>
        <p className="text-sm text-zinc-500">
          {t("Report every foreign guest to Imigrasi through APOA within 24 hours of arrival.")}
        </p>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="flex flex-wrap items-end justify-between gap-3">
          <DateRange from={from} to={to} setFrom={setFrom} setTo={setTo} />
          <Button disabled={!rows?.length}
                  onClick={() => rows && downloadCsv(`apoa-${from}-to-${to}.csv`, APOA_COLS, rows, t)}>
            <Download className="size-4" aria-hidden /> {t("Download CSV")}
          </Button>
        </div>
        {error && <p role="alert" className="text-sm text-red-600">{error}</p>}
        {rows && rows.length === 0 && (
          <p className="text-sm text-zinc-500">{t("No foreign guests checked in over these dates.")}</p>
        )}
        {rows && rows.length > 0 && (
          <>
            {(incomplete > 0 || overdue > 0) && (
              <p role="status" className="text-sm text-amber-700">
                {incomplete > 0 && t("{n} guest(s) missing details for APOA.", { n: incomplete })}{" "}
                {overdue > 0 && t("{n} past the 24-hour deadline.", { n: overdue })}
              </p>
            )}
            <Table cols={APOA_COLS} rows={rows} highlight={(r) => Boolean(r.missing)} />
          </>
        )}
      </CardContent>
    </Card>
  )
}

function Pb1Card({ property }: { property: string }) {
  const { t } = useT()
  const now = new Date()
  const [from, setFrom] = useState(isoDay(new Date(now.getFullYear(), now.getMonth() - 1, 1, 12)))
  const [to, setTo] = useState(isoDay(new Date(now.getFullYear(), now.getMonth(), 0, 12)))
  const { rows, error } = useRegister("kamra.api.tax_return", property, from, to, true)
  const total = (k: string) => (rows ?? []).reduce((s, r) => s + Number(r[k] || 0), 0)
  return (
    <Card>
      <CardHeader>
        <h2 className="font-semibold">{t("PB1 recap (SPTPD)")}</h2>
        <p className="text-sm text-zinc-500">
          {t("Daily revenue and PB1 from posted bills: the worksheet for your monthly Bapenda return.")}
        </p>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="flex flex-wrap items-end justify-between gap-3">
          <DateRange from={from} to={to} setFrom={setFrom} setTo={setTo} />
          <Button disabled={!rows?.length}
                  onClick={() => rows && downloadCsv(`pb1-${from}-to-${to}.csv`, PB1_COLS, rows, t)}>
            <Download className="size-4" aria-hidden /> {t("Download CSV")}
          </Button>
        </div>
        {error && <p role="alert" className="text-sm text-red-600">{error}</p>}
        {rows && rows.length === 0 && (
          <p className="text-sm text-zinc-500">{t("Nothing posted over these dates.")}</p>
        )}
        {rows && rows.length > 0 && (
          <>
            <p className="text-sm">
              {t("Taxable")}: <b>{fmtMoney(total("taxable"))}</b> · PB1: <b>{fmtMoney(total("pb1"))}</b>
            </p>
            <Table cols={PB1_COLS} rows={rows} />
          </>
        )}
      </CardContent>
    </Card>
  )
}

export default function Compliance() {
  const { t } = useT()
  const loc = useLocale()
  const { roles } = useAuth()
  const property = getCurrentProperty()
  const { guest_report, tax_return } = loc.integrations
  const seesApoa = guest_report && roles.some((r) => APOA_ROLES.includes(r))
  // the PB1 worksheet is the Indonesian return; India's GSTR-1 has its own shape
  const seesPb1 = tax_return && guest_report && roles.some((r) => PB1_ROLES.includes(r))
  return (
    <div className="space-y-5">
      <header className="flex items-center gap-2">
        <ShieldCheck className="size-5 text-brand-600" aria-hidden />
        <h1 className="text-xl font-semibold tracking-tight">{t("Compliance")}</h1>
      </header>
      {!guest_report && !tax_return && (
        <p className="text-sm text-zinc-500">
          {t("No statutory registers are set up for this property's country.")}
        </p>
      )}
      {seesApoa && <ApoaCard property={property} />}
      {seesPb1 && <Pb1Card property={property} />}
    </div>
  )
}
