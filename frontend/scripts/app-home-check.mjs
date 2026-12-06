#!/usr/bin/env node
/** Every app opens on a page its user is given. An app's first page can be
 *  one a role does not get (the Housekeeping Board is for supervisors and the
 *  desk, not attendants), so the switcher, the launcher and search open an
 *  app on appHome, never on its first item. Permissions are the grants in the
 *  doctype JSON, what a site starts with; kamra/tests/test_role_screen_access.py
 *  checks the same menu against a site's real permissions. */
import assert from "node:assert/strict"
import fs from "node:fs"
import os from "node:os"
import path from "node:path"
import { fileURLToPath, pathToFileURL } from "node:url"
import { build } from "esbuild"

const src = fileURLToPath(new URL("../src/", import.meta.url))
const appsTs = path.join(src, "lib/apps.ts")

// icons, React and the API client play no part in picking a page
const icons = fs.readFileSync(appsTs, "utf8").match(/import \{([^}]*)\} from "lucide-react"/)[1]
  .split(",").map((s) => s.trim().split(/\s+as\s+/)[0]).filter(Boolean)
const stubs = {
  "lucide-react": icons.map((name) => `export const ${name} = null`).join("\n"),
  react: "export const useEffect = () => {}; export const useState = (v) => [v, () => {}]",
  "./api": "export const call = () => Promise.resolve(null)",
}
const dir = fs.mkdtempSync(path.join(os.tmpdir(), "app-home-"))
await build({
  entryPoints: [appsTs],
  bundle: true, format: "esm", platform: "node", outfile: path.join(dir, "apps.mjs"), logLevel: "silent",
  define: { "import.meta.env.PROD": "true" },
  plugins: [{
    name: "stand-ins",
    setup(b) {
      b.onResolve({ filter: /^(lucide-react|react|\.\/api)$/ }, (a) => ({ path: a.path, namespace: "stub" }))
      b.onLoad({ filter: /.*/, namespace: "stub" }, (a) => ({ contents: stubs[a.path], loader: "js" }))
    },
  }],
})
const { APPS, appHome, itemVisible, visibleApps } = await import(pathToFileURL(path.join(dir, "apps.mjs")).href)
fs.rmSync(dir, { recursive: true, force: true })

// {doctype: [permission types]} a role holds in the doctype JSON, as whoami's `can`
const doctypes = fileURLToPath(new URL("../../kamra/kamra/doctype/", import.meta.url))
const NOT_PTYPES = new Set(["role", "permlevel", "if_owner", "doctype", "name", "parent", "parentfield",
  "parenttype", "idx", "docstatus", "creation", "modified", "modified_by", "owner"])
function canFor(role) {
  const can = {}
  for (const name of fs.readdirSync(doctypes)) {
    const file = path.join(doctypes, name, `${name}.json`)
    if (!fs.existsSync(file)) continue
    const doc = JSON.parse(fs.readFileSync(file, "utf8"))
    if (doc.istable) continue
    const held = new Set()
    for (const row of doc.permissions ?? []) {
      if (row.role !== role || row.permlevel) continue
      for (const [key, value] of Object.entries(row)) if (value === 1 && !NOT_PTYPES.has(key)) held.add(key)
    }
    if (held.size) can[doc.name] = [...held]
  }
  return can
}

const ROLES = ["Front Desk", "Housekeeping", "Housekeeping Supervisor", "Night Auditor", "Finance",
  "F&B Manager", "Revenue Manager", "Hotel Admin"]
let opened = 0
for (const role of ROLES) {
  const can = canFor(role)
  assert.ok(can.Property, `${role}: no Property permissions read from the doctype JSON`)
  for (const app of visibleApps([role], undefined, can)) {
    const home = appHome(app, [role], can)
    assert.ok(home, `${role}: the ${app.id} app has no page for them`)
    assert.ok(itemVisible(app.items.find((i) => i.to === home), [role], can), `${role}: ${app.id} opens on ${home}`)
    opened += 1
  }
}
assert.ok(opened > 20, "too few apps opened: the menu was not read")

// the case that sent attendants to a permission error
const housekeeping = APPS.find((a) => a.id === "housekeeping")
assert.equal(appHome(housekeeping, ["Housekeeping"], canFor("Housekeeping")), "/housekeeping")
assert.equal(appHome(housekeeping, ["Housekeeping Supervisor"], canFor("Housekeeping Supervisor")),
  "/housekeeping-board")

// and no screen opens an app on its first item, whoever is looking
const firstItem = /\.items\.find\(\(i\) => i\.to\)/
const offenders = fs.readdirSync(src, { recursive: true })
  .filter((f) => /\.tsx?$/.test(f) && firstItem.test(fs.readFileSync(path.join(src, f), "utf8")))
assert.deepEqual(offenders, [], "open an app with appHome(app, roles, can)")

console.log(`app-home: ${opened} app openings across ${ROLES.length} roles land on a page the role is given`)
