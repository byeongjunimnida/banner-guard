// 담당자 화면. 프레임워크 없이 fetch + DOM 으로 구성 (빌드 도구 불필요).
"use strict";

const $ = (sel) => document.querySelector(sel);
// OCR 텍스트 등 외부에서 온 문자열은 반드시 이스케이프해서 넣는다 (XSS 방지).
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const img = (reportId) => `/api/reports/${reportId}/image`;
const fmt = (ts) => (ts ? ts.replace("T", " ").slice(0, 16) : "-");
// 정규화 키(01023456789)를 사람이 읽는 표기(010-2345-6789)로
const phoneFmt = (k) => {
  if (/^1[5-8]\d{6}$/.test(k)) return k.replace(/(\d{4})(\d{4})/, "$1-$2");
  if (k.startsWith("02")) return k.replace(/^(02)(\d{3,4})(\d{4})$/, "$1-$2-$3");
  if (k.startsWith("050") && k.length === 12) return k.replace(/^(\d{4})(\d{4})(\d{4})$/, "$1-$2-$3");
  if (k.startsWith("050")) return k.replace(/^(\d{4})(\d{3})(\d{4})$/, "$1-$2-$3");
  return k.replace(/^(\d{3})(\d{3,4})(\d{4})$/, "$1-$2-$3");
};
const phones = (list) => esc(list.map(phoneFmt).join(", "));
// 과태료 표시: 부과 권고 회차(설정 탭) 전은 계도. 차수는 이전 처분 기준 (서버 violations.fine_stage, 시행령 별표 8)
const fineTag = (f) => {
  if (!f.applies) return `<span class="hint">부과까지 ${f.rounds_to_fine}회</span>`;
  if (f.pending) return `<span class="tag danger">부과 권고 · 부과 시 ${f.stage}차</span>`;
  return `<span class="tag done">${f.last_stage}차 부과됨</span>`;
};
const REASON = { low_ocr: "판독 번호 일치(저신뢰)", same_link: "인쇄된 웹 주소 일치", similar_name: "업체명 유사", similar_design: "디자인 유사",
  nearby_location: "과거 게시 지점 부근", unidentified: "업체 미확인" };
// 확정 전 업체명의 출처 (queries._name_info)
const NAME_SOURCE = { store: "상가정보 등록 상호", reports: "표기 중 자동 선택", officer: "담당자 확정" };

// 담당자 전용 화면. 데이터 API는 로그인 세션 쿠키가 있어야 응답한다 (서버에서 확인).
async function api(path, opts = {}) {
  const res = await fetch(path, opts);
  if (res.status === 401) { showLogin(); throw new Error("담당자 로그인이 필요합니다."); }
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body.detail || `${res.status} ${res.statusText}`);
  }
  return res.headers.get("content-type")?.includes("json") ? res.json() : res.text();
}
const post = (path, data) => api(path, {
  method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data ?? {}),
});

// ------------------------------------------------------------------ 로그인
function showLogin() { $("#login").hidden = false; }
$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const res = await fetch("/api/public/login", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username: fd.get("username"), password: fd.get("password") }) });
  if (!res.ok) { $("#login-error").textContent = (await res.json().catch(() => ({}))).detail || "로그인 실패"; return; }
  e.target.reset();
  $("#login-error").textContent = "";
  $("#login").hidden = true;
  start();
});
$("#logout").addEventListener("click", async () => {
  await fetch("/api/public/logout", { method: "POST" });
  location.reload();
});

// ------------------------------------------------------------------ 탭
const loaders = {};
document.querySelectorAll("nav button").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));
function showTab(name) {
  document.querySelectorAll("nav button").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.id === `tab-${name}`));
  // 로그인이 필요하면 api()가 로그인 화면을 띄우므로 경고창은 생략
  loaders[name]?.().catch((e) => { if ($("#login").hidden) alert(e.message); });
}

// ------------------------------------------------------------------ 대시보드
let map, layer;
loaders.dashboard = async () => {
  const [s, vs] = await Promise.all([api("/api/stats"), api("/api/violators")]);
  $("#badge-review").textContent = s.pending_review || "";
  // 핵심 지표만 보여 준다. 사진 분석 대기는 쌓였을 때만 표시.
  const items = [
    ["접수된 신고", s.reports], ["철거 대기", s.open_cases], ["철거 완료", s.closed_cases],
    ["위반 주체", s.violators], ["반복 위반 업체", s.repeat_violators], ["확인 대기", s.pending_review],
    ["과태료 미처리", s.fines_pending],   // 부과 권고 회차 중 '부과 처리' 기록이 없는 회차 수
    ...(s.analyzing ? [["사진 분석 대기", s.analyzing]] : []),
  ];
  $("#stats").innerHTML = items.map(([l, v]) => `<div class="stat"><div class="v">${esc(v)}</div><div class="l">${l}</div></div>`).join("");

  // 업체 행을 누르면 지도에 그 업체만 표시 (다시 누르면 전체). 상세 이력은 '이력' 링크로.
  // 순서는 서버가 정한다: 과태료 미처리 -> 위반 회차 -> 최근 적발 (queries._action_order)
  $("#action-table").innerHTML = "<tr><th>업체명</th><th>위반 회차</th><th>과태료</th><th>최근 적발</th></tr>" +
    vs.map((v) => `<tr class="clickable" data-vid="${v.id}">
      <td><span class="dot" style="background:${colorOf(v.id)}"></span> ${esc(v.business_name || "(미상)")}
        <a href="#" class="hint" data-detail="${v.id}">이력</a></td>
      <td>${v.violation.count}회 <span class="hint">(${v.violation.cases}개소)</span></td>
      <td>${fineTag(v.violation.fine)}</td><td>${fmt(v.violation.last_seen).slice(0, 10)}</td></tr>`).join("");
  $("#action-table").querySelectorAll("tr[data-vid]").forEach((tr) => tr.addEventListener("click", (e) => {
    e.preventDefault();
    if (e.target.dataset.detail) { showTab("violators"); openViolator(e.target.dataset.detail); return; }
    setMapFilter(mapData.filter === +tr.dataset.vid ? null : +tr.dataset.vid);
  }));

  mapData.cases = await api("/api/cases");   // 철거 완료된 현장(철거 흔적)까지 모두
  mapData.names = Object.fromEntries(vs.map((v) => [v.id, v.business_name || `업체 #${v.id}`]));
  // 회차 정보: 정비 대상 -> 몇 회차인지 (서버 violation.rounds 그대로 사용, 팝업 표시용)
  mapData.round = {};
  for (const v of vs) for (const r of v.violation.rounds) for (const id of r.case_ids) mapData.round[id] = r.no;
  fillPeriodOptions();
  drawMap();
};

