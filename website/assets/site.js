"use strict";
(async () => {
  try {
    const siteRoot = new URL("../../", document.baseURI);
    let data = window.SAM_RELEASE;
    if (!data) {
      const response = await fetch(new URL("release.json", siteRoot));
      if (!response.ok) return;
      data = await response.json();
    }
    const allowedFiles = new Set(["installer", "bankQa", "bankQuestions", "source", "licenses"]);
    const hashes = [];
    for (const [id, file] of Object.entries(data.files || {})) {
      if (!allowedFiles.has(id)) continue;
      const link = document.getElementById(id);
      if (!link || typeof file?.url !== "string" || !/^[a-f0-9]{64}$/.test(file.sha256 || "")) continue;
      let url;
      try { url = new URL(file.url, siteRoot); } catch { continue; }
      // Absolute HTTPS supports R2/custom domains; preview permits same-origin files.
      const relative = !/^[a-z][a-z0-9+.-]*:|^[\\/]/i.test(file.url.trim()) && !file.url.includes("\\");
      const local = relative && url.protocol === siteRoot.protocol && url.origin === siteRoot.origin &&
        ["http:", "file:"].includes(siteRoot.protocol) && url.href.startsWith(siteRoot.href);
      if ((url.protocol !== "https:" && !local) || url.username || url.password) continue;
      link.href = url.href;
      link.download = file.name || "";
      link.classList.remove("disabled");
      link.removeAttribute("aria-disabled");
      if (id === "installer") link.textContent = "下载 Windows 安装包 ↓";
      hashes.push(`${file.name || id}\nSHA-256 ${file.sha256}\n`);
    }
    function setExternalLink(id, rawUrl) {
      const el = document.getElementById(id);
      if (!el || typeof rawUrl !== "string" || !rawUrl.trim()) return false;
      try {
        const u = new URL(rawUrl.trim());
        if (u.protocol !== "https:" || u.username || u.password) return false;
        el.href = u.href;
        el.classList.remove("hidden");
        return true;
      } catch {
        return false;
      }
    }
    setExternalLink("mirrorInstaller", data.mirror_url);
    setExternalLink("supportLink", data.support_url);
    setExternalLink("authorLink", data.author_url);
    setExternalLink("repoLink", data.repository_url);
    if (setExternalLink("bundlesLink", data.bundles_url)) {
      const pending = document.getElementById("bundlesPending");
      if (pending) pending.classList.add("hidden");
    }
    const qrSection = document.getElementById("siteQrSection");
    const qrGrid = document.getElementById("siteQrGrid");
    if (qrSection && qrGrid && Array.isArray(data.tip_qr_codes)) {
      const validQrs = [];
      for (const item of data.tip_qr_codes) {
        if (!item || !["wechat", "alipay"].includes(item.id) || typeof item.url !== "string") continue;
        const raw = item.url.trim();
        if (!/^assets\/support\/(?:wechat|alipay)-tip\.(?:png|jpe?g|webp)$/i.test(raw)) continue;
        let qrUrl;
        try { qrUrl = new URL(raw, siteRoot); } catch { continue; }
        if (qrUrl.protocol !== siteRoot.protocol || qrUrl.origin !== siteRoot.origin || !qrUrl.href.startsWith(siteRoot.href)) continue;
        validQrs.push({id: item.id, label: String(item.label || item.id), href: qrUrl.href});
      }
      if (validQrs.length && typeof document.createElement === "function") {
        qrGrid.replaceChildren?.(...validQrs.map(qr => {
          const card = document.createElement("figure");
          card.className = "site-qr-card";
          const img = document.createElement("img");
          img.src = qr.href;
          img.alt = qr.label;
          img.loading = "lazy";
          const caption = document.createElement("figcaption");
          caption.textContent = qr.label;
          card.append(img, caption);
          return card;
        }));
        qrSection.classList.remove("hidden");
      }
    }
    const isCandidate = /rc/i.test(String(data.version || ""));
    const channelLabel = isCandidate ? "候选版" : "免费开源正式版";
    const previewSuffix = data.preview_only === false ? "" : " · 本地预览";
    const metaEl = document.getElementById("releaseMeta");
    if (metaEl) metaEl.textContent = `${data.version} ${channelLabel} · ${data.date} · 安装包 ${data.installer_size_mib} MiB${previewSuffix}`;
    const footerEl = document.getElementById("siteFooterNote");
    if (footerEl) footerEl.textContent = data.preview_only === false ? `${data.version} · 本机离线工具` : "本地预览 · 尚未上线正式域名";
    const hashEl = document.getElementById("hashes");
    if (hashEl) hashEl.textContent = hashes.join("\n");
    const notesEl = document.getElementById("releaseNotes");
    if (data.notes && notesEl) notesEl.textContent = data.notes;
  } catch { /* Missing or invalid metadata keeps unavailable links disabled. */ }
})();
