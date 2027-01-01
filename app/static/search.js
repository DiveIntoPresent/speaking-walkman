/* Shared local question search. No HTML is interpreted from search text. */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  if (root) root.QuestionSearch = api;
})(typeof window !== "undefined" ? window : globalThis, function () {
  "use strict";
  const fold = value => String(value ?? "").normalize("NFC").toLowerCase();
  const tokens = query => fold(query).trim().split(/\s+/u).filter(Boolean);
  const fields = item => [item.question, ...(item.cues || []), item.answer, item.topic].map(value => String(value ?? ""));
  function matches(item, number, query) {
    const q = fold(query).trim(), exact = q.match(/^#([1-9]\d*)$/u);
    if (exact) return Number(exact[1]) === Number(number);
    const haystack = fold([...fields(item), String(number)].join("\n"));
    return tokens(q).every(word => haystack.includes(word));
  }
  function excerpt(item, query) {
    const words = tokens(query);
    if (!words.length || /^#[1-9]\d*$/u.test(fold(query).trim())) return null;
    const options = [...(item.cues || []).map(text => ({text, field:"提示点"})), {text:item.answer, field:"答案"}];
    for (const candidate of options) {
      const text = String(candidate.text ?? "").normalize("NFC"), folded = fold(text);
      const positions = words.map(word => folded.indexOf(word)).filter(index => index >= 0);
      if (!positions.length) continue;
      const start = Math.max(0, Math.min(...positions) - 45), end = Math.min(text.length, start + 190);
      return {text:(start ? "…" : "") + text.slice(start, end) + (end < text.length ? "…" : ""), field:candidate.field};
    }
    return null;
  }
  function appendHighlight(parent, text, query, documentArg = parent.ownerDocument) {
    const content = String(text ?? "").normalize("NFC"), folded = fold(content);
    const words = /^#[1-9]\d*$/u.test(fold(query).trim()) ? [] : tokens(query);
    const spans = [];
    for (const word of words) {
      let index = 0;
      while ((index = folded.indexOf(word, index)) >= 0) {spans.push([index, index + word.length]); index += Math.max(1, word.length);}
    }
    spans.sort((a, b) => a[0] - b[0] || b[1] - a[1]);
    const merged = [];
    for (const span of spans) {const last = merged[merged.length - 1]; if (last && span[0] <= last[1]) last[1] = Math.max(last[1], span[1]); else merged.push(span.slice());}
    let index = 0;
    const plain = value => {if (!value) return; const el = documentArg.createElement("span"); el.textContent = value; parent.append(el);};
    for (const [start, end] of merged) {plain(content.slice(index, start)); const mark = documentArg.createElement("mark"); mark.textContent = content.slice(start, end); parent.append(mark); index = end;}
    plain(content.slice(index));
    return parent;
  }
  return {matches, excerpt, appendHighlight};
});
