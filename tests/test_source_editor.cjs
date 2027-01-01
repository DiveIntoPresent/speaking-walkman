"use strict";

// Run with: node --test tests/test_source_editor.cjs
const test = require("node:test");
const assert = require("node:assert/strict");
const editor = require("../app/static/source-editor.js");

test("empty text and trailing empty source lines are retained", () => {
  assert.deepEqual(editor.logicalLines(""), [""]);
  assert.deepEqual(editor.logicalLines("Q: Why?\nA: Yes.\n\n"), ["Q: Why?", "A: Yes.", "", ""]);
  assert.deepEqual(editor.lineOffsets("Q: Why?\nA: Yes.\n\n"), [0, 8, 16, 17]);
});

test("CRLF and CR have one logical line break but accurate original offsets", () => {
  const text = "\ufeffQ: Why?\r\nA: Yes.\r\n\rLast\n";
  const lines = editor.logicalLines(text);
  const offsets = editor.lineOffsets(text);
  assert.deepEqual(lines, ["\ufeffQ: Why?", "A: Yes.", "", "Last", ""]);
  assert.equal(lines.length, offsets.length);
  lines.forEach((line, index) => assert.equal(text.slice(offsets[index], offsets[index] + line.length), line));
});

test("astral Unicode uses UTF-16 positions without modifying the text", () => {
  const text = "Q: \ud83c\udfa7?\nA: Yes.\n";
  assert.deepEqual(editor.lineOffsets(text), [0, 7, 15]);
  assert.deepEqual(editor.logicalLines(text), ["Q: \ud83c\udfa7?", "A: Yes.", ""]);
});

test("thousands of logical lines retain stable offsets", () => {
  const lines = Array.from({length: 3000}, (_, index) => "line " + (index + 1));
  const text = lines.join("\n");
  assert.equal(editor.logicalLines(text).length, 3000);
  const offsets = editor.lineOffsets(text);
  assert.equal(text.slice(offsets[2999]), "line 3000");
});

function environment() {
  let nextFrame = 0;
  const frames = new Map();
  const viewEvents = new Map();
  let resizeCallback = null;
  const style = {fontFamily: "monospace", fontSize: "12px", fontWeight: "400", fontStyle: "normal",
    lineHeight: "20px", paddingTop: "10px", paddingBottom: "10px", paddingLeft: "10px",
    paddingRight: "10px", overflowWrap: "break-word", wordBreak: "normal", hyphens: "manual"};
  const view = {
    getComputedStyle: () => style,
    requestAnimationFrame: callback => { frames.set(++nextFrame, callback); return nextFrame; },
    cancelAnimationFrame: id => frames.delete(id),
    addEventListener: (name, callback) => viewEvents.set(name, callback),
    removeEventListener: (name, callback) => { if (viewEvents.get(name) === callback) viewEvents.delete(name); },
    ResizeObserver: class {
      constructor(callback) { resizeCallback = callback; }
      observe() {}
      disconnect() { resizeCallback = null; }
    },
  };
  const document = {defaultView: view, createElement: () => new Element()};
  class Element {
    constructor() {
      this.ownerDocument = document;
      this.style = {};
      this.children = [];
      this.dataset = {};
      this.attributes = {};
      this.events = new Map();
      this.value = "";
      this.wrap = "soft";
      this.scrollTop = 0;
      this.scrollLeft = 0;
      this.clientWidth = 120;
      this.clientHeight = 100;
      this.clientTop = 1;
      this.textContent = "";
      this.className = "";
      this.classList = {remove: value => { this.className = this.className.split(" ").filter(x => x !== value).join(" "); }};
    }
    replaceChildren(...children) { this.children = children; children.forEach(child => {child.parent = this;}); }
    setAttribute(name, value) { this.attributes[name] = value; }
    addEventListener(name, callback) { this.events.set(name, callback); }
    removeEventListener(name, callback) { if (this.events.get(name) === callback) this.events.delete(name); }
    getBoundingClientRect() {
      // Model a font with ten px per character to exercise wrapped source lines.
      const width = Number.parseFloat(this.parent.style.width) || 100;
      return {height: 20 * Math.max(1, Math.ceil(this.textContent.length * 10 / width))};
    }
    focus() { this.focused = true; }
    setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end; }
    remove() { if (this.parent) this.parent.children = this.parent.children.filter(x => x !== this); }
  }
  const flush = () => {
    const pending = [...frames.values()];
    frames.clear();
    pending.forEach(callback => callback());
  };
  const textarea = new Element(), gutter = new Element(), mirror = new Element();
  return {textarea, gutter, mirror, flush, frames, viewEvents,
    notifyResize: width => resizeCallback([{target: textarea, contentRect: {width}}])};
}

