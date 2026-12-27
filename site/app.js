"use strict";

const $ = (id) => document.getElementById(id);
const REPO_URL = "https://github.com/aschwehm/osm2rnse/";
const lang = () => document.documentElement.lang;
const still = matchMedia("(prefers-reduced-motion: reduce)");

/* Screenshot showcase and lightbox */
const thumbs = [...document.querySelectorAll(".thumb")];
let current = Math.max(0, thumbs.findIndex((b) => b.getAttribute("aria-pressed") === "true"));

function show(index) {
  current = (index + thumbs.length) % thumbs.length;
  const data = thumbs[current].dataset;
  const caption = data[lang()];
  const stage = $("stage-img");
  if (!still.matches && stage.getAttribute("src") !== data.src) crossFade(stage);
  for (const img of [$("stage-img"), $("lb-img")]) {
    img.src = data.src;
    img.alt = caption;
    img.width = data.w;
    img.height = data.h;
  }
  $("stage-cap").textContent = caption;
  $("lb-cap").textContent = caption;
  const two = (n) => String(n).padStart(2, "0");
  $("stage-count").textContent = `${two(current + 1)} / ${two(thumbs.length)} · ${data[lang() === "de" ? "tagDe" : "tagEn"]}`;
  thumbs.forEach((b, i) => b.setAttribute("aria-pressed", String(i === current)));
}

/* The old frame fades out on top while the new one scales in underneath. */
function crossFade(img) {
  const ghost = img.cloneNode();
  ghost.removeAttribute("id");
  ghost.alt = "";
  img.after(ghost);
  const timing = { duration: 320, easing: "cubic-bezier(0.16, 1, 0.3, 1)" };
  img.animate([{ opacity: 0, transform: "scale(0.975)" }, { opacity: 1, transform: "none" }], timing);
  ghost.animate([{ opacity: 1 }, { opacity: 0 }], { ...timing, fill: "forwards" }).finished.then(() => ghost.remove());
}

thumbs.forEach((button, i) => button.addEventListener("click", () => show(i)));
$("stage-prev").addEventListener("click", () => show(current - 1));
$("stage-next").addEventListener("click", () => show(current + 1));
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
  formatSizes();
}

function formatSizes() {
  for (const el of document.querySelectorAll(".size[data-bytes]")) {
    const bytes = Number(el.dataset.bytes);
    const mb = bytes >= 1048576;
    const value = mb ? bytes / 1048576 : Math.max(1, Math.round(bytes / 1024));
    el.textContent = `${value.toLocaleString(lang(), { minimumFractionDigits: mb ? 1 : 0, maximumFractionDigits: mb ? 1 : 0 })} ${mb ? "MB" : "KB"}`;
  }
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
  exe: (name) => name.endsWith("windows-x64.exe") || (name.endsWith(".exe") && !name.includes("arm64")),
  "exe-arm64": (name) => name.endsWith("windows-arm64.exe"),
  "mac-arm64": (name) => name.endsWith("macos-arm64.zip"),
  "mac-x64": (name) => name.endsWith("macos-x86_64.zip"),
  appimage: (name) => name.endsWith(".AppImage"),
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
    const link = document.querySelector(`[data-asset="${key}"]`);
    if (link && asset?.browser_download_url.startsWith(REPO_URL)) {
      link.href = asset.browser_download_url;
      if (asset.size > 0) link.querySelector(".size").dataset.bytes = asset.size;
      const item = link.closest("li");
      if (item) item.hidden = false;
    }
  }
  formatSizes();
  $("rel-live").hidden = false;
  document.querySelector(".plate").classList.add("live");
}

loadRelease().catch(() => { /* offline or rate limited: keep the static links */ });

/* Section scrubber: the section crossing the upper third is active, the footer selects the last one. */
const chapters = [...document.querySelectorAll(".chapters a")];
let active = 0;

function mark(index) {
  active = index;
  chapters.forEach((a, i) => (i === index ? a.setAttribute("aria-current", "location") : a.removeAttribute("aria-current")));
  const item = chapters[index].parentElement;
  $("scrub").style.width = `${item.offsetLeft - item.parentElement.offsetLeft + item.offsetWidth}px`;
}

const sections = chapters.map((a) => document.querySelector(a.hash));
let footerSeen = false;
const inBand = new Set();
const update = () => {
  const index = footerSeen && scrollY > 0 ? sections.length - 1 : sections.findLastIndex((s) => inBand.has(s));
  mark(index < 0 ? active : index);
};
const spy = new IntersectionObserver((entries) => {
  for (const e of entries) inBand[e.isIntersecting ? "add" : "delete"](e.target);
  update();
}, { rootMargin: "-30% 0px -65% 0px" });
sections.forEach((s) => spy.observe(s));
new IntersectionObserver(([e]) => { footerSeen = e.isIntersecting; update(); }).observe(document.querySelector("footer"));
new ResizeObserver(() => mark(active)).observe(document.querySelector(".chapters ul"));

/* One-time reveals, only for content that starts below the fold. */
if (!still.matches) {
  const reveal = new IntersectionObserver((entries) => {
    entries.filter((e) => e.isIntersecting).forEach((e, i) => {
      e.target.style.setProperty("--delay", `${Math.min(i, 8) * 45}ms`);
      e.target.classList.add("in");
      reveal.unobserve(e.target);
    });
  });
  for (const el of document.querySelectorAll(".sec-head, .matrix li, .stage, .thumbs, .deck > div")) {
    if (el.getBoundingClientRect().top < innerHeight) continue;
    el.classList.add("reveal");
    reveal.observe(el);
  }
}