// ---- 게시 빈도 지도: 기간(전체/연/월)을 고르면 그 기간에 적발된 현수막을 지점별로 모아 원 크기로 보여 준다
// 색 = 업체 (같은 업체는 어디서든 같은 색), 원 크기 = 그 지점에서 그 업체의 적발 수. 업체 미확인은 회색.
// 진하기 = 철거 상태: 철거 대기(아직 걸려 있음)는 진하게, 철거 완료(흔적)는 조금 흐리게. 회차와는 무관하다.
const mapData = { cases: [], names: {}, filter: null, round: {} };   // filter: 지도에 보일 업체 id (null = 전체)
const GRID_DEG = 0.0006;   // 약 60m 격자. 같은 칸의 정비 대상 = 같은 게시 '지점'으로 모아 빈도를 센다 (현수막 1장을 정하는 묶음 반경 25m와는 별개)
const PALETTE = ["#d1242f", "#1f6feb", "#1a7f37", "#8250df", "#bf8700", "#0a7ea4", "#cf5a00", "#bf3989"];
const UNKNOWN_COLOR = "#8c959f";
// 업체 id로 색을 고정한다 -> 표·지도·범례, 새로 고침 후에도 같은 업체는 같은 색
const colorOf = (vid) => (vid ? PALETTE[(vid - 1) % PALETTE.length] : UNKNOWN_COLOR);

function setMapFilter(vid) {
  mapData.filter = vid;
  $("#action-table").querySelectorAll("tr[data-vid]").forEach((tr) => tr.classList.toggle("selected", +tr.dataset.vid === vid));
  drawMap();
}

function fillPeriodOptions() {
  const sel = $("#map-period");
  const keep = sel.value;
  const months = [...new Set(mapData.cases.map((c) => c.first_reported_at.slice(0, 7)))].sort().reverse();
  const years = [...new Set(months.map((m) => m.slice(0, 4)))];
  sel.innerHTML = '<option value="">전체 기간</option>' +
    years.map((y) => `<option value="${y}">${y}년</option>`).join("") +
    months.map((m) => `<option value="${m}">${m.replace("-", "년 ")}월</option>`).join("");
  if ([...sel.options].some((o) => o.value === keep)) sel.value = keep;
}

function drawMap() {
  if (typeof L === "undefined") { $("#map").textContent = "지도 라이브러리를 불러오지 못했습니다 (인터넷 연결 필요)."; return; }
  if (!map) {
    map = L.map("map").setView([36.35, 127.385], 12);   // 대전광역시
    L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", { attribution: "© OpenStreetMap" }).addTo(map);
  }
  layer?.remove();
  layer = L.layerGroup().addTo(map);
  const period = $("#map-period").value;   // "", "2026", "2026-12"
  const inPeriod = mapData.cases.filter((c) => c.first_reported_at.startsWith(period));
  const shown = inPeriod.filter((c) => mapData.filter === null || c.violator_id === mapData.filter);
  // 같은 칸이라도 업체·회차·철거 상태가 다르면 따로 표시한다 (색 = 업체, 진하기 = 철거 대기인지)
  const spots = new Map();
  for (const c of shown) {
    const round = mapData.round[c.id] ?? null;   // 업체 미확인은 회차가 없다
    const closed = c.status === "closed";
    const key = `${Math.round(c.lat / GRID_DEG)}:${Math.round(c.lon / GRID_DEG)}:${c.violator_id ?? "-"}:${round}:${closed}`;
    const s = spots.get(key) || { lat: 0, lon: 0, vid: c.violator_id, round, closed, cases: [] };
    s.lat += c.lat; s.lon += c.lon; s.cases.push(c);
    spots.set(key, s);
  }
  const pts = [];
  // 철거 완료를 먼저, 철거 대기를 나중에 그려 겹칠 때 아직 걸려 있는 현수막이 위에 오게 한다
  for (const s of [...spots.values()].sort((a, b) => b.closed - a.closed || (a.round ?? 99) - (b.round ?? 99))) {
    const n = s.cases.length, lat = s.lat / n, lon = s.lon / n;
    const who = s.vid ? mapData.names[s.vid] || `업체 #${s.vid}` : "업체 미확인";
    const color = colorOf(s.vid);
    const dates = s.cases.map((c) => c.first_reported_at.slice(0, 10)).sort();
    pts.push([lat, lon]);
    L.circleMarker([lat, lon], { radius: 6 + 4 * Math.sqrt(n - 1), color, weight: 2, fillColor: color,
        opacity: s.closed ? 0.4 : 0.85, fillOpacity: s.closed ? 0.3 : 0.75 })
      .bindPopup(`<b>${esc(who)}</b>${s.round ? ` · ${s.round}회차` : ""}${s.closed ? " (철거 완료)" : ""}<br>` +
        `적발 ${n}건 (${dates[0]}${n > 1 ? " ~ " + dates[n - 1] : ""})<br>` +
        `<span class="hint">철거 대기 ${s.cases.filter((c) => c.status === "open").length}건 · 정비 대상 ${s.cases.map((c) => "#" + c.id).join(" ")}</span>`)
      .addTo(layer);
  }
  drawLegend(inPeriod);
  const label = period ? $("#map-period").selectedOptions[0].text : "전체 기간";
  const who = mapData.filter === null ? "" : ` · ${mapData.names[mapData.filter] || ""}만 표시`;
  $("#map-summary").textContent = `${label}${who}: 적발 현수막 ${shown.length}건`;
  if (pts.length) map.fitBounds(pts, { padding: [30, 30], maxZoom: 17 });
}

