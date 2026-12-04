"use strict";
const el = id => document.getElementById(id);
const cameraList = el("camera");
const screen = el("screen");
const modeSelector = el("stream-mode");
const pathPattern = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
const mediaPattern = /^\/media\/[A-Za-z0-9][A-Za-z0-9_-]{0,63}\/whep$/;
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const finePointer = matchMedia("(hover: hover) and (pointer: fine)");
let config, accessToken = "", loginUntil = 0, live = null, peer = null, resource = null;
let expiryTimer, loginTimer, monitor, clock, starting = false, generation = 0, renewable = false;
let authGeneration = 0, refreshPending = null, loggingOut = false;
let cameraModes = new Map();
const status = text => { el("status").textContent = text; };
function overlay(text) {
  const message = el("overlay-message");
  if (message.textContent === text && el("overlay").hidden === !text) return;
  message.textContent = text;
  el("overlay").hidden = !text;
  if (text && !reducedMotion.matches) {
    message.getAnimations().forEach(animation => animation.cancel());
    message.animate([{ opacity: .48 }, { opacity: 1 }], { duration: 180, easing: "ease-out" });
  }
}
function selectedCamera() { return cameraList.querySelector("input:checked"); }
function streamState(state, text) {
  el("stream-state").dataset.state = state;
  el("stream-state").textContent = text;
  el("start").disabled = !canStart();
}
function canStart(replacing = false) {
  return Boolean(accessToken && Date.now() < loginUntil && selectedCamera() && !starting && !loggingOut &&
    (replacing || !live || el("stream-state").dataset.state === "error"));
}
function cameraChanged() {
  const title = el("camera-title");
  title.textContent = selectedCamera()?.labels[0].querySelector(".camera-name").textContent || "실시간 영상";
  modeSelector.querySelector('[value="motion"]').checked = true;
  modeSelector.hidden = !cameraModes.has(selectedCamera()?.value);
  el("start").disabled = !canStart();
}
function emptyCameraList(message) {
  const empty = document.createElement("p");
  empty.className = "camera-empty";
  empty.textContent = message;
  cameraModes.clear();
  cameraList.replaceChildren(empty);
  cameraList.disabled = true;
  cameraChanged();
}
function updateSessionTime() {
  if (!live) { el("session-time").textContent = ""; return; }
  const seconds = Math.max(0, Math.ceil((Date.parse(live.expiresAt) - Date.now()) / 1000));
  el("session-time").textContent = `남은 시간 ${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}
const base64url = bytes => btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
async function request(url, options = {}) {
  const response = await fetch(url, { ...options, signal: AbortSignal.timeout(15000), cache: "no-store", redirect: "error" });
  if (!response.ok) throw new Error(`요청을 처리하지 못했습니다 (${response.status}).`);
  return response;
}
async function api(path, body) {
  if (accessToken && Date.now() >= loginUntil) await renewLogin();
  if (!accessToken || Date.now() >= loginUntil) throw new Error("로그인이 만료되었습니다. 다시 로그인하세요.");
  const headers = { Authorization: `Bearer ${accessToken}` };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const url = path === "/camera-modes" ? path : `${config.apiUrl}${path}`;
  return (await request(url, { method: body === undefined ? "GET" : "POST", headers, body: body === undefined ? undefined : JSON.stringify(body) })).json();
}
async function login() {
  const verifier = base64url(crypto.getRandomValues(new Uint8Array(32)));
  const state = base64url(crypto.getRandomValues(new Uint8Array(32)));
  const challenge = base64url(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier))));
  sessionStorage.setItem("dsc.live.pkce", JSON.stringify({ verifier, state, created: Date.now() }));
  const url = new URL("/oauth2/authorize", config.oauthOrigin);
  url.search = new URLSearchParams({ client_id: config.clientId, redirect_uri: config.redirectUri, response_type: "code", scope: "openid dsc/live.read", state, code_challenge: challenge, code_challenge_method: "S256" });
  location.assign(url);
}
function applyLogin(data) {
  if (data.token_type?.toLowerCase() !== "bearer" || !data.access_token ||
      !Number.isFinite(data.expires_in) || data.expires_in <= 0) {
    throw new Error("로그인 응답이 올바르지 않습니다.");
  }
  accessToken = data.access_token;
  loginUntil = Date.now() + data.expires_in * 1000;
  renewable = data.renewable;
  el("login").hidden = true;
  el("logout").hidden = false;
  if (renewable) scheduleRenewal(Math.max(1000, data.expires_in * 1000 - 60000));
  else { clearTimeout(loginTimer); loginTimer = setTimeout(clearLogin, data.expires_in * 1000); }
}
function scheduleRenewal(delay) {
  clearTimeout(loginTimer);
  loginTimer = setTimeout(() => renewLogin().catch(() => {
    if (Date.now() < loginUntil) scheduleRenewal(10000);
    else clearLogin();
  }), delay);
}
function clearLogin() {
  clearTimeout(loginTimer);
  accessToken = ""; loginUntil = 0; renewable = false;
  void stop();
  el("login").hidden = false; el("logout").hidden = true;
  emptyCameraList("로그인 후 카메라가 표시됩니다.");
  overlay("로그인 후 실시간으로 시청할 수 있습니다.");
  status("로그인이 만료되었습니다. 다시 로그인하세요.");
}
function renewLogin() {
  if (loggingOut) return Promise.resolve(false);
  if (refreshPending) return refreshPending;
  const current = authGeneration;
  refreshPending = (async () => {
    const response = await fetch("/auth/refresh", {
      method: "POST", signal: AbortSignal.timeout(15000), cache: "no-store"
    });
    if (current !== authGeneration) return false;
    if (response.status === 401) {
      if (accessToken) clearLogin();
      return false;
    }
    if (!response.ok) throw new Error("로그인 자동 갱신에 실패했습니다. 잠시 후 다시 시도하세요.");
    const data = await response.json();
    if (current !== authGeneration) return false;
    applyLogin(data);
    return true;
  })().finally(() => { refreshPending = null; });
  return refreshPending;
}
async function finishLogin() {
  const params = new URLSearchParams(location.search);
  if (!params.has("code") && !params.has("error")) {
    if (await renewLogin()) await loadCameras();
    return;
  }
  const saved = JSON.parse(sessionStorage.getItem("dsc.live.pkce") || "null");
  sessionStorage.removeItem("dsc.live.pkce");
  history.replaceState({}, "", "/");
  if (!saved || saved.state !== params.get("state") || Date.now() - saved.created > 600000 ||
      params.has("error")) throw new Error("로그인 확인에 실패했습니다. 다시 로그인하세요.");
  const response = await request("/auth/exchange", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ code: params.get("code"), verifier: saved.verifier })
  });
  applyLogin(await response.json());
  await loadCameras();
}
async function loadCameras() {
  const { items } = await api(config.cameraModesEnabled ? "/camera-modes" : "/live/cameras");
  if (!items.length) {
    emptyCameraList("시청 권한이 있는 카메라가 없습니다.");
    overlay("선택할 수 있는 카메라가 없습니다.");
    status("");
    return;
  }
  cameraModes = new Map(items.filter(({ modes }) => modes && pathPattern.test(modes.default_path) &&
    pathPattern.test(modes.quality_path)).map(({ assetId, modes }) => [assetId, modes]));
  const choices = items.map((camera, index) => {
    const label = document.createElement("label");
    label.className = "camera-choice";
    const input = document.createElement("input");
    input.type = "radio";
    input.name = "live-camera";
    input.value = camera.assetId;
    input.checked = index === 0;
    const icon = document.createElement("span");
    icon.className = "camera-icon";
    icon.setAttribute("aria-hidden", "true");
    const copy = document.createElement("span");
    copy.className = "camera-copy";
    const name = document.createElement("span");
    name.className = "camera-name";
    name.textContent = camera.displayName;
    const site = document.createElement("span");
    site.className = "camera-site";
    site.textContent = camera.siteId;
    copy.append(name, site);
    label.append(input, icon, copy);
    return label;
  });
  cameraList.replaceChildren(...choices);
  cameraList.disabled = false;
  cameraChanged();
  overlay("아래의 실시간 보기를 눌러 연결하세요.");
  status("");
}
async function stop() {
  generation += 1;
  clearTimeout(expiryTimer); clearInterval(monitor); clearInterval(clock);
  const prior = live, priorResource = resource;
  live = null; resource = null;
  if (peer) { peer.onconnectionstatechange = null; peer.close(); peer = null; }
  el("video").srcObject = null; overlay("시청 중인 영상이 없습니다.");
  el("stop").disabled = true; el("fullscreen").disabled = true;
  cameraList.disabled = !accessToken || !selectedCamera() || starting;
  streamState("idle", "대기"); updateSessionTime();
  await Promise.allSettled([
    document.fullscreenElement === screen && document.exitFullscreen(),
    priorResource && request(priorResource, { method: "DELETE", headers: { Authorization: `Bearer ${prior.sessionToken}` } }),
    prior && api(`/live/sessions/${prior.sessionId}/stop`, {})
  ]);
}
async function start(replacing = false) {
  if (!canStart(replacing)) return;
  const cameraId = selectedCamera().value;
  const modes = cameraModes.get(cameraId);
  const useQuality = modes && modeSelector.querySelector('[value="quality"]').checked;
  starting = true; el("start").disabled = true;
  modeSelector.disabled = true;
  await stop();
  const ownGeneration = generation;
  try {
    status(""); overlay("현장 카메라에 연결하고 있습니다…"); streamState("connecting", "연결 중");
    live = await api(`/live/cameras/${encodeURIComponent(cameraId)}/sessions`, {});
    const endpoint = new URL(live.whepUrl);
    if (!config.gatewayOrigins.includes(endpoint.origin) || !mediaPattern.test(endpoint.pathname) || endpoint.search || endpoint.hash || endpoint.username || endpoint.password) throw new Error("등록되지 않은 영상 주소입니다.");
    if (useQuality) {
      if (endpoint.origin !== location.origin || endpoint.pathname !== `/media/${modes.default_path}/whep`) {
        throw new Error("이 카메라의 화질 우선 영상을 열 수 없습니다.");
      }
      endpoint.pathname = `/media/${modes.quality_path}/whep`;
    }
    const connection = new RTCPeerConnection({ iceServers: [] }); peer = connection;
    connection.addTransceiver("video", { direction: "recvonly" });
    connection.ontrack = event => { el("video").srcObject = event.streams[0] || new MediaStream([event.track]); };
    connection.onconnectionstatechange = () => {
      if (peer !== connection) return;
      if (connection.connectionState === "connected") {
        overlay(""); streamState("live", "실시간"); status("");
        el("fullscreen").disabled = !document.fullscreenEnabled;
      }
      if (["failed", "disconnected", "closed"].includes(connection.connectionState)) { overlay("현장 연결이 끊겼습니다."); streamState("error", "연결 끊김"); status("연결이 끊겼습니다. 실시간 보기를 눌러 다시 연결하세요."); }
    };
    await connection.setLocalDescription(await connection.createOffer());
    await new Promise((resolve, reject) => {
      if (connection.iceGatheringState === "complete") return resolve();
      const timeout = setTimeout(() => reject(new Error("영상 연결 준비 시간이 초과되었습니다.")), 10000);
      connection.onicegatheringstatechange = () => { if (connection.iceGatheringState === "complete") { clearTimeout(timeout); resolve(); } };
    });
    const response = await request(endpoint.href, { method: "POST", headers: { Authorization: `Bearer ${live.sessionToken}`, "Content-Type": "application/sdp" }, body: connection.localDescription.sdp });
    const locationHeader = response.headers.get("Location");
    if (!locationHeader) throw new Error("영상 세션 주소가 없습니다.");
    const locationUrl = new URL(locationHeader, endpoint);
    if (locationUrl.origin !== endpoint.origin || !locationUrl.pathname.startsWith(`${endpoint.pathname}/`) || locationUrl.search || locationUrl.hash) throw new Error("영상 세션 주소가 올바르지 않습니다.");
    resource = locationUrl.href;
    await connection.setRemoteDescription({ type: "answer", sdp: await response.text() });
    if (generation !== ownGeneration) throw new Error("시청 요청이 취소되었습니다.");
    expiryTimer = setTimeout(() => { stop().then(() => status("시청 연결이 만료되었습니다. 다시 보기를 누르세요.")); }, Math.max(0, Date.parse(live.expiresAt) - Date.now()));
    updateSessionTime(); clock = setInterval(updateSessionTime, 1000);
    let lastFrames = -1, stalled = 0;
    monitor = setInterval(async () => {
      if (peer !== connection) return;
      let stats;
      try { stats = await connection.getStats(); } catch { return; }
      if (peer !== connection) return;
      for (const report of stats.values()) if (report.type === "inbound-rtp" && report.kind === "video") {
        stalled = report.framesDecoded === lastFrames ? stalled + 1 : 0; lastFrames = report.framesDecoded;
        if (stalled >= 2) { overlay("영상 수신이 멈췄습니다."); streamState("error", "수신 중단"); status("영상 수신이 멈췄습니다. 현장 연결을 확인하고 다시 연결하세요."); }
        else if (connection.connectionState === "connected") {
          overlay("");
          if (el("stream-state").dataset.state === "error") {
            streamState("live", "실시간"); status("");
          }
        }
      }
    }, 3000);
    el("stop").disabled = false;
  } catch (error) {
    await stop(); streamState("error", "연결 실패"); overlay("영상을 열 수 없습니다.");
    status(`${error.message} 현장 CCTV 전원·유선 연결과 VPN을 확인한 뒤 다시 시도하세요.`);
  } finally {
    starting = false;
    modeSelector.disabled = false;
    cameraList.disabled = !accessToken || !selectedCamera() || Boolean(live);
    el("start").disabled = !canStart();
  }
}
el("login").onclick = () => login().catch(() => status("로그인을 시작할 수 없습니다."));
el("start").onclick = () => start();
cameraList.onchange = cameraChanged;
modeSelector.onchange = () => { if (live) void start(true); };
el("fullscreen").onclick = async () => {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else await screen.requestFullscreen();
  } catch { status("전체 화면으로 전환할 수 없습니다."); }
};
document.addEventListener("fullscreenchange", () => {
  const label = document.fullscreenElement === screen ? "전체 화면 종료" : "전체 화면";
  el("fullscreen").ariaLabel = label;
  el("fullscreen").title = label;
});
el("stop").onclick = () => stop().then(() => status("시청을 종료했습니다."));
el("logout").onclick = async () => {
  authGeneration += 1; loggingOut = true;
  el("logout").disabled = true; clearTimeout(loginTimer);
  try {
    await stop();
    await request("/auth/logout", { method: "POST" });
    clearLogin();
    const url = new URL("/logout", config.oauthOrigin);
    url.search = new URLSearchParams({ client_id: config.clientId, logout_uri: config.redirectUri });
    location.assign(url);
  } catch {
    loggingOut = false; el("logout").disabled = false;
    status("로그아웃 요청에 실패했습니다. 다시 시도하세요.");
    if (accessToken && renewable) scheduleRenewal(10000);
  }
};
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && renewable && accessToken && loginUntil - Date.now() <= 60000) {
    scheduleRenewal(0);
  }
});
window.addEventListener("pagehide", () => { if (peer) peer.close(); });
const viewfinder = screen.querySelector(".viewfinder");
let pointerFrame = 0;
function resetViewfinder() {
  cancelAnimationFrame(pointerFrame);
  pointerFrame = 0;
  viewfinder.style.removeProperty("--pointer-x");
  viewfinder.style.removeProperty("--pointer-y");
}
screen.addEventListener("pointermove", event => {
  if (pointerFrame || event.pointerType !== "mouse" || !finePointer.matches ||
      reducedMotion.matches || el("overlay").hidden) return;
  pointerFrame = requestAnimationFrame(() => {
    pointerFrame = 0;
    const bounds = screen.getBoundingClientRect();
    const x = ((event.clientX - bounds.left) / bounds.width - .5) * 14;
    const y = ((event.clientY - bounds.top) / bounds.height - .5) * 14;
    viewfinder.style.setProperty("--pointer-x", `${x}px`);
    viewfinder.style.setProperty("--pointer-y", `${y}px`);
  });
});
screen.addEventListener("pointerleave", resetViewfinder);
reducedMotion.addEventListener("change", resetViewfinder);
finePointer.addEventListener("change", resetViewfinder);
(async () => { try { config = await (await request("/config.json")).json(); el("login").disabled = false; await finishLogin(); } catch (error) { status(error.message); } })();
