// 通过 WebView2 远程调试 (CDP) 验证 v3 Tauri 应用（安装版/开发构建均可）：
//   - 页面渲染（本地 OCR 主解析，无内网模型/Qwen 残留）
//   - 真实 Tauri invoke：app_info / rpc ping（3.1.4）/ inspect / infer_mapping / compare
//   - 设置面板「比对与对齐」「软件更新」区（无模型配置/安全模式开关）
//   - 页面截图保存
// 环境变量：
//   VERIFYTOOL_EXE        被测 exe（默认 %LOCALAPPDATA%\Programs\通用核对工具 或 src-tauri/target/release）
//   VERIFYTOOL_SHOT       截图输出路径
import { spawn } from "node:child_process";
import { existsSync, writeFileSync, mkdirSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.dirname(__dirname);
function defaultExe() {
  const local = process.env.LOCALAPPDATA || "";
  const cands = [
    path.join(local, "Programs", "通用核对工具", "verifytool.exe"),
    path.join(local, "Programs", "通用核对工具", "通用核对工具.exe"),
    path.join(ROOT, "src-tauri", "target", "release", "verifytool.exe"),
    path.join(ROOT, "src-tauri", "target", "release", "通用核对工具.exe"),
  ];
  return cands.find((p) => existsSync(p)) || cands[0];
}
const EXE = process.env.VERIFYTOOL_EXE || defaultExe();
const V1 = path.join(path.dirname(ROOT), "课酬支付信息核对");
const XLSX = path.join(V1, "8067课酬支付-吴美贤36290.xlsx");
const SHOT = process.env.VERIFYTOOL_SHOT || path.join(ROOT, "results", "gui_v3_real.png");

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function httpJson(url) {
  const res = await fetch(url);
  return res.json();
}

class CDP {
  constructor(wsUrl) {
    this.ws = new WebSocket(wsUrl);
    this.id = 0;
    this.pending = new Map();
    this.ready = new Promise((resolve, reject) => {
      this.ws.onopen = () => resolve();
      this.ws.onerror = () => reject(new Error("WS error"));
      this.ws.onmessage = (ev) => {
        const msg = JSON.parse(ev.data);
        if (msg.id && this.pending.has(msg.id)) {
          const { resolve, reject } = this.pending.get(msg.id);
          this.pending.delete(msg.id);
          if (msg.error) reject(new Error(JSON.stringify(msg.error)));
          else resolve(msg.result);
        }
      };
    });
  }
  send(method, params = {}) {
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }
  async eval(expression, awaitPromise = true) {
    const r = await this.send("Runtime.evaluate", {
      expression, awaitPromise, returnByValue: true,
    });
    if (r.exceptionDetails) throw new Error("eval exception: " + JSON.stringify(r.exceptionDetails).slice(0, 500));
    return r.result?.value;
  }
  close() { try { this.ws.close(); } catch {} }
}

async function main() {
  if (!existsSync(EXE)) throw new Error(`找不到被测 exe：${EXE}`);
  const env = { ...process.env, WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS: "--remote-debugging-port=9222" };
  const app = spawn(EXE, [], { env, stdio: "ignore" });
  let cdp = null;
  try {
    let target = null;
    for (let i = 0; i < 100 && !target; i++) {
      await sleep(500);
      try {
        const list = await httpJson("http://127.0.0.1:9222/json/list");
        target = list.find((t) => t.type === "page"
          && (String(t.url || "").includes("tauri.localhost") || String(t.url || "").startsWith("http")
              || String(t.title || "").includes("通用核对工具"))) || null;
      } catch {}
    }
    if (!target) throw new Error("WebView2 CDP 未响应");
    console.log("target:", target.url, "|", target.title);
    cdp = new CDP(target.webSocketDebuggerUrl);
    await cdp.ready;
    await cdp.send("Runtime.enable");

    let text = "";
    for (let i = 0; i < 20; i++) {
      await sleep(500);
      text = await cdp.eval("document.body.innerText");
      if (text && text.includes("通用核对工具") && text.includes("步骤 1")) break;
    }
    console.log("render text:", JSON.stringify((text || "").slice(0, 200)));
    const renderOk = !!(text && text.includes("选择文件") && text.includes("本地 OCR 主解析")
      && !text.includes("Qwen") && !text.includes("内网模型") && text.includes("步骤 1"));
    console.log("render ok:", renderOk);

    const info = await cdp.eval("window.__TAURI_INTERNALS__.invoke('app_info', {})");
    console.log("app_info:", JSON.stringify(info));

    const pong = await cdp.eval("window.__TAURI_INTERNALS__.invoke('rpc', {method:'ping', params:{}, timeoutMs: 15000})");
    console.log("rpc ping:", JSON.stringify(pong));

    let insp = null, inf = null, cmp = null;
    if (existsSync(XLSX)) {
      insp = await cdp.eval(`window.__TAURI_INTERNALS__.invoke('rpc', {method:'inspect', params:{path:${JSON.stringify(XLSX)}}, timeoutMs:120000})`);
      console.log("inspect:", JSON.stringify({ row_count: insp?.row_count, columns: (insp?.columns || []).length, source: insp?.source }));

      inf = await cdp.eval(`window.__TAURI_INTERNALS__.invoke('rpc', {method:'infer_mapping', params:{file1:[${JSON.stringify(XLSX)}], file2:[${JSON.stringify(XLSX)}]}, timeoutMs:120000})`);
      console.log("infer_mapping:", JSON.stringify({ file1: inf?.file1, file2: inf?.file2, sources: inf?.sources?.file1 }));

      cmp = await cdp.eval(`window.__TAURI_INTERNALS__.invoke('rpc', {method:'compare', params:{file1:[${JSON.stringify(XLSX)}], file2:[${JSON.stringify(XLSX)}], record_key:['account']}, timeoutMs:180000})`);
      console.log("compare summary:", JSON.stringify(cmp?.summary));
    } else {
      console.log("WARN: 夹具 xlsx 不存在，跳过 inspect/infer/compare 检查");
    }

    const upd = await cdp.eval("window.__TAURI_INTERNALS__.invoke('update_status', {})");
    console.log("update_status:", JSON.stringify({ status: upd?.status, current_version: upd?.current_version, last_checked: upd?.last_checked }));

    // 打开设置，确认「软件更新」区渲染，且无 Qwen/内网模型残留
    await cdp.eval(`(() => { const b = Array.from(document.querySelectorAll('button')).find(x => x.textContent.trim() === '设置'); if (b) b.click(); })()`);
    await sleep(600);
    const setText = await cdp.eval("document.body.innerText");
    const settingsOk = !!(setText && setText.includes("软件更新") && setText.includes("检查更新")
      && setText.includes("自动检查") && !setText.includes("Qwen")
      && !setText.includes("内网模型") && !setText.includes("MinerU"));
    console.log("settings/update section ok:", settingsOk);
    mkdirSync(path.dirname(SHOT), { recursive: true });
    const shot = await cdp.send("Page.captureScreenshot", { format: "png" });
    writeFileSync(SHOT, Buffer.from(shot.data, "base64"));
    console.log("screenshot saved:", SHOT);

    const fixtureOk = !existsSync(XLSX) || (
      insp?.row_count === 32 && (insp?.columns || []).length >= 3 &&
      inf?.file1?.name === "收款户名" && inf?.file2?.amount === "付款金额" &&
      cmp?.summary?.ok === 32 && cmp?.summary?.total === 32 &&
      cmp?.summary?.unmatched === 0 && cmp?.summary?.file2_only === 0
    );
    const ok = renderOk && pong?.pong === true && pong?.version === "3.1.4" &&
      String(info?.version || "") === "3.1.4" &&
      fixtureOk && settingsOk && upd?.current_version === info?.version;
    console.log(ok ? "PASS" : "FAIL");
    return ok ? 0 : 1;
  } finally {
    if (cdp) {
      try { await cdp.eval("window.__TAURI_INTERNALS__.invoke('rpc', {method:'shutdown', params:{}, timeoutMs:5000})"); } catch {}
      cdp.close();
    }
    try { app.kill(); } catch {}
    await sleep(1500);
  }
}

main().then((code) => process.exit(code)).catch((e) => { console.error("ERROR:", e); process.exit(2); });