// 범례 = 업체별 색 + 적발 수. 누르면 그 업체만 보기 (표의 행을 누른 것과 같음)
function drawLegend(cases) {
  const count = new Map();
  for (const c of cases) count.set(c.violator_id ?? null, (count.get(c.violator_id ?? null) || 0) + 1);
  const chip = (vid, name, n) => `<button class="chip${mapData.filter === vid ? " on" : ""}" data-vid="${vid ?? ""}">
    <span class="dot" style="background:${colorOf(vid)}"></span>${esc(name)} ${n}</button>`;
  $("#map-legend").innerHTML =
    [...count].filter(([vid]) => vid !== null).map(([vid, n]) => chip(vid, mapData.names[vid] || `업체 #${vid}`, n)).join("") +
    (count.get(null) ? `<span class="chip muted"><span class="dot" style="background:${UNKNOWN_COLOR}"></span>업체 미확인 ${count.get(null)}</span>` : "") +
    (mapData.filter !== null ? '<button class="chip reset" data-vid="all">전체 보기</button>' : "");
  $("#map-legend").querySelectorAll("button[data-vid]").forEach((b) => b.addEventListener("click", () => {
    const vid = b.dataset.vid === "all" ? null : +b.dataset.vid;
    setMapFilter(mapData.filter === vid ? null : vid);
  }));
}
$("#map-period").addEventListener("change", drawMap);

// ------------------------------------------------------------------ 확인 대기열
// 사진 아래에는 판단에 필요한 요약만 (업체명·번호·신고 일시). 판독한 전체 글자는 접어 두고 필요할 때 펼친다.
// 사진은 높이를 제한해 보여 주고, 누르면 확대 보기(viewer)가 열린다.
const caseBox = (r) => r ? `<div class="photo"><img src="${img(r.id)}" loading="lazy"><span class="zoom-hint">🔍 눌러서 확대</span></div>
  <dl class="facts">
    <dt>업체명</dt><dd>${esc(r.business_name || "읽지 못함")}</dd>
    <dt>전화번호</dt><dd>${r.phones ? phones(r.phones.split(",")) : "읽지 못함"}</dd>
    <dt>신고</dt><dd>${fmt(r.reported_at)}</dd>
  </dl>
  ${r.ocr_text ? `<details class="ocr-more"><summary>판독한 전체 글자</summary><div class="ocr">${esc(r.ocr_text)}</div></details>` : ""}` : "";
const targetBox = (t) => t ? `<b>${esc(t.business_name || "(미상)")}</b>
  <div class="hint">${phones(t.phones) || "번호 없음"}</div>
  ${t.report ? `<div class="photo"><img src="${img(t.report.id)}" loading="lazy"></div>` : ""}` : "";

// ---- 후보에 없는 업체로 지정: 검색창 하나로 '번호 / 기존 업체 / 새 업체' 세 경우를 모두 처리한다.
// 입력한 글자로 등록된 업체를 먼저 찾아 보여 줘서, 같은 업체를 새로 또 만드는 일을 막는다.
const digitsOf = (s) => s.replace(/\D/g, "");
// 전체 전화번호처럼 보이는지 (정확한 형식 검사는 서버 normalize_phone 이 한다)
const looksLikeFullPhone = (d) => /^(0\d{8,11}|1[5-8]\d{6})$/.test(d);
const nameKey = (s) => s.replace(/\s+/g, "").toLowerCase();

