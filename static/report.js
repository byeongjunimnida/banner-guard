// 시민 신고 화면. 로그인 없이 '신고 등록'과 '자기 신고 처리 상태 조회'만 한다.
"use strict";

const $ = (sel) => document.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const STORE_KEY = "bg_receipts";   // 이 기기에서 접수한 번호를 기억해 다시 조회하기 쉽게

// 사진 미리보기. 사진을 고르는(찍는) 순간의 위치로 다시 확인한다.
$("[name=image]").addEventListener("change", (e) => {
  const file = e.target.files[0];
  $("#preview").hidden = !file;
  if (file) { $("#preview").src = URL.createObjectURL(file); locate(); }
});

// ---- 신고 위치 지도
// 위치는 지도의 핀이다. 휴대폰 현재 위치로 자동으로 놓고, 신고자가 지도를 누르거나 핀을 끌어 고칠 수 있다.
// (휴대폰 위치는 실내·고층 건물 사이에서 수십 m 틀리기 쉽고, PC에는 GPS가 없기 때문)
const DAEJEON = [36.3504, 127.3845];
const pickMap = L.map("pick-map").setView(DAEJEON, 12);
L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", { attribution: "© OpenStreetMap" }).addTo(pickMap);
let pin = null;
let pickedByHand = false;   // 신고자가 직접 고른 자리는 휴대폰 위치로 덮어쓰지 않는다

function setPin(lat, lon, status) {
  if (!pin) {
    pin = L.marker([lat, lon], { draggable: true }).addTo(pickMap);
    pin.on("dragend", () => { const p = pin.getLatLng(); pickedByHand = true; setPin(p.lat, p.lng, "지도에서 고른 위치"); });
  }
  pin.setLatLng([lat, lon]);
  $("[name=lat]").value = lat.toFixed(6);
  $("[name=lon]").value = lon.toFixed(6);
  $("#location-status").textContent = status;
}

pickMap.on("click", (e) => {
  pickedByHand = true;
  setPin(e.latlng.lat, e.latlng.lng, "지도에서 고른 위치");
});

// 휴대폰 현재 위치 (브라우저가 허용 여부를 한 번 묻는다)
function locate() {
  return new Promise((resolve) => {
    const noPin = (msg) => { if (!pin) $("#location-status").textContent = msg; resolve(); };
    if (!navigator.geolocation) return noPin("지도를 눌러 광고물 위치를 골라 주세요.");
    navigator.geolocation.getCurrentPosition((pos) => {
      if (!pickedByHand) {
        setPin(pos.coords.latitude, pos.coords.longitude, `현재 위치 (오차 약 ${Math.round(pos.coords.accuracy)}m)`);
        pickMap.setView(pin.getLatLng(), 17);
      }
      resolve();
    }, () => noPin("현재 위치를 알 수 없습니다. 지도를 눌러 광고물 위치를 골라 주세요."),
    { enableHighAccuracy: true, timeout: 10000, maximumAge: 60000 });
  });
}
locate();

function rememberReceipt(code) {
  const list = JSON.parse(localStorage.getItem(STORE_KEY) || "[]").filter((c) => c !== code);
  list.unshift(code);
  localStorage.setItem(STORE_KEY, JSON.stringify(list.slice(0, 10)));
  showMyReceipts();
}

function forgetReceipt(code) {
  const list = JSON.parse(localStorage.getItem(STORE_KEY) || "[]");
  if (!list.includes(code)) return;
  localStorage.setItem(STORE_KEY, JSON.stringify(list.filter((c) => c !== code)));
  showMyReceipts();
}

function showMyReceipts() {
  const list = JSON.parse(localStorage.getItem(STORE_KEY) || "[]");
  $("#my-receipts").innerHTML = list.length
    ? "이 기기에서 접수한 신고: " + list.map((c) => `<a href="#" data-code="${esc(c)}">${esc(c)}</a>`).join(" · ") : "";
  $("#my-receipts").querySelectorAll("a").forEach((a) =>
    a.addEventListener("click", (e) => { e.preventDefault(); lookup(a.dataset.code); }));
}

// 사진 분석은 접수 뒤에 서버가 따로 한다(장당 1분 안팎). 분석 중이면 5초마다 다시 조회해 화면을 갱신한다.
const POLL_MS = 5000, POLL_MAX = 60;     // 최대 5분. 그 뒤에는 사용자가 직접 다시 조회
let pollTimer = null;

function renderStatus(s, tries = 0) {
  clearTimeout(pollTimer);
  $("#status").innerHTML = `
    <p>접수번호 <b>${esc(s.receipt_code)}</b> · 현재 단계: <b>${esc(s.current)}</b></p>
    <ol class="steps">${s.steps.map((st) => `
      <li class="${st.done ? "done" : ""}"><b>${esc(st.step)}</b><div class="hint">${esc(st.detail)}</div></li>`).join("")}
    </ol>`;
  if (s.analyzing && tries < POLL_MAX) pollTimer = setTimeout(() => lookup(s.receipt_code, tries + 1), POLL_MS);
}

async function lookup(code, tries = 0) {
  const res = await fetch(`/api/public/receipts/${encodeURIComponent(code.trim())}`);
  if (!res.ok) {
    clearTimeout(pollTimer);
    $("#status").innerHTML = '<p class="hint">접수번호를 찾을 수 없습니다.</p>';
    if (res.status === 404) forgetReceipt(code.trim());   // 서버에 없는 번호(예: 데이터 초기화)는 기기 목록에서도 뺀다
    return;
  }
  renderStatus(await res.json(), tries);
}

$("#report-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("#submit");
  btn.disabled = true;
  $("#submit-status").textContent = "접수 중…";
  try {
    if (!$("[name=lat]").value) await locate();   // 아직 위치를 못 받았으면 한 번 더 시도
    // 그래도 없으면 서버가 사진의 촬영 위치(GPS)를 찾아 보고, 그것도 없으면 위치를 골라 달라고 답한다
    const res = await fetch("/api/public/reports", { method: "POST", body: new FormData(e.target) });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(body.detail || `${res.status}`);
    $("#submit-status").innerHTML = `접수되었습니다. 접수번호 <b>${esc(body.receipt_code)}</b> 로 처리 상태를 조회할 수 있습니다.`;
    rememberReceipt(body.receipt_code);
    renderStatus(body);
    const keep = [$("[name=lat]").value, $("[name=lon]").value];   // reset()이 숨은 위치 값도 지우므로 다시 넣는다
    e.target.reset();
    [$("[name=lat]").value, $("[name=lon]").value] = keep;
    $("#preview").hidden = true;
    // 접수 완료를 눈에 띄게 알린다 (화면 아래 안내문만으로는 휴대폰에서 놓치기 쉬움)
    alert(`접수되었습니다.\n접수번호: ${body.receipt_code}`);
  } catch (err) {
    $("#submit-status").textContent = "접수하지 못했습니다: " + err.message;
  } finally {
    btn.disabled = false;
  }
});

$("#lookup-form").addEventListener("submit", (e) => { e.preventDefault(); lookup(new FormData(e.target).get("code")); });
showMyReceipts();
