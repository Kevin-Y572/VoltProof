/* 工作台和独立画板共用的模型设置对话框。 */
(() => {
  "use strict";
  const t = (k, v) => VPI18n.t(k, v);
  const tr = s => VPI18n.tr(s);
  const llmBtn = document.getElementById("llmBtn");
  const llmDialog = document.getElementById("llmDialog");
  if (!llmBtn || !llmDialog) return;
  const llmUrl = document.getElementById("llmUrl");
  const llmKey = document.getElementById("llmKey");
  const llmKeyState = document.getElementById("llmKeyState");
  const llmModel = document.getElementById("llmModel");
  const llmFetchModels = document.getElementById("llmFetchModels");
  const llmMsg = document.getElementById("llmMsg");

  function escapeHtml(s) {
    return String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  }

  async function loadLlmConfig() {
    try {
      const d = await (await fetch("/api/llm/config")).json();
      llmUrl.value = d.base_url || "";
      llmModel.value = d.model || "";
      llmKeyState.textContent = d.has_key ? t("llm.key.set", {mask: d.key_masked}) : t("llm.key.missing");
      llmKey.value = "";
      llmKey.placeholder = d.has_key ? t("llm.key.keepPh") : "sk-…";
    } catch (e) { llmKeyState.textContent = ""; }
  }

  function openLlmDialog() {
    llmMsg.textContent = "";
    loadLlmConfig();
    llmDialog.style.display = "flex";
  }

  window.pickModel = function pickModel(m) { llmModel.value = m; llmModel.focus(); };
  window.openLlmDialog = openLlmDialog;

  llmBtn.addEventListener("click", openLlmDialog);
  document.addEventListener("click", (e) => {
    if (e.target.closest && e.target.closest("[data-open-model]")) openLlmDialog();
  });
  if (new URLSearchParams(location.search).get("open") === "model") openLlmDialog();
  document.getElementById("llmCancelBtn").addEventListener("click", () => { llmDialog.style.display = "none"; });

  llmFetchModels.addEventListener("click", async () => {
    llmMsg.style.color = "var(--dim)";
    llmMsg.textContent = t("llm.fetching");
    try {
      const body = {};
      if (llmUrl.value.trim()) body.base_url = llmUrl.value.trim();
      if (llmKey.value.trim()) body.api_key = llmKey.value.trim();
      const r = await fetch("/api/llm/models", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      const d = await r.json();
      if (!r.ok) throw new Error(tr(d.error) || t("llm.fetchFail"));
      llmMsg.style.color = "var(--ok)";
      llmMsg.innerHTML = escapeHtml(t("llm.fetched", {n: d.models.length})) +
        d.models.map(m => `<span class="mchip" onclick="pickModel('${escapeHtml(m)}')">${escapeHtml(m)}</span>`).join("");
    } catch (e) {
      llmMsg.style.color = "var(--warn)";
      llmMsg.textContent = String(e.message || e) + t("llm.manual");
    }
  });

  document.getElementById("llmSaveBtn").addEventListener("click", async () => {
    llmMsg.style.color = "var(--dim)";
    llmMsg.textContent = t("llm.saving");
    const body = {};
    if (llmUrl.value.trim()) body.base_url = llmUrl.value.trim();
    if (llmKey.value.trim()) body.api_key = llmKey.value.trim();
    if (llmModel.value.trim()) body.model = llmModel.value.trim();
    try {
      const r = await fetch("/api/llm/config", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      const d = await r.json();
      if (!r.ok) throw new Error(tr(d.error) || t("llm.saveFail"));
      llmMsg.style.color = "var(--ok)";
      llmMsg.textContent = t("llm.saved", {model: d.model, url: d.base_url});
      setTimeout(() => { llmDialog.style.display = "none"; }, 600);
    } catch (e) {
      llmMsg.style.color = "var(--warn)";
      llmMsg.textContent = String(e.message || e);
    }
  });
})();