function searchResults(text, violators) {
  const t = text.trim();
  if (!t) return '<p class="hint">업체명 일부나 전화번호를 입력하면 등록된 업체를 먼저 찾아 보여 줍니다.</p>';
  const d = digitsOf(t);
  const isPhone = d.length >= 4 && d.length >= t.replace(/[\s-]/g, "").length - 1;   // 거의 숫자만 입력
  const hits = violators.filter((v) => isPhone
    ? v.phones.some((p) => p.includes(d))
    : nameKey(v.business_name || "").includes(nameKey(t))).slice(0, 5);   // 많아도 상위 5개만
  const row = (main, sub, btn) => `<div class="result"><div>${main}<div class="hint">${sub}</div></div>${btn}</div>`;
  let html = hits.map((v) => row(`<span class="dot" style="background:${colorOf(v.id)}"></span> <b>${esc(v.business_name || "(미상)")}</b>`,
    `${phones(v.phones) || "번호 없음"} · 위반 ${v.violation.count}회차`,
    // 번호로 찾았으면 번호로 확정(사진에서 확인한 번호도 함께 기록), 이름으로 찾았으면 그 업체에 연결
    isPhone && looksLikeFullPhone(d)
      ? `<button class="primary small" data-act="phone" data-phone="${esc(d)}">이 업체로 확정</button>`
      : `<button class="primary small" data-act="pick" data-vid="${v.id}">이 업체로 확정</button>`)).join("");
  if (!hits.length) html += '<p class="hint">일치하는 등록 업체가 없습니다.</p>';
  if (isPhone && !hits.length) {
    html += looksLikeFullPhone(d)
      ? row(`＋ <b>${esc(phoneFmt(d))}</b> 새 업체로 등록`, "사진에서 읽은 업체명으로 등록됩니다",
          `<button class="small" data-act="phone" data-phone="${esc(d)}">새 업체 등록</button>`)
      : '<p class="hint">전화번호는 끝까지 입력해야 새 업체로 등록할 수 있습니다.</p>';
  } else if (!isPhone && !hits.some((v) => nameKey(v.business_name || "") === nameKey(t))) {   // 이름이 똑같은 업체가 있으면 새로 만들지 않게
    html += row(`＋ <b>'${esc(t)}'</b> 새 업체로 등록`, "번호 없는 처음 보는 업체일 때",
      `<button class="small" data-act="new" data-name="${esc(t)}">새 업체 등록</button>`);
  }
  return html;
}

loaders.review = async () => {
  const [q, vs] = await Promise.all([api("/api/review"), api("/api/violators")]);
  $("#badge-review").textContent = (q.identify.length + q.merge.length) || "";

  // 1) 업체 미확인 정비 대상: 반드시 업체를 정해야 대기열에서 사라진다.
  //    왼쪽 = 신고 사진, 오른쪽 = 후보 업체 카드(사진 나란히 비교) + 후보에 없을 때 쓰는 검색(접어 둠)
  const identify = q.identify.map((g) => {
    const actId = g.anchor_id ?? g.candidates[0]?.id;
    return `<div class="card identify-item" data-id="${actId}">
      <div class="identify-head"><span class="tag warn">업체 미확인</span> <b>정비 대상 #${g.case_id}</b>
        <span class="hint">${esc(g.why)}</span></div>
      <div class="identify-body">
        <div class="identify-photo"><h3 class="sub">확인할 신고 사진</h3>${caseBox(g.case_report)}</div>
        <div>
          <h3 class="sub">후보 업체 <span class="hint">근거 점수순 · 사진을 눌러 크게 비교</span></h3>
          <div class="cand-grid">${g.candidates.map((c, i) => `
            <div class="cand${i === 0 ? " best" : ""}">
              <div class="cand-name"><span class="rank">${i + 1}</span> <b>${esc(c.target.business_name || "(미상)")}</b></div>
              <div class="hint">${phones(c.target.phones) || "번호 없음"}</div>
              ${c.target.report ? `<div class="photo"><img src="${img(c.target.report.id)}" loading="lazy"></div>` : ""}
              <div class="cand-why"><span class="tag">${REASON[c.reason] || esc(c.reason)}</span> ${esc(c.detail)}</div>
              <div class="score"><div class="bar"><i style="width:${Math.round(Math.min(1, c.score) * 100)}%"></i></div>
                <span>${Math.round(Math.min(1, c.score) * 100)}점</span></div>
              <div class="cand-actions"><button class="primary" data-act="approve" data-cand="${c.id}">이 업체로 확정</button>
                <button class="ghost" data-act="reject" data-cand="${c.id}">아님</button></div>
            </div>`).join("")}
            <!-- 후보 카드 옆 빈자리에 놓는 '다른 업체' 카드: 검색창 하나로 기존 업체 연결·새 업체 등록 -->
            <div class="cand other">
              <div class="cand-name"><span class="rank plus">＋</span> <b>후보에 없는 업체</b></div>
              <div class="hint">${g.candidates.length ? "위 후보가 모두 아니면 직접 찾아 지정" : "근거로 찾은 후보가 없습니다. 직접 찾아 지정하세요"}</div>
              <input class="biz-search" data-search placeholder="🔍 업체명 또는 전화번호" autocomplete="off">
              <div class="search-results">${searchResults("", vs)}</div>
            </div>
          </div>
        </div>
      </div></div>`;
  }).join("");

  // 2) 서로 다른 두 업체가 같은 업체인지 (번호가 2개인 업체 등)
  const merge = q.merge.map((c) => `
    <div class="card review-item" data-id="${c.id}">
      <div><span class="tag">${REASON[c.reason] || esc(c.reason)}</span><b> 정비 대상 #${c.case_id}</b>${caseBox(c.case_report)}</div>
      <div><b>같은 업체일 수 있음:</b> ${targetBox(c.target)}</div>
      <div class="actions"><div class="hint">${esc(c.detail)} (점수 ${c.score})</div>
        <button class="primary" data-act="approve" data-cand="${c.id}">같은 업체로 합치기</button>
        <button class="danger" data-act="reject" data-cand="${c.id}">다른 업체</button></div>
    </div>`).join("");

  $("#review-list").innerHTML =
    (identify ? `<h2>업체 미확인 정비 대상 (${q.identify.length})</h2>${identify}` : "") +
    (merge ? `<h2>같은 업체 여부 확인 (${q.merge.length})</h2>${merge}` : "") ||
    '<p class="hint">확인할 항목이 없습니다.</p>';

  // 검색창에 입력할 때마다 결과를 다시 그린다
  $("#review-list").querySelectorAll("[data-search]").forEach((input) => input.addEventListener("input", () => {
    input.nextElementSibling.innerHTML = searchResults(input.value, vs);
  }));

  $("#review-list").querySelectorAll(".identify-item, .review-item").forEach((el) => el.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-act]");
    if (!b) return;
    const act = b.dataset.act;
    const id = b.dataset.cand || el.dataset.id;
    try {
      // 검색 결과 버튼은 고른 값(번호·업체 id·업체명)을 버튼 자체에 담고 있다
      if (act === "reject") await post(`/api/review/${id}/reject`);
      else if (act === "approve") await post(`/api/review/${id}/approve`);
      else if (act === "phone") await post(`/api/review/${id}/approve`, { phone: b.dataset.phone });
      else if (act === "pick") await post(`/api/review/${id}/approve`, { violator_id: +b.dataset.vid });
      else if (act === "new") await post(`/api/review/${id}/approve`, { new_business_name: b.dataset.name });
      loaders.review();
    } catch (err) { alert(err.message); }
  }));
};

