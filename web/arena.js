// Draws the board from /api/board. Every value is set as text, never as HTML.
const $ = (id) => document.getElementById(id)
const make = (tag, text, cls) => { const e = document.createElement(tag); if (text != null) e.textContent = text; if (cls) e.className = cls; return e }
const EYES = { idle: "- . -", running: "O . O", yes: "^ . ^", no: "x . x" }
// A gloved winner gets big mittens. Everyone else keeps small paws.
const cat = (mood) => `     /\\_____/\\
    /  ${EYES[mood]}  \\
   (    =^=    )
   /|*.*.*.*.*|\\
  / |/\\/\\/\\/\\/| \\
 (_/|*  3 D  *|\\_)
    |\\/\\/\\/\\/\\|
    |_________|
   ${mood === "yes" ? "(@@@) (@@@)" : "  (_)   (_)"}`
const stamp = (v) => make("span", v, "stamp " + (v === "GLOVED" ? "yes" : v === "NOT GLOVED" ? "no" : ""))
const score = (v) => v == null ? "not run" : `${Math.round(v * 100)}%`
const money = (c) => c.usd == null ? "unknown" : `$${c.usd.toFixed(4)}`

function card(contender) {
  const box = make("article", null, "card"), t = contender.latest
  box.append(make("h3", contender.label))
  if (!t) { box.append(make("p", "Hasn't entered the ring yet.")); return box }
  box.append(stamp(t.verdict))
  const list = make("dl")
  const floor = t.declared.min_tps ? ` (floor ${t.declared.min_tps})` : ""
  const rows = [["Memory window", t.window ? `${t.window.toLocaleString("en-US")} tokens` : "as served"], ["Quality", score(t.quality)], ["Depth", score(t.depth)], ["Speed" + floor, `${t.speed_tps ?? "not run"} tokens/s`],
    ["Prompt size", `${(t.depth_context_chars ?? 0).toLocaleString("en-US")} characters`], ["Time", `${t.cost.seconds} s`],
    ["Tokens in / out", `${t.cost.tokens_in.toLocaleString("en-US")} / ${t.cost.tokens_out.toLocaleString("en-US")}`], ["Model bill", money(t.cost)]]
  for (const [name, value] of rows) list.append(make("dt", name), make("dd", value))
  box.append(list)
  if (t.failure) box.append(make("p", "Why: " + t.failure.replaceAll("_", " "), "why"))
  if (t.coach) box.append(make("p", `Coach, after round ${t.round}: ${t.coach.why}`, "coach"))
  return box
}
function row(t) {
  const tr = make("tr"), verdict = make("td"), proof = make("td")
  verdict.append(stamp(t.verdict))
  const zip = make("a", "Download"); zip.href = `/evidence/${t.trial_id}.zip`; proof.append(zip)
  if (/^https:\/\/github\.com\//.test(t.github_url ?? "")) { const gh = make("a", "GitHub"); gh.href = t.github_url; proof.append(" · ", gh) }
  const seen = !t.failure ? "No failure" : t.seen_before.length ? `Yes, ${t.seen_before.length} time${t.seen_before.length > 1 ? "s" : ""}` : "First time"
  tr.append(make("td", t.trial_id), make("td", t.contender + (t.window ? `, ${t.window.toLocaleString("en-US")} tokens` : "")), verdict, make("td", seen), make("td", t.coach?.why ?? ""), proof)
  return tr
}
async function refresh() {
  let wait = 20000
  try {
    const data = await (await fetch("/api/board")).json()
    $("board").replaceChildren(...data.contenders.map(card))
    $("recent").replaceChildren(...data.recent.map(row))
    const p = data.pick
    $("pick").textContent = p ? `Coach's pick: ${p.label}${p.window ? ` with a ${p.window.toLocaleString("en-US")}-token window` : ""}. It met every level at ${p.speed_tps} tokens a second.` : "Coach's pick: nobody yet. No model has met every level."
    $("staging").hidden = !data.staging
    const live = data.live.find((j) => j.state === "running") ?? data.live.find((j) => j.state === "queued"), last = data.recent[0]
    $("cat").textContent = cat(live ? "running" : !last ? "idle" : last.verdict === "GLOVED" ? "yes" : "no")
    $("now").textContent = live ? `${live.contender}: ${live.stage}` : last ? `Last trial: ${last.contender}, ${last.verdict.toLowerCase()}` : "The ring is empty"
    if (data.repo?.startsWith("https://github.com/") && !$("repo").firstChild) { const a = make("a", "Source and checker"); a.href = data.repo; $("repo").append(" · ", a) }
    if (live) wait = 2000
  } catch { $("now").textContent = "The arena didn't answer. Trying again." }
  // A hidden tab stops asking, so it doesn't keep the Sprite awake and billing.
  if (!document.hidden) timer = setTimeout(refresh, wait)
}
let timer
document.addEventListener("visibilitychange", () => { clearTimeout(timer); if (!document.hidden) refresh() })
refresh()

// Snow in the globe. Stands still for people who ask for less motion.
const g = $("snow").getContext("2d"), flakes = Array.from({ length: 70 }, () => ({ x: Math.random() * 300, y: Math.random() * 300, r: 1 + Math.random() * 2.4 }))
const still = matchMedia("(prefers-reduced-motion: reduce)")
function snow() {
  g.clearRect(0, 0, 300, 300); g.fillStyle = "#fff"
  for (const f of flakes) { g.beginPath(); g.arc(f.x, f.y, f.r, 0, 7); g.fill(); f.y = (f.y + f.r * 0.35) % 300; f.x = (f.x + Math.sin(f.y / 24) * 0.4 + 300) % 300 }
  if (!still.matches) requestAnimationFrame(snow)
}
snow()
