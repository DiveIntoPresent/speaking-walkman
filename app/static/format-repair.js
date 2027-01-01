/* Exact source-fragment repair. The source snapshot is never reserialized. */
(function (root, factory) {
  "use strict";
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  if (root && root.document) root.FormatRepair = api;
})(typeof globalThis === "object" ? globalThis : this, function () {
  "use strict";
  function offsets(text) {
    const result = [0], pattern = /\r\n|\r|\n/g;
    let match;
    while ((match = pattern.exec(text))) result.push(match.index + match[0].length);
    return result;
  }
  function sourceRange(text, startLine, endLine) {
    text = String(text);
    const starts = offsets(text), start = Number(startLine), end = Number(endLine);
    if (!Number.isInteger(start) || !Number.isInteger(end) || start < 1 || end < start || end > starts.length) throw new Error("修错片段的行号已经失效，请重新检查格式。");
    return {start: starts[start - 1], end: end < starts.length ? starts[end] : text.length};
  }
  function replaceFragment(snapshot, current, context, replacement) {
    if (snapshot !== current) throw new Error("编辑区内容已修改，此修错结果已过期。请关闭弹窗并重新检查格式。");
    const range = sourceRange(snapshot, context.start_line, context.end_line);
    const fragment = snapshot.slice(range.start, range.end);
    const boundary = fragment.match(/(?:\r\n|\r|\n)$/)?.[0] || "";
    // Contexts identify complete source lines, with or without their final
    // delimiter. Check both representations against the unmodified snapshot.
    if (fragment !== context.text) {
      const candidate = boundary ? fragment.slice(0, -boundary.length) : fragment;
      if (candidate !== context.text) throw new Error("修错片段与原文不一致，请重新检查格式。");
    }
    let edited = String(replacement);
    if (boundary && range.end < snapshot.length && edited) {
      // Whole-fragment paste often omits its final newline. Keep the original
      // boundary to the following source line; coalesce one pasted delimiter
      // instead of creating an extra blank line. Deliberate extra blank lines
      // inside the replacement remain intact. No newline is forced at EOF.
      edited = edited.replace(/(?:\r\n|\r|\n)$/, "") + boundary;
    }
    return snapshot.slice(0, range.start) + edited + snapshot.slice(range.end);
  }
  function create({document, sourceEditor, getSource, onApply, onMessage, confirmDiscard}) {
    const $ = id => document.getElementById(id);
    const dialog = $("repairDialog"), editor = sourceEditor.create($("repairText"), $("repairGutter"), $("repairMirror"));
    let snapshot = "", contexts = [], current = 0, applying = false;
    const node = (tag, cls, text) => {const el = document.createElement(tag); el.className = cls || ""; if (text !== undefined) el.textContent = text; return el;};
    function hasUnsavedChanges() {
      return !!dialog.open && !!contexts[current] && $("repairText").value !== contexts[current].text;
    }
    async function mayDiscard(message) {
      if (!hasUnsavedChanges() || typeof confirmDiscard !== "function") return true;
      return Boolean(await confirmDiscard(message));
    }
    function select(index) {
      current = index; const c = contexts[index]; if (!c) return;
      $("repairHeading").textContent = `修改第 ${c.start_line}${c.end_line === c.start_line ? "" : "–" + c.end_line} 行`;
      $("repairExplanation").textContent = (c.issues || []).map(i => typeof i === "string" ? i : i.message || i.code || "格式需要调整").join("\n");
      $("repairBefore").textContent = c.before || "（文档开头）";
      $("repairAfter").textContent = c.after || "（文档末尾）";
      editor.setStartLine?.(c.start_line); editor.setValue(c.text);
      $("repairStatus").textContent = "仅替换当前片段，其余原文保持原样。";
      [...$("repairList").children].forEach((button, i) => {button.classList.toggle("active", i === index);button.setAttribute("aria-pressed", String(i === index));});
      editor.refresh();
    }
    function open(text, result) {
      contexts = result.repair_contexts || [];
      if (!contexts.length) return false;
      snapshot = text;
      $("repairList").replaceChildren(...contexts.map((c, i) => {
        const button = node("button", "repair-entry", `第 ${c.start_line}${c.end_line === c.start_line ? "" : "–" + c.end_line} 行 · ${(c.issues || []).length || 1} 处提示`);
        button.type = "button";
        button.addEventListener("click", async () => {
          if (i === current) return;
          if (!await mayDiscard("当前片段的修改尚未应用，切换后将放弃这些修改，确定继续吗？")) return;
          select(i);
        });
        return button;
      }));
      select(0); if (!dialog.open) dialog.showModal(); editor.refresh(); return true;
    }
    async function requestClose() {
      if (applying) return;
      if (!await mayDiscard("当前格式修改尚未应用，关闭后将放弃这些修改，确定关闭吗？")) return;
      dialog.close();
    }
    $("applyRepairButton").addEventListener("click", async () => {
      if (applying || !contexts[current]) return;
      applying = true; $("applyRepairButton").disabled = true;
      try {
        const replacement = replaceFragment(snapshot, getSource(), contexts[current], $("repairText").value);
        dialog.close(); await onApply(replacement);
      } catch (error) {$("repairStatus").textContent = error.message; onMessage?.(error.message, "warning");}
      finally {applying = false; $("applyRepairButton").disabled = false;}
    });
    for (const id of ["closeRepairButton", "cancelRepairButton"]) $(id).addEventListener("click", () => { requestClose(); });
    dialog.addEventListener?.("cancel", event => { event.preventDefault(); requestClose(); });
    return {open, close() {dialog.close();}, isOpen() {return !!dialog.open;}, hasUnsavedChanges};
  }
  return {offsets, sourceRange, replaceFragment, create};
});