// ------------------------------------------------------------------ 사진 확대 보기
// 담당자 화면의 사진(지도 제외)을 누르면 전체 화면으로 연다. 휠 = 커서 위치 기준 확대/축소, 끌기 = 이동.
// 원본 해상도(휴대폰 3000x4000)를 그대로 쓰므로 확대해도 현수막 글자를 읽을 수 있다.
const viewer = document.createElement("div");
viewer.className = "viewer";
viewer.hidden = true;
viewer.innerHTML = `<img alt="확대 사진" draggable="false">
  <div class="viewer-bar"><button data-z="in">＋ 확대</button><button data-z="out">－ 축소</button>
    <button data-z="fit">화면 맞춤</button><button data-z="close">닫기 (Esc)</button></div>
  <div class="viewer-tip">휠: 확대·축소 · 끌기: 이동 · 더블클릭: 확대/맞춤</div>`;
document.body.append(viewer);
const vImg = viewer.querySelector("img");
const view = { s: 1, x: 0, y: 0, fit: 1 };   // s = 원본 대비 배율, (x, y) = 사진 왼쪽 위 위치(px)
const applyView = () => { vImg.style.transform = `translate(${view.x}px, ${view.y}px) scale(${view.s})`; };
function fitView() {
  const W = innerWidth, H = innerHeight - 60;   // 아래 버튼 줄 높이만큼 뺀다
  view.fit = view.s = Math.min(W / vImg.naturalWidth, H / vImg.naturalHeight) * 0.96;
  view.x = (W - vImg.naturalWidth * view.s) / 2;
  view.y = (H - vImg.naturalHeight * view.s) / 2;
  applyView();
}
// (px, py) 지점이 화면에서 그대로 있도록 배율을 바꾼다 (지도 앱의 확대와 같은 방식)
function zoomAt(factor, px = innerWidth / 2, py = innerHeight / 2) {
  const s = Math.min(Math.max(view.s * factor, view.fit * 0.5), 3);
  view.x = px - (px - view.x) * (s / view.s);
  view.y = py - (py - view.y) * (s / view.s);
  view.s = s;
  applyView();
}
function openViewer(src) {
  viewer.hidden = false;
  vImg.onload = fitView;
  vImg.src = src;
  if (vImg.complete && vImg.naturalWidth) fitView();
}
const closeViewer = () => { viewer.hidden = true; };
document.addEventListener("click", (e) => {
  const im = e.target.closest("main img");
  if (im && !im.closest("#map")) openViewer(im.src);
});
document.addEventListener("keydown", (e) => { if (!viewer.hidden && e.key === "Escape") closeViewer(); });
viewer.addEventListener("click", (e) => {
  const z = e.target.dataset.z;
  if (z === "in") zoomAt(1.5); else if (z === "out") zoomAt(1 / 1.5);
  else if (z === "fit") fitView(); else if (z === "close" || e.target === viewer) closeViewer();
});
viewer.addEventListener("wheel", (e) => { e.preventDefault(); zoomAt(e.deltaY < 0 ? 1.2 : 1 / 1.2, e.clientX, e.clientY); }, { passive: false });
vImg.addEventListener("dblclick", (e) => (view.s > view.fit * 1.5 ? fitView() : zoomAt(3, e.clientX, e.clientY)));
let drag = null;
vImg.addEventListener("pointerdown", (e) => { drag = { x: e.clientX - view.x, y: e.clientY - view.y }; vImg.setPointerCapture(e.pointerId); });
vImg.addEventListener("pointermove", (e) => { if (drag) { view.x = e.clientX - drag.x; view.y = e.clientY - drag.y; applyView(); } });
vImg.addEventListener("pointerup", () => { drag = null; });