test("wrapped source lines have one gutter number and the measured row height", () => {
  const env = environment();
  env.textarea.value = "123456789012345678901\nshort\n";
  const instance = editor.create(env.textarea, env.gutter, env.mirror);
  env.flush();
  const rows = env.gutter.children[0].children;
  assert.deepEqual(rows.map(row => row.textContent), ["1", "2", "3"]);
  assert.deepEqual(rows.map(row => row.style.height), ["60px", "20px", "20px"]);
  assert.equal(env.textarea.value, "123456789012345678901\nshort\n");
  assert.equal(env.gutter.children[0].style.paddingTop, "11px");
  instance.destroy();
});

test("fractional ResizeObserver content width avoids clientWidth rounding", () => {
  const env = environment();
  env.textarea.value = "1234567890";
  const instance = editor.create(env.textarea, env.gutter, env.mirror);
  env.notifyResize(99.6);
  env.flush();
  assert.equal(env.mirror.style.width, "99.6px");
  assert.equal(env.gutter.children[0].children[0].style.height, "40px");
  // Ignore a stale observation until an actual resize entry arrives.
  env.textarea.clientWidth = 150;
  instance.refresh();
  env.flush();
  assert.equal(env.mirror.style.width, "130px");
  instance.destroy();
});

test("error navigation selects an original line, clamps stale lines, and synchronizes scrolling", () => {
  const env = environment();
  env.textarea.value = "long ".repeat(20) + "\nA: Yes.\n";
  const instance = editor.create(env.textarea, env.gutter, env.mirror);
  assert.equal(instance.goToLine(2), true);
  assert.equal(env.textarea.value.slice(env.textarea.selectionStart, env.textarea.selectionEnd), "A: Yes.");
  assert.match(env.gutter.children[0].children[1].className, /is-highlighted/);
  assert.equal(env.gutter.children[0].style.transform, "translateY(" + (-env.textarea.scrollTop) + "px)");
  assert.equal(instance.goToLine(9999), true);
  assert.equal(env.textarea.selectionStart, env.textarea.value.length);
  assert.equal(instance.goToLine("not-a-line"), false);
  instance.destroy();
});

test("programmatic replacement and typing clear stale highlights; refreshes are throttled", () => {
  const env = environment();
  const instance = editor.create(env.textarea, env.gutter, env.mirror);
  instance.setValue("Q: <script>\nA: Safe text.");
  instance.refresh();
  instance.refresh();
  assert.equal(env.frames.size, 1);
  instance.goToLine(2);
  env.textarea.events.get("input")();
  env.flush();
  assert.ok(env.gutter.children[0].children.every(row => !row.className.includes("is-highlighted")));
  assert.equal(env.mirror.children[0].textContent, "Q: <script>");
  instance.setValue("");
  env.flush();
  assert.equal(env.gutter.children[0].children.length, 1);
  instance.destroy();
});

test("destroy disconnects events and scheduled refreshes without modifying source text", () => {
  const env = environment();
  env.textarea.value = "Q: Why?\nA: Yes.";
  const instance = editor.create(env.textarea, env.gutter, env.mirror);
  instance.destroy();
  env.flush();
  assert.equal(env.frames.size, 0);
  assert.equal(env.viewEvents.size, 0);
  assert.equal(env.textarea.events.size, 0);
  assert.equal(instance.goToLine(1), false);
  assert.equal(env.textarea.value, "Q: Why?\nA: Yes.");
});

test("fragment gutters display global original lines without changing local navigation or copied text", () => {
  const env = environment();
  env.textarea.value = "Q: Why?\nA: Yes.\n";
  const instance = editor.create(env.textarea, env.gutter, env.mirror, {startLine: 138});
  env.flush();
  assert.deepEqual(env.gutter.children[0].children.map(row => row.textContent), ["138", "139", "140"]);
  instance.goToLine(2);
  assert.equal(env.textarea.value.slice(env.textarea.selectionStart, env.textarea.selectionEnd), "A: Yes.");
  instance.setStartLine(501);
  env.flush();
  assert.deepEqual(env.gutter.children[0].children.map(row => row.dataset.line), ["501", "502", "503"]);
  assert.equal(env.textarea.value, "Q: Why?\nA: Yes.\n");
  instance.destroy();
});
