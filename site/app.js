"use strict";

const $ = (id) => document.getElementById(id);
const REPO_URL = "https://github.com/aschwehm/osm2rnse/";
const lang = () => document.documentElement.lang;

/* Screenshot showcase and lightbox */
const thumbs = [...document.querySelectorAll(".thumb")];
let current = Math.max(0, thumbs.findIndex((b) => b.getAttribute("aria-pressed") === "true"));

function show(index) {
  current = (index + thumbs.length) % thumbs.length;
  const data = thumbs[current].dataset;
  const caption = data[lang()];
  for (const img of [$("stage-img"), $("lb-img")]) {
    img.src = data.src;
    img.alt = caption;
    img.width = data.w;
    img.height = data.h;
  }
  $("stage-cap").textContent = caption;
  $("lb-cap").textContent = caption;
  thumbs.forEach((b, i) => b.setAttribute("aria-pressed", String(i === current)));
}

thumbs.forEach((button, i) => button.addEventListener("click", () => show(i)));
$("stage-zoom").addEventListener("click", () => $("lightbox").showModal());
$("lb-close").addEventListener("click", () => $("lightbox").close());
$("lb-prev").addEventListener("click", () => show(current - 1));
$("lb-next").addEventListener("click", () => show(current + 1));
$("lightbox").addEventListener("click", (event) => {
  if (event.target === $("lightbox")) $("lightbox").close();
});
$("lightbox").addEventListener("keydown", (event) => {
  if (event.key === "ArrowLeft") show(current - 1);
  if (event.key === "ArrowRight") show(current + 1);
});

/* Language toggle: text is in the HTML twice, only alt texts and the date need JS */
let published = null;

function formatDate() {
  if (published) $("rel-date").textContent = published.toLocaleDateString(lang(), { dateStyle: "medium" });
}

function setLang(next) {
  document.documentElement.lang = next;
  for (const img of document.querySelectorAll("img[data-alt-de]")) {
    img.dataset.altEn ??= img.alt;
    img.alt = next === "de" ? img.dataset.altDe : img.dataset.altEn;
  }
  show(current);
  formatDate();
}

let saved = null;
try { saved = localStorage.getItem("lang"); } catch { /* storage blocked */ }
setLang(saved === "de" || saved === "en" ? saved : navigator.language.startsWith("de") ? "de" : "en");
$("lang-toggle").hidden = false;
$("lang-toggle").addEventListener("click", () => {
  setLang(lang() === "de" ? "en" : "de");
  try { localStorage.setItem("lang", lang()); } catch { /* storage blocked: choice is per visit */ }
});

/* Copy report table */
if (navigator.clipboard) {
  $("copy").hidden = false;
  $("copy").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText($("report-table").textContent);
      $("copy-state").textContent = "✓";
    } catch {
      $("copy-state").textContent = "✗";
    }
  });
}

/* Latest release; the static HTML stays as fallback. /releases/latest would skip prereleases. */
const ASSETS = {
  exe: (name) => name.endsWith(".exe"),
  whl: (name) => name.endsWith(".whl"),
  src: (name) => name.endsWith(".tar.gz"),
  sums: (name) => name === "SHA256SUMS.txt",
};

async function loadRelease() {
  const response = await fetch("https://api.github.com/repos/aschwehm/osm2rnse/releases?per_page=1", {
    signal: AbortSignal.timeout(6000),
  });
  if (!response.ok) return;
  const [release] = await response.json();
  if (!release) return;

  $("rel-tag").textContent = release.tag_name;
  const date = new Date(release.published_at);
  if (!Number.isNaN(date.getTime())) {
    published = date;
    formatDate();
  }
  if (release.html_url.startsWith(REPO_URL)) $("rel-link").href = release.html_url;
  for (const [key, matches] of Object.entries(ASSETS)) {
    const asset = release.assets.find((a) => matches(a.name));
    if (asset?.browser_download_url.startsWith(REPO_URL)) {
      document.querySelector(`[data-asset="${key}"]`).href = asset.browser_download_url;
    }
  }
}

loadRelease().catch(() => { /* offline or rate limited: keep the static links */ });