// ------------------------------------------------------------------ 위반 주체
loaders.violators = async () => {
  const vs = await api("/api/violators");
  // 서버 정렬(과태료 미처리 -> 위반 회차 -> 최근 적발) 그대로. 마지막 칸은 과태료 처리 버튼
  $("#violator-table").innerHTML = "<tr><th>#</th><th>업체명</th><th>번호</th><th>위반 회차</th><th>과태료</th><th>과태료 처리</th></tr>" +
    vs.map((v) => `<tr class="clickable" data-vid="${v.id}"><td>${v.id}</td><td>${esc(v.business_name || "(미상)")}</td>
      <td>${phones(v.phones)}</td><td>${v.violation.count}회</td><td>${fineTag(v.violation.fine)}</td><td>${fineAction(v.violation)}</td></tr>`).join("");
  $("#violator-table").querySelectorAll("tr[data-vid]").forEach((tr) => tr.addEventListener("click", (e) => {
    const b = e.target.closest("[data-fine-day]");
    if (b) imposeFine(+tr.dataset.vid, b.dataset.fineDay, b.dataset.fineNo, b.dataset.fineStage);   // 버튼: 처리 후 상세도 연다
    else openViolator(tr.dataset.vid);
  }));
  markSelectedViolator();   // 목록을 새로 그려도 고른 행 표시 유지 (이름 확정 후 등)
};

// 목록의 과태료 처리 칸: 미처리 회차가 있으면 가장 오래된 미처리 회차의 버튼 (여러 회차가 밀려 있으면 한 번에 하나씩)
function fineAction(p) {
  const r = p.rounds.find((x) => x.fine_due && !x.fine);
  if (r) return `<button class="primary small" data-fine-day="${r.removal_day}" data-fine-no="${r.no}" data-fine-stage="${p.fine.stage}">${r.no}회차 부과 처리</button>` +
    (p.fines_pending > 1 ? ` <span class="hint">외 ${p.fines_pending - 1}회차</span>` : "");
  return p.fine.applies ? '<span class="tag done">처리 완료</span>' : '<span class="hint">-</span>';
}

// 담당자가 실제 처분한 뒤 기록만 남긴다 (처분 번호 등은 메모로)
async function imposeFine(vid, day, no, stage) {
  const memo = prompt(`${no}회차 과태료(${stage}차)를 부과 처리했다고 기록합니다.\n메모(처분 번호 등, 비워도 됨):`, "");
  if (memo === null) return;   // 취소 누름
  try { await post(`/api/violators/${vid}/fines`, { removal_day: day, memo }); }
  catch (err) { alert(err.message); return; }
  await loaders.violators();
  openViolator(vid);
}

// 고른 위반 주체 행을 파랗게 남긴다 (정비 대상 탭과 같은 방식)
let selectedViolator = null;
const markSelectedViolator = () => $("#violator-table").querySelectorAll("tr[data-vid]")
  .forEach((tr) => tr.classList.toggle("selected", +tr.dataset.vid === selectedViolator));

// 상세 상단 '과태료' 항목: 부과 권고 회차마다 한 줄 (처리 기록·취소 또는 미처리). 부과 처리는 목록의 버튼으로.
// 과태료는 업체의 회차 단위라, 현수막 단위인 회차표와 섞지 않고 업체 정보 묶음에 모아 보여 준다.
function fineRecords(p) {
  const record = (f) => `<span class="tag done">${f.stage}차 부과</span> ${fmt(f.imposed_at).slice(0, 10)}
    ${f.memo ? `<span class="hint">(${esc(f.memo)})</span>` : ""} <button class="small" data-fine-cancel="${f.id}">취소</button>`;
  const lines = p.rounds.filter((r) => r.fine_due).map((r) =>
    `<div><b>${r.no}회차</b> · ${r.fine ? record(r.fine) : '<span class="tag warn">미처리</span>'}</div>`);
  // 처리 뒤 업체 분리·반려로 그 주기의 적발이 없어진 기록
  for (const f of p.fines_orphan) lines.push(`<div><span class="hint">철거일 ${f.removal_day} (회차 없어짐)</span> · ${record(f)}</div>`);
  return lines.length ? `<dt>과태료</dt><dd>${lines.join("")}</dd>` : "";
}

