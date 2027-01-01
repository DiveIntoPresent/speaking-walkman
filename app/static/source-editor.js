/* Source line numbers for a native, soft-wrapping textarea. No editor dependency. */
(function (root, factory) {
  "use strict";
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  if (root && root.document) root.SourceEditor = api;
})(typeof globalThis === "object" ? globalThis : this, function () {
  "use strict";

  function logicalLines(value) {
    return String(value == null ? "" : value).split(/\r\n|\r|\n/);
  }

  // Offsets refer to the unmodified JS string (UTF-16), as setSelectionRange does.
  // A CRLF is one source newline, but occupies two string positions.
  function lineOffsets(value) {
    const text = String(value == null ? "" : value);
    const offsets = [0];
    const newline = /\r\n|\r|\n/g;
    let match;
    while ((match = newline.exec(text)) !== null) offsets.push(match.index + match[0].length);
    return offsets;
  }

  function create(textarea, gutter, mirror, options = {}) {
    if (!textarea || !gutter || !mirror) throw new TypeError("SourceEditor requires textarea, gutter and mirror elements.");
    const document = textarea.ownerDocument;
    const view = document.defaultView;
    let destroyed = false;
    let frame = null;
    let inputTimer = null;
    let highlightedLine = null;
    let heights = [];
    let tops = [];
    let paddingTop = 0;
    let gutterRows = [];
    let observedContentWidth = null;
    let observedClientWidth = null;
    let startLine = Math.max(1, Math.trunc(Number(options.startLine) || 1));

    const content = document.createElement("div");
    content.className = "source-editor-gutter-content";
    content.style.willChange = "transform";
    gutter.replaceChildren(content);
    gutter.setAttribute("aria-hidden", "true");
    mirror.setAttribute("aria-hidden", "true");
    Object.assign(mirror.style, {
      position: "fixed", left: "-100000px", top: "0", visibility: "hidden",
      pointerEvents: "none", display: "block", height: "auto", minHeight: "0",
      maxHeight: "none", margin: "0", padding: "0", border: "0",
      boxSizing: "content-box", overflow: "visible", contain: "layout style",
    });

    function clearHighlight() {
      if (highlightedLine != null && gutterRows[highlightedLine - 1]) {
        gutterRows[highlightedLine - 1].classList.remove("is-highlighted");
      }
      highlightedLine = null;
    }

    function syncScroll() {
      if (!destroyed) content.style.transform = "translateY(" + (-textarea.scrollTop) + "px)";
    }

    function measure() {
      frame = null;
      if (destroyed) return;
      const style = view.getComputedStyle(textarea);
      const wrapping = textarea.wrap !== "off";
      const numeric = name => Number.parseFloat(style[name]) || 0;
      // clientWidth is integer-rounded; a fractional content width can put a
      // word on a different wrapped line. ResizeObserver supplies the actual
      // content box, including the space already removed for the scrollbar.
      const measuredWidth = observedClientWidth === textarea.clientWidth ? observedContentWidth : null;
      const innerWidth = Math.max(1, measuredWidth == null ?
        textarea.clientWidth - numeric("paddingLeft") - numeric("paddingRight") : measuredWidth);
      const typography = ["fontFamily", "fontSize", "fontWeight", "fontStyle", "fontStretch",
        "fontVariant", "fontKerning", "fontFeatureSettings", "fontVariationSettings",
        "fontOpticalSizing", "lineHeight", "letterSpacing", "wordSpacing", "tabSize",
        "textTransform", "textIndent", "textRendering", "direction"];
      for (const property of typography) mirror.style[property] = style[property];
      mirror.style.width = innerWidth + "px";
      mirror.style.whiteSpace = wrapping ? "pre-wrap" : "pre";
      mirror.style.overflowWrap = wrapping ? (style.overflowWrap === "normal" ? "break-word" : style.overflowWrap) : "normal";
      mirror.style.wordBreak = style.wordBreak;
      mirror.style.hyphens = style.hyphens;

      const sourceLines = logicalLines(textarea.value);
      const measuredRows = sourceLines.map(line => {
        const row = document.createElement("div");
        Object.assign(row.style, {margin: "0", padding: "0", border: "0", minHeight: "0"});
        // Blank and trailing source lines still occupy one textarea line box.
        row.textContent = line || "\u200b";
        return row;
      });
      mirror.replaceChildren(...measuredRows);
      const fallbackHeight = Number.parseFloat(style.lineHeight) || numeric("fontSize") * 1.2 || 20;
      heights = measuredRows.map(row => row.getBoundingClientRect().height || fallbackHeight);
      // Release huge offscreen DOM duplicates immediately after measuring row heights.
      if (measuredRows.length > 500) mirror.replaceChildren();
      tops = [];
      let top = 0;
      for (const height of heights) { tops.push(top); top += height; }
      paddingTop = numeric("paddingTop") + textarea.clientTop;

      content.style.paddingTop = paddingTop + "px";
      content.style.paddingBottom = numeric("paddingBottom") + "px";
      content.style.fontFamily = style.fontFamily;
      content.style.fontSize = style.fontSize;
      content.style.fontWeight = style.fontWeight;
      content.style.fontStyle = style.fontStyle;
      content.style.lineHeight = style.lineHeight;
      content.style.letterSpacing = style.letterSpacing;
      gutterRows = heights.map((height, index) => {
        const row = document.createElement("div");
        row.className = "source-editor-line" + (highlightedLine === index + 1 ? " is-highlighted" : "");
        row.textContent = String(index + startLine);
        row.dataset.line = String(index + startLine);
        row.style.height = height + "px";
        row.style.boxSizing = "border-box";
        row.style.margin = "0";
        row.style.whiteSpace = "nowrap";
        return row;
      });
      content.replaceChildren(...gutterRows);
      syncScroll();
    }

    function refresh() {
      if (!destroyed && frame == null) frame = view.requestAnimationFrame(measure);
    }

    function flush() {
      if (inputTimer != null) { view.clearTimeout(inputTimer); inputTimer = null; }
      if (frame != null) { view.cancelAnimationFrame(frame); frame = null; }
      measure();
    }

    function setValue(value) {
      if (destroyed) return;
      textarea.value = String(value == null ? "" : value);
      clearHighlight();
      refresh();
    }

    function goToLine(value) {
      if (destroyed || !Number.isFinite(Number(value))) return false;
      const sourceLines = logicalLines(textarea.value);
      const line = Math.max(1, Math.min(sourceLines.length, Math.trunc(Number(value))));
      clearHighlight();
      highlightedLine = line;
      flush();
      const start = lineOffsets(textarea.value)[line - 1];
      const end = start + sourceLines[line - 1].length;
      try { textarea.focus({preventScroll: true}); } catch (_) { textarea.focus(); }
      textarea.setSelectionRange(start, end);
      const viewportHeight = textarea.clientHeight;
      const targetTop = paddingTop + tops[line - 1];
      const targetHeight = heights[line - 1];
      // Prefer context above the selected source line, even if it wraps for pages.
      textarea.scrollTop = Math.max(0, targetTop - Math.min(viewportHeight / 3, Math.max(0, viewportHeight - targetHeight) / 2));
      textarea.scrollLeft = 0;
      syncScroll();
      return true;
    }

    function onInput() {
      clearHighlight();
      if (textarea.value.length > 20000 && typeof view.setTimeout === "function") {
        if (inputTimer != null) view.clearTimeout(inputTimer);
        inputTimer = view.setTimeout(() => { inputTimer = null; refresh(); }, 100);
      } else {
        refresh();
      }
    }
    textarea.addEventListener("input", onInput);
    textarea.addEventListener("scroll", syncScroll, {passive: true});
    view.addEventListener("resize", refresh);
    const observer = typeof view.ResizeObserver === "function" ? new view.ResizeObserver(entries => {
      for (const entry of entries) {
        if (entry.target === textarea && entry.contentRect && entry.contentRect.width > 0) {
          observedContentWidth = entry.contentRect.width;
          observedClientWidth = textarea.clientWidth;
        }
      }
      refresh();
    }) : null;
    if (observer) observer.observe(textarea);
    if (document.fonts) {
      document.fonts.ready.then(refresh);
      if (document.fonts.addEventListener) document.fonts.addEventListener("loadingdone", refresh);
    }
    refresh();

    function destroy() {
      if (destroyed) return;
      clearHighlight();
      destroyed = true;
      if (inputTimer != null) view.clearTimeout(inputTimer);
      if (frame != null) view.cancelAnimationFrame(frame);
      if (observer) observer.disconnect();
      textarea.removeEventListener("input", onInput);
      textarea.removeEventListener("scroll", syncScroll);
      view.removeEventListener("resize", refresh);
      if (document.fonts && document.fonts.removeEventListener) document.fonts.removeEventListener("loadingdone", refresh);
      content.remove();
      mirror.replaceChildren();
    }

    function setStartLine(value) {
      startLine = Math.max(1, Math.trunc(Number(value) || 1));
      refresh();
    }

    // goToLine remains relative to this textarea; startLine only changes labels.
    return {refresh, setValue, setStartLine, goToLine, clearHighlight, destroy};
  }

  return {create, logicalLines, lineOffsets};
});
