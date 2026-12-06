import { useEffect } from "react"
import { ConciergeBell } from "lucide-react"

import { LanguageSwitcher } from "../components/LanguageSwitcher"
import { adoptGuestLanguage } from "../lib/dir"
import { useT } from "../lib/i18n"

/** Where an old table or room QR code lands (/menu/<outlet>?table=… or
 *  ?room=…). Guest QR ordering was retired upstream, but the printed codes
 *  are still on tables and in rooms; a guest scanning one is told to ask the
 *  staff instead of meeting a blank page or a sign-in form. The page asks the
 *  server nothing: the same words for every hotel and every code. */
export default function QrMenuRetired() {
  const { t } = useT()
  // a guest's phone speaks their language: follow it until they choose
  useEffect(() => adoptGuestLanguage(), [])
  return (
    <div className="flex min-h-screen flex-col bg-zinc-50 px-4 py-8">
      <div className="mx-auto flex w-full max-w-md justify-end">
        <LanguageSwitcher />
      </div>
      <main className="mx-auto flex w-full max-w-md flex-1 items-center">
        <div className="w-full rounded-xl border border-zinc-200 bg-white p-6 text-center shadow-sm">
          <ConciergeBell className="mx-auto size-10 text-brand-600" aria-hidden />
          <h1 className="mt-4 text-lg font-semibold text-zinc-900">
            {t("Ordering by QR code is no longer available")}
          </h1>
          <p className="mt-2 text-sm text-zinc-600">
            {t("Please ask a member of our staff to see the menu or to order. We are happy to help.")}
          </p>
        </div>
      </main>
    </div>
  )
}