async function openViolator(vid) {
  selectedViolator = +vid;
  markSelectedViolator();
  const v = await api(`/api/violators/${vid}`);
  const openCount = v.cases.filter((c) => c.status !== "closed").length;
  // 이름 직접 입력·현수막 표기 목록은 자주 쓰지 않으므로 접어 둔다
  const nameEdit = `<details class="more"><summary>${v.name_confirmed ? "업체명 수정" : "직접 입력"}</summary>
      <p><input id="name-input" value="${esc(v.business_name)}" placeholder="정식 상호" style="width:240px">
        <button class="primary small" id="name-save">확정</button>
        ${v.name_confirmed ? '<button class="small" id="name-reset">확정 해제</button>' : ""}</p>
      <p class="hint">현수막에서 읽힌 표기: ${v.name_variants.map((n) => `${esc(n.name)} (${n.count})`).join(" · ") || "없음"}</p>
    </details>`;
  // 이름이 확정되지 않았을 때만 '확인할 일'로 눈에 띄게 보여 준다
  const nameBox = v.name_confirmed ? nameEdit : `<div class="name-box">
      <b>업체명 확인 필요</b> <span class="hint">· 지금 이름은 ${NAME_SOURCE[v.name_source]}</span>
      ${v.store_candidates.length ? v.store_candidates.map((s) => `<div class="store-cand">
          <button class="small" data-store-name="${esc(s.name)}">확정</button> <b>${esc(s.name)}</b>
          <span class="hint">${esc(s.category)} · ${s.distance_m}m · 표기 일치 ${s.support}/${s.of}</span></div>`).join("")
        : '<div class="hint">상가정보에 근처 등록 업소가 없습니다. 맞으면 직접 입력으로 확정하세요.</div>'}
      ${nameEdit}</div>`;
  $("#violator-detail").innerHTML = `
    <h2>${esc(v.business_name || "(미상)")} ${v.name_confirmed ? '<span class="tag">확정</span>' : ""}</h2>
    <dl class="facts">
      <dt>전화번호</dt><dd>${phones(v.phones) || "미확인"}</dd>
      <dt>위반</dt><dd><b>${v.violation.count}회차</b> (적발 ${v.violation.cases}곳) · ${fineTag(v.violation.fine)}</dd>
      ${fineRecords(v.violation)}
      <dt>철거</dt><dd>${openCount ? `대기 ${openCount}곳` : "모두 철거 완료"}${v.cases.length - openCount ? ` · 완료 ${v.cases.length - openCount}곳` : ""}</dd>
      ${v.links.length ? `<dt>QR·웹</dt><dd>${v.links.map(esc).join("<br>")} <span class="hint">(자동으로 열지 않음)</span></dd>` : ""}
    </dl>
    ${nameBox}
    <h3>위반 회차 <span class="hint">같은 주(${WEEKDAYS[v.violation.removal_weekday]}요일 철거 사이)의 적발은 1회차</span></h3>
    <table><tr><th>회차</th><th>정비 대상</th><th>최초 신고</th><th>신고</th><th>상태</th></tr>
      ${v.violation.rounds.flatMap((r) => r.case_ids.map((id, k) => {
        const c = v.cases.find((x) => x.id === id);
        return `<tr>${k === 0 ? `<td rowspan="${r.case_ids.length}"><b>${r.no}회차</b></td>` : ""}
          <td><a href="#" data-goto-case="${c.id}">#${c.id}</a></td><td>${fmt(c.first_reported_at)}</td>
          <td>${c.report_count}건</td><td>${c.status === "closed" ? `<span class="hint">철거 완료</span>` : "철거 대기"}</td></tr>`;
      })).join("")}</table>
    <div class="thumbs">${v.cases.map((c) => `<figure><img src="${img(c.rep_report_id)}" loading="lazy"><figcaption>#${c.id} · ${fmt(c.first_reported_at)}</figcaption></figure>`).join("")}</div>`;
  // 회차표의 정비 대상 번호 -> 정비 대상 탭에서 그 건을 연다 (사진·철거 완료·분리는 거기서)
  $("#violator-detail").querySelectorAll("[data-goto-case]").forEach((a) => a.addEventListener("click", (e) => {
    e.preventDefault(); selectedCase = +a.dataset.gotoCase; showTab("cases");
  }));
  const saveName = async (name) => {
    await api(`/api/violators/${v.id}/name`, { method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ business_name: name }) });
    openViolator(v.id);
    loaders.violators();   // 목록의 업체명도 새로 고친다
  };
  // 과태료 처리 기록 취소 (부과 처리 자체는 위반 주체 목록의 버튼으로 한다)
  $("#violator-detail").querySelectorAll("[data-fine-cancel]").forEach((b) => b.addEventListener("click", async () => {
    if (!confirm("이 과태료 처리 기록을 취소할까요? (기록은 처리 기록 탭에 남습니다)")) return;
    try { await post(`/api/fines/${b.dataset.fineCancel}/cancel`); }
    catch (err) { alert(err.message); return; }
    openViolator(v.id); loaders.violators();
  }));
  $("#name-save").onclick = () => { const n = $("#name-input").value.trim(); if (n) saveName(n); };
  if (v.name_confirmed) $("#name-reset").onclick = () => saveName("");
  $("#violator-detail").querySelectorAll("[data-store-name]").forEach((b) => b.onclick = () => saveName(b.dataset.storeName));
}

// ------------------------------------------------------------------ 정비 대상
// 왼쪽 목록에서 고른 정비 대상의 사진·정보를 오른쪽 패널에 크게 보여 준다 (위반 주체 탭과 같은 배치).
let casesCache = [], selectedCase = null;
loaders.cases = async () => {
  casesCache = await api(`/api/cases?status=${$("#case-filter").value}`);
  $("#case-table").innerHTML = "<tr><th>#</th><th>업체명</th><th>최근 신고</th><th>신고</th><th>상태</th></tr>" +
    // 업체가 정해진 정비 대상의 업체명 = 위반 주체 화면의 이름 (서버 list_cases 가 맞춰 준다)
    casesCache.map((c) => `<tr class="clickable" data-cid="${c.id}"><td>${c.id}</td>
      <td>${c.violator_id ? esc(c.business_name || "-") : '<span class="tag warn">업체 미확인</span>'}</td>
      <td>${fmt(c.last_reported_at)}</td><td>${c.report_count}건</td>
      <td>${c.status === "closed" ? '<span class="hint">철거 완료</span>' : "철거 대기"}</td></tr>`).join("");
  $("#case-table").querySelectorAll("tr[data-cid]").forEach((tr) => tr.addEventListener("click", () => openCase(+tr.dataset.cid)));
  // 처음 열 때는 맨 위 건을 바로 보여 준다 (빈 패널 대신)
  const keep = casesCache.find((c) => c.id === selectedCase) || casesCache[0];
  if (keep) openCase(keep.id);
  else $("#case-detail").innerHTML = '<p class="hint">정비 대상이 없습니다.</p>';
};

