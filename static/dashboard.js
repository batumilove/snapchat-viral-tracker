const $ = (id) => document.getElementById(id);
const element = (tag, text) => {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  return node;
};
async function api(path, data) {
  const response = await fetch(path, data === undefined ? {} : {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-Dashboard-Request": "1"},
    body: JSON.stringify(data)
  });
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || body.state || "Request failed");
  return body;
}
function profile(name) {
  const a = element("a", "@" + name);
  if (/^[A-Za-z0-9._-]{1,32}$/.test(name)) a.href = "https://www.snapchat.com/@" + encodeURIComponent(name);
  return a;
}
function thumbnail(value) {
  try {
    const url = new URL(value);
    if (url.protocol === "https:" && !url.username && !url.password && !url.port &&
        /(^|\.)(sc-cdn\.net|snapchat\.com)$/.test(url.hostname)) {
      const img = element("img");
      img.className = "thumb";
      img.alt = "";
      img.src = url.href;
      return img;
    }
  } catch {}
  return "—";
}
function table(id, rows) {
  const body = $(id).tBodies[0];
  body.replaceChildren();
  for (const cells of rows) {
    const row = body.insertRow();
    for (const value of cells) row.insertCell().append(value ?? "—");
  }
}
async function loadData() {
  const [spots, creators, stats, wl] = await Promise.all(
    ["spotlights?limit=50","creators","stats","watchlist"].map(path => api("/api/" + path))
  );
  $("stats").replaceChildren();
  for (const [label, value] of [["Spotlights",stats.total_spotlights],["Creators",stats.total_creators],
      ["Total Views",stats.total_views],["Avg Score",stats.avg_outlier_score?.toFixed(1)]]) {
    const box = element("div");
    box.className = "stat";
    box.append(element("strong",value ?? "—"), element("div",label));
    $("stats").append(box);
  }
  $("lastScrape").textContent = stats.last_scrape_at ? "Last scrape (UTC): " + stats.last_scrape_at : "";
  $("watchlistUsers").replaceChildren(...wl.usernames.map(name => {
    const span = element("span", "@" + name); span.className = "wl-user"; return span;
  }));
  table("spotlightsTable", spots.map(s => [thumbnail(s.thumbnail_url), profile(s.creator_username),
    s.view_count, s.share_count, s.duration_ms == null ? "—" : (s.duration_ms/1000).toFixed(0)+"s",
    s.uploaded_at, s.outlier_score?.toFixed(1)]));
  table("creatorsTable", creators.map(c => {
    const button = element("button", "Refresh");
    button.addEventListener("click", () => scrape(c.username));
    return [profile(c.username), c.display_name, c.subscriber_count, c.last_scraped_at, $("scrapeForm") ? button : ""];
  }));
}
async function scrape(username) {
  $("scrapeResult").textContent = "Collecting…";
  try { $("scrapeResult").textContent = (await api("/api/scrape",{username})).message; await loadData(); }
  catch (err) { $("scrapeResult").textContent = err.message; }
}
$("scrapeForm")?.addEventListener("submit", e => { e.preventDefault(); scrape($("username").value.trim()); });
$("wlBtn")?.addEventListener("click", async () => {
  $("wlBtn").disabled = true;
  try {
    let job = await api("/api/scrape-watchlist",{});
    while (job.state === "running") {
      $("wlResult").textContent = "Collecting…";
      await new Promise(resolve => setTimeout(resolve, 1500));
      job = await api(job.status_url);
    }
    $("wlResult").textContent = job.state + " " + JSON.stringify(job.summary);
    await loadData();
  } catch (err) { $("wlResult").textContent = err.message; }
  finally { $("wlBtn").disabled = false; }
});
$("manualForm")?.addEventListener("submit", async e => {
  e.preventDefault();
  try {
    const result = await api("/api/manual",{url:$("m_url").value, creator_username:$("m_creator").value,
      estimated_views:Number($("m_views").value), estimated_shares:Number($("m_shares").value),
      description:$("m_desc").value, notes:$("m_notes").value});
    alert(result.message); $("manualForm").reset();
  } catch (err) { alert(err.message); }
});
function refresh() { loadData().catch(err => { $("lastScrape").textContent = err.message; }); }
refresh();
setInterval(refresh, 60000);