async function openCase(cid) {
  selectedCase = cid;
  $("#case-table").querySelectorAll("tr[data-cid]").forEach((tr) => tr.classList.toggle("selected", +tr.dataset.cid === cid));
  const c = casesCache.find((x) => x.id === cid);
  const rs = await api(`/api/cases/${cid}/reports`);
  // 같은 지점(GPS 오차 범위)의 같은 업체 현수막으로 묶인 신고들. 실제로 다른 현수막이면 '분리'로 나눈다.
  $("#case-detail").innerHTML = `
    <h2>정비 대상 #${c.id} ${c.violator_id ? esc(c.business_name || "") : '<span class="tag warn">업체 미확인</span>'}
      ${c.violator_id && !c.name_confirmed ? `<span class="hint">(${NAME_SOURCE[c.name_source]})</span>` : ""}</h2>
    <dl class="facts">
      <dt>위반 주체</dt><dd>${c.violator_id ? `<a href="#" data-goto-violator="${c.violator_id}">#${c.violator_id} 이력 보기</a>` : "확인 대기열에서 업체를 정하세요"}</dd>
      <dt>신고</dt><dd>${c.report_count}건 · ${fmt(c.first_reported_at)}${c.report_count > 1 ? ` ~ ${fmt(c.last_reported_at)}` : ""}</dd>
      <dt>위치</dt><dd>${c.lat.toFixed(5)}, ${c.lon.toFixed(5)}</dd>
      <dt>상태</dt><dd>${c.status === "closed" ? `철거 완료 ${fmt(c.closed_at).slice(0, 10)}`
        : `철거 대기 <button class="small" id="case-close">철거 완료 처리</button>`}</dd>
    </dl>
    <div class="case-photos">${rs.map((r) => `<figure><img src="${img(r.id)}" loading="lazy">
      <figcaption>신고 #${r.id} · ${fmt(r.reported_at)}${r.dup_score != null ? " · 같은 지점 묶음" : ""}
      ${rs.length > 1 ? `<button class="small" data-split="${r.id}">다른 현수막이면 분리</button>` : ""}</figcaption></figure>`).join("")}</div>`;
  $("#case-detail").querySelector("[data-goto-violator]")?.addEventListener("click", (e) => {
    e.preventDefault(); showTab("violators"); openViolator(e.target.dataset.gotoViolator);
  });
  $("#case-close")?.addEventListener("click", async () => {
    if (!confirm(`정비 대상 #${cid} 을(를) 철거 완료로 처리할까요?`)) return;
    try { await post(`/api/cases/${cid}/close`); } catch (err) { alert(err.message); }   // 다른 창에서 이미 처리한 경우 등
    loaders.cases();
  });
  $("#case-detail").querySelectorAll("[data-split]").forEach((b) => b.addEventListener("click", async () => {
    if (!confirm(`신고 #${b.dataset.split} 을(를) 새 정비 대상으로 분리할까요? (업체 연결은 그대로 유지)`)) return;
    try {
      const r = await post(`/api/reports/${b.dataset.split}/split`);
      alert(`새 정비 대상 #${r.case_id} 로 분리했습니다.`);
      loaders.cases();
    } catch (err) { alert(err.message); }
  }));
}
$("#case-filter").addEventListener("change", () => loaders.cases());

// ------------------------------------------------------------------ 처리 기록
// 처리 기록의 작업 코드(DB 값) -> 화면 이름. 모르는 코드는 그대로 보여 준다.
const ACTION = { merge: "업체 병합", name: "업체명", new_violator: "업체 등록", split: "분리", close_case: "철거 완료",
  fine: "과태료 부과", fine_cancel: "과태료 취소", approve: "승인", reject: "반려", settings: "설정 변경",
  relocate: "위치 수정", renumber: "번호 정리", restore: "복원", weekly_removal: "정기 철거" };
loaders.audit = async () => {
  const rows = await api("/api/audit");
  $("#audit-table").innerHTML = "<tr><th>시각</th><th>작업</th><th>내용</th></tr>" +
    rows.map((r) => `<tr><td>${fmt(r.at)}</td><td>${esc(ACTION[r.action] || r.action)}</td><td>${esc(r.detail)}</td></tr>`).join("");
};

// ------------------------------------------------------------------ 설정 (지자체마다 다른 운영 값)
const WEEKDAYS = ["월", "화", "수", "목", "금", "토", "일"];
loaders.settings = async () => renderSettings(await api("/api/settings"));
function renderSettings(items) {
  const input = (s) => s.type === "weekday"
    ? `<select name="${s.key}">${WEEKDAYS.map((d, i) => `<option value="${i}"${i === s.value ? " selected" : ""}>${d}요일</option>`).join("")}</select>`
    : `<input type="number" name="${s.key}" value="${s.value}" min="${s.min}" max="${s.max}" required>`;
  const shown = (s, v) => (s.type === "weekday" ? `${WEEKDAYS[v]}요일` : v);
  $("#settings-form").innerHTML = items.map((s) => `
    <div class="setting">
      <label><b>${esc(s.label)}</b> ${input(s)}
        <span class="hint">기본값 ${shown(s, s.default)}</span></label>
      <p class="hint">${esc(s.help)}</p>
    </div>`).join("") + '<button class="primary" type="submit">저장</button> <span id="settings-msg" class="hint"></span>';
}
$("#settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const values = Object.fromEntries([...new FormData(e.target)].map(([k, v]) => [k, Number(v)]));
  try {
    renderSettings(await api("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(values) }));
    $("#settings-msg").textContent = "저장했습니다. 회차·차수 계산에 바로 반영됩니다.";
  } catch (err) { alert(err.message); }
});

async function start() {
  try {
    const me = await api("/api/me");
    $("#who").textContent = me.display_name || me.username;
    showTab("dashboard");
  } catch { /* 401이면 로그인 화면이 떠 있다 */ }
}
start();
