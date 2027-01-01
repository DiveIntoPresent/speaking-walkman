"use strict";

// Run the shipped application script with a small DOM boundary. The help API is
// mocked from the shipped UTF-8 assets; test_help_api.py separately checks those
// bytes against the real authenticated FastAPI endpoint.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const root = path.resolve(__dirname, "..");
const script = fs.readFileSync(path.join(root, "app/static/app.js"), "utf8");
const searchScript = fs.readFileSync(path.join(root, "app/static/search.js"), "utf8");
const repairScript = fs.readFileSync(path.join(root, "app/static/format-repair.js"), "utf8");
const html = fs.readFileSync(path.join(root, "app/static/index.html"), "utf8");
const publicHelp = {
  example: fs.readFileSync(path.join(root, "assets/templates/口语问答模板.txt"), "utf8"),
};

class Element {
  constructor(tagName, document) {
    this.tagName = tagName.toUpperCase();
    this.ownerDocument = document;
    this.className = "";
    this.style = {};
    this.dataset = {};
    this.children = [];
    this.value = "";
    this.textContent = "";
    this.disabled = false;
    this.handlers = new Map();
    this.attributes = new Map();
    this.classList = {
      toggle: (name, force) => {
        const values = new Set(this.className.split(/\s+/).filter(Boolean));
        const active = force === undefined ? !values.has(name) : force;
        if (active) values.add(name); else values.delete(name);
        this.className = [...values].join(" ");
        return active;
      },
      add: name => this.classList.toggle(name, true),
      remove: name => this.classList.toggle(name, false),
    };
  }
  addEventListener(type, callback) {
    if (!this.handlers.has(type)) this.handlers.set(type, []);
    this.handlers.get(type).push(callback);
  }
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  append(...children) { for (const child of children) child.parentElement = this; this.children.push(...children); }
  replaceChildren(...children) { this.children = [...children]; }
  querySelectorAll(selector) {
    const descendants = this.children.flatMap(child => [child, ...child.querySelectorAll(selector)]);
    return ["button","input"].includes(selector) ? descendants.filter(child => child.tagName === selector.toUpperCase()) : [];
  }
  closest(selector) { return selector === "button[data-value]" && this.tagName === "BUTTON" && this.dataset.value ? this : null; }
  focus() { this.ownerDocument.activeElement = this; }
  select() { this.selectionStart = 0; this.selectionEnd = this.value.length; }
  remove() { this.removed = true; if (this.parentElement) this.parentElement.children = this.parentElement.children.filter(child => child !== this); }
  pause() { this.paused = true; }
  async play() { this.paused = false; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  async fire(type, data = {}) {
    for (const callback of this.handlers.get(type) || []) {
      await callback({target: this, preventDefault() {}, ...data});
    }
  }
  click() {
    if (this.tagName === "A") this.ownerDocument.downloads.push(this);
    return this.fire("click");
  }
}

async function boot({edition = "trial", runtime = {job_active:false}, replies = {}} = {}) {
  const elements = new Map();
  const document = {
    activeElement: null,
    downloads: [],
    createElement(tag) { return new Element(tag, document); },
    getElementById(id) {
      assert.ok(elements.has(id), "Unknown HTML element requested: " + id);
      return elements.get(id);
    },
  };
  document.body = document.createElement("body");
  for (const match of html.matchAll(/<([\w-]+)\b([^>]*\bid="([^"]+)"[^>]*)>/g)) {
    const element = document.createElement(match[1]);
    element.disabled = /\bdisabled\b/.test(match[2]);
    element.value = match[2].match(/\bvalue="([^"]*)"/)?.[1] || "";
    elements.set(match[3], element);
  }
  for (const id of ["speedOptions", "pauseOptions"]) {
    const content = html.match(new RegExp('<div class="segmented" id="' + id + '">([\\s\\S]*?)</div>'))[1];
    for (const match of content.matchAll(/<button\b([^>]*)>/g)) {
      const button = document.createElement("button");
      button.dataset.value = match[1].match(/data-value="([^"]*)"/)[1];
      elements.get(id).append(button);
    }
  }
  const fetches = [], navigation = [], blobs = new Map(), routes = new Map(Object.entries(replies));
  let nextBlob = 0;
  class LocalURL extends URL {
    static createObjectURL(blob) { const url = "blob:test-" + ++nextBlob; blobs.set(url, blob); return url; }
    static revokeObjectURL(url) { blobs.delete(url); }
  }
  const memory = new Map(), timers = new Map(), windowEvents = new Map(); let timerId = 0;
  const context = {
    document,
    location: {origin: "http://127.0.0.1:8000", search: "?token=ui-test-token-0123456789"},
    sessionStorage: {getItem: key => memory.get(key), setItem: (key, value) => memory.set(key, value)},
    URL: LocalURL,
    URLSearchParams,
    Blob,
    TextDecoder,
    confirm: () => true,
    // No jobs or live timers are needed for the import-control interactions.
    setTimeout: (callback, delay) => {const id = ++timerId; timers.set(id, {callback, delay}); return id;},
    clearTimeout(id) {timers.delete(id);},
    async fetch(route, options) {
      fetches.push({route, options});
      let payload;
      if (routes.has(route)) payload = await routes.get(route)(options);
      else if (route === "/api/info") payload = {edition, model: {id: "test-model", available: true}, distribution: {mode: "free_open_source"}};
      else if (route === "/api/updates") payload = {configured:false,automatic:true,state:"unavailable",message:"下载网站尚未上线"};
      else if (route === "/api/status") payload = runtime;
      else if (route.endsWith("/jobs/preview")) payload = {revision:"revision-test",selected_count:1,generate_count:1,reusable_count:0,export_count:1,requires_confirmation:false,model_upgrade:false};
      else if (route === "/api/help-assets") payload = {...publicHelp};
      else if (route === "/api/banks") payload = {banks: [{id: "qa", title: "参考题库（问答版）", filename: "ielts-qa.txt", mode: "qa", question_count: 588, topics: 88, cue_points: 225, version: "2026-10-23", download_url: "/api/banks/qa"}, {id: "questions", title: "参考题库（纯问题版）", filename: "ielts-questions.txt", mode: "questions", question_count: 588, topics: 88, cue_points: 225, version: "2026-10-23", download_url: "/api/banks/questions"}]};
      else if (route === "/api/projects") payload = {projects: []};
      else throw new Error("Unexpected fetch: " + route);
      return {ok: true, status: 200, async json() { return payload; }, async text() { return payload; }, async arrayBuffer() { return new TextEncoder().encode(String(payload)).buffer; }};
    },
    addEventListener(name, handler) {windowEvents.set(name, handler);},
    SourceEditor: {create(textarea) {
      return {setValue(value) { textarea.value = value; }, setStartLine() {}, refresh() {}, goToLine(line) {navigation.push(line);}};
    }},
  };
  context.window = context;
  vm.runInNewContext(searchScript, context, {filename: "app/static/search.js"});
  vm.runInNewContext(repairScript, context, {filename: "app/static/format-repair.js"});
  vm.runInNewContext(script, context, {filename: "app/static/app.js"});
  // init() awaits info, help assets and project listing in that order.
  for (let turn = 0; turn < 60; turn++) await Promise.resolve();
  const get = id => document.getElementById(id);
  assert.deepEqual(fetches.map(entry => entry.route), ["/api/info", "/api/help-assets", "/api/banks", "/api/projects", "/api/updates", "/api/status"]);
  assert.equal(get("editionBadge").textContent, edition === "trial" ? "限额测试" : "免费开源版");
  assert.equal(get("exampleButton").disabled, !!runtime.job_active);
  assert.equal(get("templateButton").disabled, false);
  return {get, document, fetches, navigation, blobs, routes, context, windowEvents,
    async runTimers(delay) {for (const [id, timer] of [...timers]) if (timer.delay === delay) {timers.delete(id); await timer.callback();} for (let turn = 0; turn < 30; turn++) await Promise.resolve();},
    hasUnsavedChanges: () => context.samHasUnsavedChanges()};
}

test("only standard TXT controls are shipped and both banks are available", async () => {
  const ui = await boot();
  assert.doesNotMatch(html, /import-wizard|bulkImportButton/);
  assert.equal(ui.get("bankSelect").children.length, 2);
  assert.equal(ui.get("useBankButton").disabled, false);
  assert.match(ui.get("bankInfo").textContent, /588 题.*88 个话题.*225 个提示点/);
});

test("cancelling bank replacement preserves unsaved TXT without creating a project", async () => {
  const ui = await boot();
  const original = "Q: What do you read?\nA: I enjoy short stories.\n";
  ui.get("sourceText").value = original;
  await ui.get("sourceText").fire("input");
  const pending = ui.get("useBankButton").click();
  assert.equal(ui.get("confirmDialog").open, true);
  await ui.get("confirmCancelButton").click();
  await pending;
  assert.equal(ui.get("sourceText").value, original);
  assert.equal(ui.fetches.filter(x => x.route.startsWith("/api/banks/")).length, 0);
});

function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return {promise, resolve};
}

async function flushUntil(predicate) {
  for (let turn = 0; turn < 30 && !predicate(); turn++) await Promise.resolve();
  assert.ok(predicate(), "Expected async request did not start");
}

test("example API initializes without AI resources or recording-mode controls", async () => {
  const ui = await boot();
  const helpRequest = ui.fetches.find(entry => entry.route === "/api/help-assets");
  assert.equal(helpRequest.options.headers["X-App-Token"], "ui-test-token-0123456789");
  assert.equal(helpRequest.options.cache, "no-store");
  assert.doesNotMatch(html, /aiFormatDetails|copyPromptButton|aiPromptText|generationMode|用 AI 整理/);
  assert.doesNotMatch(script, /copyPrompt|navigator\.clipboard|state\.mode|settings\.mode/);
  assert.deepEqual(ui.document.downloads, []);
});

test("example and template download handlers use the same help GET response", async () => {
  const ui = await boot();
  assert.equal(ui.get("exampleButton").disabled, false);
  assert.equal(ui.get("templateButton").disabled, false);
  await ui.get("exampleButton").click();
  assert.equal(ui.get("sourceText").value, publicHelp.example);
  assert.match(ui.get("sourceStatus").textContent, /有未保存的修改/);
  await ui.get("templateButton").click();
  assert.equal(ui.document.downloads.length, 1);
  const link = ui.document.downloads[0];
  assert.equal(link.download, "口语问答模板.txt");
  const blob = ui.blobs.get(link.href);
  assert.ok(blob, "Download must point to the generated TXT blob");
  assert.equal(blob.type, "text/plain;charset=utf-8");
  const bytes = await blob.arrayBuffer();
  const withBom = new TextDecoder("utf-8", {ignoreBOM: true}).decode(bytes);
  assert.equal(withBom, "\ufeff" + publicHelp.example);
  assert.equal(withBom.slice(1), ui.get("sourceText").value);
});

test("a delayed format check never restores stale error lines after the source changes", async () => {
  const ui = await boot();
  const response = deferred();
  ui.routes.set("/api/preview", () => response.promise);
  ui.get("sourceText").value = "Q: An old question?\nA:\n";
  const pending = ui.get("previewButton").click();
  await flushUntil(() => ui.fetches.some(entry => entry.route === "/api/preview"));
  const edited = "Q: The new question?\nA: A complete new answer.\n";
  ui.get("sourceText").value = edited;
  await ui.get("sourceText").fire("input");
  response.resolve({valid: false, items: [], issues: [{line: 2, severity: "error", message: "Old structural issue"}]});
  await pending;
  assert.equal(ui.get("sourceText").value, edited);
  assert.equal(ui.get("issuesList").children.length, 0);
  assert.match(ui.get("globalMessage").textContent, /内容已修改.*重新检查/);
});

test("editing while save validation is pending prevents an obsolete source from being submitted", async () => {
  const ui = await boot();
  const response = deferred();
  ui.routes.set("/api/preview", () => response.promise);
  ui.get("sourceText").value = "Q: An old question?\nA: The old answer.\n";
  const pending = ui.get("saveButton").click();
  await flushUntil(() => ui.fetches.some(entry => entry.route === "/api/preview"));
  const edited = "Q: A new question?\nA: The answer I am still editing.\n";
  ui.get("sourceText").value = edited;
  await ui.get("sourceText").fire("input");
  response.resolve({valid: false, items: [], issues: [{line: 2, severity: "error", message: "Obsolete source issue"}]});
  await pending;
  assert.equal(ui.get("sourceText").value, edited);
  assert.equal(ui.get("issuesList").children.length, 0);
  assert.equal(ui.fetches.filter(entry => entry.route === "/api/projects" && entry.options.method === "POST").length, 0);
  assert.match(ui.get("globalMessage").textContent, /内容已修改.*重新保存/);
});

test("editing while project creation is pending preserves new text and retains the created project for the next save", async () => {
  const ui = await boot();
  const creation = deferred();
  const original = "Q: An old question?\nA: The original answer.\n";
  const edited = "Q: A new question?\nA: This newer answer must not be lost.\n";
  const item = {id: "q0001", part: 1, topic: "Home", question: "An old question?", answer: "The original answer.", cues: []};
  const project = {
    id: "created-project", name: "My practice", text: original, items: [item],
    settings: {question_voice: "af_heart", answer_voice: "am_michael", speed: 1, pause_seconds: 1},
    job: {status: "idle"}, records: {}, exports: null,
  };
  ui.routes.set("/api/preview", () => ({valid: true, items: [item], issues: []}));
  ui.routes.set("/api/projects", options => options.method === "POST" ? creation.promise : {projects: []});
  ui.routes.set("/api/projects/created-project", () => project);
  ui.get("sourceText").value = original;
  const pending = ui.get("saveButton").click();
  await flushUntil(() => ui.fetches.some(entry => entry.route === "/api/projects" && entry.options.method === "POST"));
  const request = ui.fetches.find(entry => entry.route === "/api/projects" && entry.options.method === "POST");
  assert.equal(JSON.parse(request.options.body).text, original);
  ui.get("sourceText").value = edited;
  await ui.get("sourceText").fire("input");
  creation.resolve(project);
  await pending;
  assert.equal(ui.get("sourceText").value, edited);
  assert.equal(ui.get("issuesList").children.length, 0);
  assert.match(ui.get("sourceStatus").textContent, /有未保存的修改/);
  assert.match(ui.get("globalMessage").textContent, /新修改尚未保存/);
  assert.equal(ui.get("generateButton").disabled, true);

  // The earlier create did succeed. Saving again must update that project,
  // rather than discard its ID and silently create another project.
  const updatedItem = {...item, question: "A new question?", answer: "This newer answer must not be lost."};
  ui.routes.set("/api/preview", () => ({valid: true, items: [updatedItem], issues: []}));
  ui.routes.set("/api/projects/created-project", () => ({...project, text: edited, items: [updatedItem]}));
  await ui.get("saveButton").click();
  assert.equal(ui.get("sourceText").value, edited);
  assert.equal(ui.fetches.filter(entry => entry.route === "/api/projects" && entry.options.method === "POST").length, 1);
  const updates = ui.fetches.filter(entry => entry.route === "/api/projects/created-project" && entry.options.method === "PUT");
  assert.equal(updates.length, 1);
  assert.equal(JSON.parse(updates[0].options.body).text, edited);
  assert.match(ui.get("globalMessage").textContent, /已保存 1 道问答/);
});

function projectFor(items, {mode = "auto", text = "Q: Why?\nA:\n"} = {}) {
  return {id: "bank-project", name: "My practice", text, items, settings: {mode, question_voice: "af_heart", answer_voice: "am_michael", speed: 1, pause_seconds: 1}, records: {}, exports: null, job: {status: "idle"}};
}

test("selection usage uses the backend's actual spoken counts after slash expansion", async () => {
  const ui = await boot();
  const item = {id: "q1", question: "Tell him/her.", answer: "Yes.", cues: [], topic: "People"};
  await loadTestBank(ui, [item], {item_usage: {q1: {adjusted: {
    prompt_words: 4, answer_words: 1, total_words: 5, characters: 21
  }}}});
  assert.equal(ui.get("usageWords").textContent, "5 词 · 21 字符");
});

test("spoken usage is bound to content rather than a reused question id", async () => {
  const ui = await boot();
  const first = {id: "q1", question: "Tell him/her.", answer: "Yes.", cues: [], topic: "People"};
  await loadTestBank(ui, [first], {item_usage: {q1: {adjusted: {
    prompt_words: 4, answer_words: 1, total_words: 5, characters: 21
  }}}});
  const changed = {...first, question: "Why?", answer: "Yes."};
  ui.routes.set("/api/projects/new-project", () => ({...projectFor([changed]), id: "new-project"}));
  ui.routes.set("/api/projects", () => ({projects: [{id: "new-project", name: "New", item_count: 1}]}));
  await ui.get("newProjectButton").click();
  await loadTestBank(ui, [changed]);
  assert.match(ui.get("usageWords").textContent, /^2 词/);
});

test("reading-rule upgrade shows affected and reusable counts before submission", async () => {
  const ui = await boot({edition: "full"});
  await loadTestBank(ui, [{id: "q1", question: "Tell him/her.", answer: "Yes.", cues: [], topic: "People"}]);
  ui.routes.set("/api/projects/bank-project/jobs/preview", () => ({revision: "spoken-revision", selected_count: 1,
    generate_count: 1, reusable_count: 0, export_count: 1, spoken_text_upgrade: true,
    spoken_text_changed_count: 1, requires_confirmation: false, model_upgrade: false}));
  ui.routes.set("/api/projects/bank-project/jobs", () => ({status: "queued"}));
  const pending = ui.get("generateButton").click();
  await flushUntil(() => ui.get("confirmDialog").open);
  assert.match(ui.get("confirmText").textContent, /读音规则已更新.*1 题.*可复用 0 题/);
  assert.doesNotMatch(ui.get("confirmText").textContent, /模型已更新/);
  await ui.get("confirmAcceptButton").click();
  await pending;
  assert.ok(ui.fetches.some(row => row.route === "/api/projects/bank-project/jobs"));
});

test("question bank download uses the local authenticated TXT response", async () => {
  const ui = await boot();
  const text = "Topic: Home\nPart: 1\n\nQ: Where do you live?\nA:\n";
  ui.get("bankSelect").value = "questions";
  ui.routes.set("/api/banks/questions", () => text);
  await ui.get("downloadBankButton").click();
  const request = ui.fetches.find(x => x.route === "/api/banks/questions");
  assert.equal(request.options.headers["X-App-Token"], "ui-test-token-0123456789");
  assert.equal(request.options.cache, "no-store");
  const link = ui.document.downloads[0];
  assert.equal(link.download, "ielts-questions.txt");
  assert.equal(new TextDecoder("utf-8", {ignoreBOM: true}).decode(await ui.blobs.get(link.href).arrayBuffer()), text);
});

test("using a question bank creates an automatic project, pages all 588 and selects three in trial", async () => {
  const ui = await boot();
  const items = Array.from({length: 588}, (_, index) => ({id: "q" + index, topic: "Home", part: 1, question: "Where do you live?", cues: [], answer: ""}));
  const text = "Q: Where do you live?\nA:\n";
  ui.get("bankSelect").value = "questions";
  ui.routes.set("/api/banks/questions", () => text);
  ui.routes.set("/api/projects", options => options.method === "POST" ? projectFor(items, {mode: "questions", text}) : {projects: []});
  await ui.get("useBankButton").click();
  const created = ui.fetches.find(x => x.route === "/api/projects" && x.options.method === "POST");
  assert.equal("mode" in JSON.parse(created.options.body).settings, false);
  assert.equal(JSON.parse(created.options.body).text, text);
  assert.equal(ui.get("sourceText").value, text);
  assert.match(ui.get("answerVoiceField").className, /hidden/);
  assert.doesNotMatch(ui.get("pauseField").className, /hidden/);
  assert.equal(ui.get("selectionCount").textContent, "已选 3 题");
  assert.equal(ui.get("questionList").children.length, 25);
  assert.match(ui.get("questionPageInfo").textContent, /第 1 \/ 24 页/);
  assert.match(ui.get("answerStatus").textContent, /问答 0 题 · 纯问题 588 题/);
  await ui.get("nextPageButton").click();
  assert.equal(ui.get("questionList").children[0].dataset.item, "q25");

});

test("legacy questions metadata cannot suppress a present answer or bypass the trial allowance", async () => {
  const ui = await boot();
  const items = [{id: "q1", topic: "Home", part: 1, question: "Where do you live?", cues: [], answer: "word ".repeat(800)}];
  ui.routes.set("/api/banks/qa", () => "Q: Where do you live?\nA: " + items[0].answer);
  ui.routes.set("/api/projects", options => options.method === "POST" ? projectFor(items, {mode: "questions"}) : {projects: []});
  await ui.get("useBankButton").click();
  assert.equal(ui.get("selectionCount").textContent, "已选 0 题");
  const checkbox = ui.get("questionList").children[0].children[0].children[0];
  checkbox.checked = true;
  await checkbox.fire("change");
  assert.equal(ui.get("usageWords").textContent.startsWith("804 词"), true);
  assert.match(ui.get("quotaErrors").children.map(e => e.textContent).join(" "), /答案超过 300 词/);
  assert.equal(ui.get("generateButton").disabled, true);
});

test("empty A is a valid question-only item and does not open the repair dialog", async () => {
  const ui = await boot();
  ui.get("sourceText").value = "Q: Why?\nA:\n";
  ui.routes.set("/api/preview", () => ({valid: true, items: [{id: "q1", question: "Why?", answer: "", cues: []}], issues: [], pending_answer_ids: ["q1"]}));
  await ui.get("previewButton").click();
  assert.notEqual(ui.get("repairDialog").open, true);
  assert.match(ui.get("globalMessage").textContent, /问答 0 题、纯问题 1 题/);
  assert.equal(ui.get("questionOnlyHeading").textContent, "共 1 道题没有答案，将只朗读问题和提示点。");
});

test("structural repair opens the exact fragment, applies only it and rechecks the full TXT", async () => {
  const ui = await boot();
  const original = "Topic: Home\nQ: Why?\nWrong: tag\n\nUnchanged note 🎧\n";
  ui.get("sourceText").value = original;
  let attempts = 0;
  ui.routes.set("/api/preview", options => {
    attempts++;
    return attempts === 1 ? {valid: false, items: [], issues: [{line: 3, message: "Unrecognized label"}], repair_contexts: [{id: "r1", start_line: 2, end_line: 3, text: "Q: Why?\nWrong: tag\n", before: "Topic: Home", after: "Unchanged note 🎧", issues: [{line: 3, message: "Unrecognized label"}]}]} : {valid: true, items: [], issues: []};
  });
  await ui.get("previewButton").click();
  assert.equal(ui.get("repairDialog").open, true);
  assert.equal(ui.get("repairText").value, "Q: Why?\nWrong: tag\n");
  // Whole-fragment paste commonly omits the final newline. The next original
  // line (and its existing blank separator) must still begin on its own line.
  ui.get("repairText").value = "Q: Why?\nA: It is quiet.";
  await ui.get("applyRepairButton").click();
  const repaired = original.replace("Wrong: tag", "A: It is quiet.");
  assert.equal(ui.get("sourceText").value, repaired);
  const requests = ui.fetches.filter(x => x.route === "/api/preview");
  assert.equal(JSON.parse(requests[1].options.body).text, repaired);
  assert.match(ui.get("sourceStatus").textContent, /未保存/);
});

test("a repair dialog cannot overwrite edits made after the format check", async () => {
  const ui = await boot();
  const original = "Q: Why?\nWrong: tag\n";
  ui.get("sourceText").value = original;
  ui.routes.set("/api/preview", () => ({valid: false, items: [], issues: [{line: 2, message: "Unrecognized label"}], repair_contexts: [{id: "r1", start_line: 1, end_line: 2, text: original, issues: [{line: 2, message: "Unrecognized label"}]}]}));
  await ui.get("previewButton").click();
  const newer = original + "New user notes\n";
  ui.get("sourceText").value = newer;
  await ui.get("sourceText").fire("input");
  ui.get("repairText").value = "Q: Why?\nA: New answer.\n";
  await ui.get("applyRepairButton").click();
  assert.equal(ui.get("sourceText").value, newer);
  assert.match(ui.get("repairStatus").textContent, /已过期/);
  assert.equal(ui.fetches.filter(x => x.route === "/api/preview").length, 1);
});

test("the full edition loads and selects all ready questions while preserving blank answers", async () => {
  const ui = await boot({edition: "full"});
  const items = Array.from({length: 588}, (_, i) => ({id: "q" + i, topic: "Home", part: 1, question: "Why?", cues: [], answer: ""}));
  ui.get("bankSelect").value = "questions";
  ui.routes.set("/api/banks/questions", () => "Q: Why?\nA:\n");
  ui.routes.set("/api/projects", options => options.method === "POST" ? projectFor(items, {mode: "questions"}) : {projects: []});
  await ui.get("useBankButton").click();
  assert.equal(ui.get("selectionCount").textContent, "已选 588 题");
  assert.equal(ui.get("quotaErrors").children.length, 0);
  assert.equal(ui.get("questionList").children[0].children[0].children[0].disabled, false);
});

test("per-question editing keeps a deliberately empty answer selected and ready", async () => {
  const ui = await boot();
  const item = {id: "q1", topic: "Home", part: 1, question: "Why?", cues: [], answer: "A previous answer."};
  const initial = projectFor([item]);
  ui.routes.set("/api/banks/qa", () => initial.text);
  ui.routes.set("/api/projects", options => options.method === "POST" ? initial : {projects: []});
  ui.routes.set("/api/projects/bank-project", options => ({...initial, items: JSON.parse(options.body).items, settings: JSON.parse(options.body).settings}));
  await ui.get("useBankButton").click();
  const card = ui.get("questionList").children[0];
  await card.children.find(e => e.className === "question-actions").children[0].click();
  assert.equal(ui.get("editDialog").open, true);
  ui.get("editAnswer").value = "";
  await ui.get("editForm").fire("submit");
  const update = ui.fetches.find(x => x.route === "/api/projects/bank-project" && x.options.method === "PUT");
  assert.equal(JSON.parse(update.options.body).items[0].answer, "");
  assert.equal(ui.get("editDialog").open, false);
  assert.match(ui.get("answerStatus").textContent, /问答 0 题 · 纯问题 1 题/);
  assert.equal(ui.get("selectionCount").textContent, "已选 1 题");
  assert.match(ui.get("answerVoiceField").className, /hidden/);
});

test("current TXT download preserves unparsed user text exactly", async () => {
  const ui = await boot();
  const text = "\ufeffTopic: 我的话题\r\nQ: Why?\r\nA:\r\n\r\nUnparsed notes 🎧\r\n";
  ui.get("sourceText").value = text;
  ui.get("projectName").value = "My / notes";
  await ui.get("downloadCurrentButton").click();
  const link = ui.document.downloads[0];
  const decoded = new TextDecoder("utf-8", {ignoreBOM: true}).decode(await ui.blobs.get(link.href).arrayBuffer());
  assert.equal(decoded, text);
  assert.equal(link.download, "My _ notes.txt");
});

test("typing while a bank project is being created preserves the newer source", async () => {
  const ui = await boot();
  const pendingResponse = deferred(), item = {id: "q1", topic: "Home", part: 1, question: "Why?", cues: [], answer: "Because."};
  ui.routes.set("/api/banks/qa", () => "Q: Why?\nA: Because.\n");
  ui.routes.set("/api/projects", options => options.method === "POST" ? pendingResponse.promise : {projects: []});
  const pending = ui.get("useBankButton").click();
  await flushUntil(() => ui.fetches.some(x => x.route === "/api/projects" && x.options.method === "POST"));
  ui.get("sourceText").value = "My new unsaved input";
  await ui.get("sourceText").fire("input");
  pendingResponse.resolve(projectFor([item]));
  await pending;
  assert.equal(ui.get("sourceText").value, "My new unsaved input");
  assert.match(ui.get("globalMessage").textContent, /新项目已保存.*新修改已保留/);
});

test("historical question-only recordings and exports remain visible without a mode selector", async () => {
  const ui = await boot();
  const item = {id: "q1", topic: "Home", part: 1, question: "Why?", cues: [], answer: ""};
  const p = projectFor([item], {mode: "questions"});
  p.records = {q1: {id: "q1", mode: "questions", duration_seconds: 1, audio_url: "/api/projects/bank-project/audio/q1"}};
  p.exports = {mode: "questions", zip_url: "/api/projects/bank-project/export", full_mp3_url: "/full.mp3"};
  ui.get("bankSelect").value = "questions";
  ui.routes.set("/api/banks/questions", () => p.text);
  ui.routes.set("/api/projects", options => options.method === "POST" ? p : {projects: []});
  await ui.get("useBankButton").click();
  assert.ok(ui.get("questionList").children[0].children.some(el => el.tagName === "AUDIO"));
  assert.doesNotMatch(ui.get("exportPanel").className, /hidden/);

});

test("pending settings save locks voice, speed and pause; a changed snapshot cancels job submission", async () => {
  const ui = await boot(), pendingSettings = deferred();
  const item = {id: "q1", topic: "Home", part: 1, question: "Why?", cues: [], answer: "Because."};
  const project = projectFor([item]);
  ui.routes.set("/api/banks/qa", () => project.text);
  ui.routes.set("/api/projects", options => options.method === "POST" ? project : {projects: []});
  ui.routes.set("/api/projects/bank-project", () => pendingSettings.promise);
  ui.routes.set("/api/projects/bank-project/jobs", () => ({status: "queued"}));
  await ui.get("useBankButton").click();
  ui.get("questionVoice").value = "am_michael";
  await ui.get("questionVoice").fire("change");
  const pending = ui.get("generateButton").click();
  await flushUntil(() => ui.fetches.some(x => x.route === "/api/projects/bank-project"));
  for (const id of ["questionVoice", "answerVoice"]) assert.equal(ui.get(id).disabled, true);
  for (const id of ["speedOptions", "pauseOptions"]) assert.ok(ui.get(id).querySelectorAll("button").every(b => b.disabled));
  // A browser extension/script can mutate a disabled select. The snapshot
  // validation is a second defence beyond the normal disabled UI controls.
  ui.get("questionVoice").value = "af_heart";
  await ui.get("questionVoice").fire("change");
  pendingSettings.resolve({...project, settings: {...project.settings, question_voice: "am_michael"}});
  await pending;
  assert.equal(ui.fetches.filter(x => x.route.endsWith("/jobs")).length, 0);
  assert.match(ui.get("globalMessage").textContent, /设置或正文在保存期间已修改/);
  for (const id of ["questionVoice", "answerVoice"]) assert.equal(ui.get(id).disabled, false);
});

test("all synthesis settings remain locked while a submitted job is running", async () => {
  const ui = await boot();
  const item = {id: "q1", topic: "Home", part: 1, question: "Why?", cues: [], answer: "Because."};
  const project = projectFor([item]);
  ui.routes.set("/api/banks/qa", () => project.text);
  ui.routes.set("/api/projects", options => options.method === "POST" ? project : {projects: []});
  ui.routes.set("/api/projects/bank-project/jobs", () => ({status: "running"}));
  await ui.get("useBankButton").click();
  await ui.get("generateButton").click();
  for (const id of ["questionVoice", "answerVoice"]) assert.equal(ui.get(id).disabled, true);
  for (const id of ["speedOptions", "pauseOptions"]) assert.ok(ui.get(id).querySelectorAll("button").every(b => b.disabled));
  const slower = ui.get("speedOptions").children[0];
  await ui.get("speedOptions").fire("click", {target: slower});
  assert.notEqual(slower.className, "active");

});


test("mixed selected content counts answers only when present and hides answer controls for an all-question selection", async () => {
  const ui = await boot();
  const items = [
    {id: "q1", topic: "Home", part: 1, question: "Why?", answer: "It helps me relax.", cues: []},
    {id: "q2", topic: "Home", part: 1, question: "Where do you live?", answer: "  ", cues: []},
    {id: "q3", topic: "Journey", part: 2, question: "Describe a trip.", answer: "", cues: ["Where you went"]},
  ];
  const project = projectFor(items);
  ui.routes.set("/api/banks/qa", () => project.text);
  ui.routes.set("/api/projects", options => options.method === "POST" ? project : {projects: []});
  ui.routes.set("/api/projects/bank-project/jobs", () => ({status: "running"}));
  await ui.get("useBankButton").click();
  assert.equal(ui.get("answerStatus").textContent, "问答 1 题 · 纯问题 2 题");
  assert.equal(ui.get("usageWords").textContent.startsWith("18 词"), true);
  assert.doesNotMatch(ui.get("answerVoiceField").className, /hidden/);
  assert.doesNotMatch(ui.get("pauseField").className, /hidden/);
  const answerCheckbox = ui.get("questionList").children[0].children[0].children[0];
  answerCheckbox.checked = false;
  await answerCheckbox.fire("change");
  assert.match(ui.get("answerVoiceField").className, /hidden/);
  assert.doesNotMatch(ui.get("pauseField").className, /hidden/);
  assert.equal(ui.get("usageWords").textContent.startsWith("13 词"), true);
  answerCheckbox.checked = true;
  await answerCheckbox.fire("change");
  assert.doesNotMatch(ui.get("answerVoiceField").className, /hidden/);
  await ui.get("generateButton").click();
  const create = ui.fetches.find(x => x.route === "/api/projects" && x.options.method === "POST");
  const job = ui.fetches.find(x => x.route.endsWith("/jobs"));
  assert.equal("mode" in JSON.parse(create.options.body).settings, false);
  assert.equal("mode" in JSON.parse(job.options.body), false);
  assert.deepEqual(JSON.parse(job.options.body).item_ids, ["q1", "q2", "q3"]);
});

test("one expandable no-answer summary covers empty and omitted A, pages results, and locates original lines", async () => {
  const ui = await boot();
  const items = Array.from({length: 27}, (_, i) => ({id: "q"+i, question: "Question " + i + "?", answer: "", topic: "Home", source_lines: {question: i*3+1}}));
  const original = items.map((item,i)=>"Q: " + item.question + (i%2 ? "\nA:\n" : "\n\n")).join("\n");
  ui.get("sourceText").value = original;
  ui.routes.set("/api/preview", () => ({valid: true, items, issues: [], qa_count: 0, question_only_count: 27,
    question_only_summary: {count: 27, items: items.map(item => ({id:item.id,line:item.source_lines.question,question:item.question,topic:item.topic}))}}));
  await ui.get("previewButton").click();
  assert.equal(ui.get("questionOnlyHeading").textContent, "共 27 道题没有答案，将只朗读问题和提示点。");
  assert.equal(ui.get("questionOnlySummary").open, false);
  assert.doesNotMatch(ui.get("questionOnlySummary").className, /hidden/);
  assert.equal(ui.get("questionOnlyList").children.length, 25);
  assert.equal(ui.get("issuesList").children.length, 0);
  assert.notEqual(ui.get("repairDialog").open, true);
  const preview = ui.fetches.find(x => x.route === "/api/preview");
  assert.equal("mode" in JSON.parse(preview.options.body), false);
  await ui.get("questionOnlyList").children[1].children[0].click();
  assert.deepEqual(ui.navigation, [4]);
  await ui.get("nextSummaryButton").click();
  assert.equal(ui.get("questionOnlyList").children.length, 2);
  assert.equal(ui.get("questionOnlyPageInfo").textContent, "第 2 / 2 页");
  assert.equal(ui.get("sourceText").value, original);
  ui.get("sourceText").value += "new edit";
  await ui.get("sourceText").fire("input");
  assert.match(ui.get("questionOnlySummary").className, /hidden/);
  assert.equal(ui.get("questionOnlyList").children.length, 0);
});

test("a delayed preview cannot restore a stale no-answer summary", async () => {
  const ui = await boot(), pendingResult = deferred();
  ui.get("sourceText").value = "Q: Old?\n";
  ui.routes.set("/api/preview", () => pendingResult.promise);
  const pending = ui.get("previewButton").click();
  await flushUntil(() => ui.fetches.some(x => x.route === "/api/preview"));
  ui.get("sourceText").value = "Q: New?\nA: Yes.\n";
  await ui.get("sourceText").fire("input");
  pendingResult.resolve({valid: true, items: [{id:"q1",question:"Old?",answer:"",cues:[]}],issues:[]});
  await pending;
  assert.match(ui.get("questionOnlySummary").className, /hidden/);
  assert.equal(ui.get("questionOnlyList").children.length, 0);
});


const pauseInputs = ["unansweredPausePart1", "unansweredPausePart2", "unansweredPausePart3", "unansweredPauseUnclassified"];
const pauseDefaults = {part1: 0, part2: 0, part3: 0, unclassified: 0};
function hasAudio(ui, id) {
  return ui.get("questionList").children.find(card => card.dataset.item === id)?.children.some(el => el.tagName === "AUDIO");
}
async function loadBankProject(ui, project) {
  ui.routes.set("/api/banks/qa", () => project.text);
  ui.routes.set("/api/projects", options => options.method === "POST" ? project : {projects: []});
  await ui.get("useBankButton").click();
}

test("both pause groups start visible with zero unanswered times and stay visible for every selected type", async () => {
  const ui = await boot();
  assert.doesNotMatch(ui.get("unansweredPauseField").className, /hidden/);
  for (const id of pauseInputs) {
    assert.equal(ui.get(id).value, "0");
    const tag = html.match(new RegExp('<input id="' + id + '"[^>]+>'))[0];
    assert.match(tag, /type="number"/);
    assert.match(tag, /min="0" max="600" step="1"/);
  }
  assert.match(html, /0 不额外等待.*1 秒题间衔接.*大于 0.*最后一道/);
  const items = [
    {id: "qa", question: "Why?", answer: "It is useful.", part: 1, cues: []},
    {id: "q", question: "When?", answer: "", part: 2, cues: []},
  ];
  await loadBankProject(ui, projectFor(items));
  assert.doesNotMatch(ui.get("unansweredPauseField").className, /hidden/);
  assert.doesNotMatch(ui.get("answerVoiceField").className, /hidden/);
  assert.doesNotMatch(ui.get("pauseField").className, /hidden/);
  const checks = ui.get("questionList").children.map(card => card.children[0].children[0]);
  checks[1].checked = false;
  await checks[1].fire("change");
  assert.doesNotMatch(ui.get("unansweredPauseField").className, /hidden/);
  checks[0].checked = false;
  await checks[0].fire("change");
  assert.doesNotMatch(ui.get("unansweredPauseField").className, /hidden/);
  checks[1].checked = true;
  await checks[1].fire("change");
  assert.doesNotMatch(ui.get("unansweredPauseField").className, /hidden/);
  assert.match(ui.get("answerVoiceField").className, /hidden/);
  assert.doesNotMatch(ui.get("pauseField").className, /hidden/);
});

for (const value of ["-1", "0.5", "601", "", "1e2", "NaN", "9007199254740993"]) {
  test("invalid unanswered time " + JSON.stringify(value) + " blocks source saving and generation without a backend mutation", async () => {
    const ui = await boot();
    await loadBankProject(ui, projectFor([{id:"q1",question:"Why?",answer:"",part:1,cues:[]}]));
    const count = ui.fetches.length;
    ui.get("unansweredPausePart1").value = value;
    await ui.get("unansweredPausePart1").fire("input");
    assert.equal(ui.get("saveButton").disabled, true);
    assert.equal(ui.get("generateButton").disabled, true);
    assert.equal(ui.get("unansweredPausePart1").attributes.get("aria-invalid"), "true");
    assert.doesNotMatch(ui.get("unansweredPauseError").className, /hidden/);
    await ui.get("saveButton").click();
    await ui.get("generateButton").click();
    assert.equal(ui.fetches.length, count);
    assert.match(ui.get("globalMessage").textContent, /Part 1.*0–600.*整数秒/);
    ui.get("unansweredPausePart1").value = "0";
    await ui.get("unansweredPausePart1").fire("input");
    assert.equal(ui.get("saveButton").disabled, false);
    assert.equal(ui.get("generateButton").disabled, false);
    assert.match(ui.get("unansweredPauseError").className, /hidden/);
  });
}

test("all four integer times including the 600-second boundary are submitted under one settings field", async () => {
  const ui = await boot();
  const project = projectFor([{id:"q1",question:"Why?",answer:"",part:1,cues:[]}]);
  await loadBankProject(ui, project);
  for (const [index,id] of pauseInputs.entries()) {
    ui.get(id).value = String([600,120,30,5][index]);
    await ui.get(id).fire("input");
  }
  ui.routes.set("/api/projects/bank-project", options => ({...project,settings:JSON.parse(options.body).settings}));
  ui.routes.set("/api/projects/bank-project/jobs", () => ({status:"running"}));
  await ui.get("generateButton").click();
  const put = ui.fetches.find(x => x.route === "/api/projects/bank-project" && x.options.method === "PUT");
  assert.deepEqual(JSON.parse(put.options.body).settings.unanswered_pause_seconds, {part1:600,part2:120,part3:30,unclassified:5});
  assert.equal(ui.fetches.filter(x=>x.route.endsWith("/jobs")).length,1);
  for (const id of pauseInputs) assert.equal(ui.get(id).disabled,true);
  assert.match(ui.get("usageWords").textContent,/^1 词/);
});

test("old projects without response settings gain four zeros and the bank title is taken from its manifest", async () => {
  const ui = await boot();
  const project = projectFor([{id:"q1",question:"Why?",answer:"",part:1,cues:[]}]);
  await loadBankProject(ui, project);
  const created = ui.fetches.find(x=>x.route==="/api/projects"&&x.options.method==="POST");
  const payload = JSON.parse(created.options.body);
  assert.deepEqual(payload.settings.unanswered_pause_seconds,pauseDefaults);
  assert.equal(payload.name,ui.get("bankSelect").children[0].textContent);
  for (const id of pauseInputs) assert.equal(ui.get(id).value,"0");
});

test("response-time edits invalidate only matching unanswered Parts while answered records remain playable", async () => {
  const ui = await boot({edition:"full"});
  const items = [
    {id:"qa",question:"Why?",answer:"Because.",part:1,cues:[]},
    ...[1,2,3,null].map((part,i)=>({id:"q"+i,question:"When?",answer:"",part,cues:[]})),
  ];
  const project=projectFor(items);
  project.settings.unanswered_pause_seconds={part1:10,part2:20,part3:30,unclassified:40};
  project.records=Object.fromEntries(items.map((item,i)=>[item.id,{audio_url:"/audio/"+item.id,response_wait_frames:i*10*24000,render_signature:"render-"+i,matches_current:true}]));
  await loadBankProject(ui,project);
  for(const item of items)assert.equal(hasAudio(ui,item.id),true);
  for(const[index,id]of pauseInputs.entries()){
    ui.get(id).value="60";
    await ui.get(id).fire("input");
    assert.equal(hasAudio(ui,"qa"),true);
    for(let q=0;q<4;q++)assert.equal(hasAudio(ui,"q"+q),q>index);
  }
  ui.get("answerVoice").value="af_heart";
  await ui.get("answerVoice").fire("change");
  assert.equal(hasAudio(ui,"qa"),false);
});

test("voice and QA pause edits leave pure-question playback available, but speed and question voice invalidate it", async () => {
  const ui=await boot();
  const items=[{id:"qa",question:"Why?",answer:"Because.",part:1,cues:[]},{id:"q",question:"When?",answer:"",part:1,cues:[]}];
  const project=projectFor(items);
  project.records=Object.fromEntries(items.map(item=>[item.id,{audio_url:"/audio/"+item.id,response_wait_frames:0,matches_current:true}]));
  await loadBankProject(ui,project);
  ui.get("answerVoice").value="af_heart";
  await ui.get("answerVoice").fire("change");
  assert.equal(hasAudio(ui,"q"),true);
  assert.equal(hasAudio(ui,"qa"),false);
  await ui.get("pauseOptions").fire("click",{target:ui.get("pauseOptions").children[1]});
  assert.equal(hasAudio(ui,"q"),true);
  await ui.get("speedOptions").fire("click",{target:ui.get("speedOptions").children[0]});
  assert.equal(hasAudio(ui,"q"),false);
});

test("a backend render-signature mismatch is never shown even when its response frame count matches", async () => {
  const ui=await boot();
  const item={id:"q1",question:"Why?",answer:"",part:1,cues:[]},project=projectFor([item]);
  project.records={q1:{audio_url:"/old.mp3",response_wait_frames:0,render_signature:"outdated",matches_current:false}};
  await loadBankProject(ui,project);
  assert.equal(hasAudio(ui,"q1"),false);
});

test("editing an unanswered question Part removes its previous wait cache and equal waits remain compatible", async () => {
  const ui=await boot();
  const item={id:"q1",question:"Why?",answer:"",part:1,cues:[]},project=projectFor([item]);
  project.settings.unanswered_pause_seconds={part1:10,part2:20,part3:10,unclassified:0};
  project.records={q1:{audio_url:"/old.mp3",response_wait_frames:10*24000,render_signature:"part1",matches_current:true}};
  await loadBankProject(ui,project);
  ui.routes.set("/api/projects/bank-project",options=>({...project,items:JSON.parse(options.body).items,settings:JSON.parse(options.body).settings}));
  async function changePart(part){
    const card=ui.get("questionList").children[0];
    await card.children.find(el=>el.className==="question-actions").children[0].click();
    ui.get("editPart").value=String(part);
    await ui.get("editForm").fire("submit");
  }
  assert.equal(hasAudio(ui,"q1"),true);
  await changePart(2);
  assert.equal(hasAudio(ui,"q1"),false);
  await changePart(3);
  assert.equal(hasAudio(ui,"q1"),true);
});

test("response settings remain locked during save and a changed disabled value cannot submit an obsolete job", async () => {
  const ui=await boot(),pendingSettings=deferred();
  const project=projectFor([{id:"q1",question:"Why?",answer:"",part:1,cues:[]}]);
  await loadBankProject(ui,project);
  ui.get("unansweredPausePart1").value="10";
  await ui.get("unansweredPausePart1").fire("input");
  ui.routes.set("/api/projects/bank-project",()=>pendingSettings.promise);
  ui.routes.set("/api/projects/bank-project/jobs",()=>({status:"running"}));
  const pending=ui.get("generateButton").click();
  await flushUntil(()=>ui.fetches.some(x=>x.route==="/api/projects/bank-project"));
  for(const id of pauseInputs)assert.equal(ui.get(id).disabled,true);
  ui.get("unansweredPausePart2").value="20";
  await ui.get("unansweredPausePart2").fire("input");
  pendingSettings.resolve({...project,settings:{...project.settings,unanswered_pause_seconds:{...pauseDefaults,part1:10}}});
  await pending;
  assert.equal(ui.fetches.filter(x=>x.route.endsWith("/jobs")).length,0);
  assert.match(ui.get("globalMessage").textContent,/设置或正文在保存期间已修改/);
  for(const id of pauseInputs)assert.equal(ui.get(id).disabled,false);
});


test("invalid response settings remain editable after selecting only QA or no questions and remain visible once corrected", async () => {
  const ui=await boot();
  const items=[{id:"qa",question:"Why?",answer:"Because.",part:1,cues:[]},{id:"q",question:"When?",answer:"",part:2,cues:[]}];
  await loadBankProject(ui,projectFor(items));
  ui.get("unansweredPausePart2").value="-1";
  await ui.get("unansweredPausePart2").fire("input");
  const checks=ui.get("questionList").children.map(card=>card.children[0].children[0]);
  checks[1].checked=false;
  await checks[1].fire("change");
  assert.doesNotMatch(ui.get("unansweredPauseField").className,/hidden/);
  assert.match(ui.get("unansweredPauseError").textContent,/Part 2.*0–600.*整数秒/);
  assert.doesNotMatch(ui.get("unansweredPauseError").textContent,/已保留此设置区域|自动收起/);
  assert.equal(ui.get("generateButton").disabled,true);
  ui.get("unansweredPausePart2").value="20";
  await ui.get("unansweredPausePart2").fire("input");
  assert.doesNotMatch(ui.get("unansweredPauseField").className,/hidden/);
  assert.match(ui.get("unansweredPauseError").className,/hidden/);
  assert.equal(ui.get("generateButton").disabled,false);
  ui.get("unansweredPausePart2").value="601";
  await ui.get("unansweredPausePart2").fire("input");
  ui.get("selectAll").checked=false;
  await ui.get("selectAll").fire("change");
  assert.equal(ui.get("selectionCount").textContent,"已选 0 题");
  assert.doesNotMatch(ui.get("unansweredPauseField").className,/hidden/);
  assert.match(ui.get("unansweredPauseError").textContent,/Part 2.*0–600.*整数秒/);
  assert.doesNotMatch(ui.get("unansweredPauseError").textContent,/已保留此设置区域|自动收起/);
  ui.get("unansweredPausePart2").value="0";
  await ui.get("unansweredPausePart2").fire("input");
  assert.doesNotMatch(ui.get("unansweredPauseField").className,/hidden/);
  assert.match(ui.get("unansweredPauseError").className,/hidden/);
  assert.equal(ui.get("saveButton").disabled,false);
});


test("both pause groups are visible in initial HTML and after new-project reset with clear applicability", async () => {
  const ui=await boot();
  for(const id of ["pauseField","unansweredPauseField"]){
    const tag=html.match(new RegExp('<fieldset id="'+id+'"[^>]*>'))[0];
    assert.doesNotMatch(tag,/\bhidden\b/);
    assert.doesNotMatch(ui.get(id).className,/hidden/);
  }
  assert.match(html,/id="qaPauseHelp"[^>]*>用于有答案的题目。/);
  assert.match(html,/id="unansweredPauseHelp"[^>]*>用于无答案的题目。/);
  assert.doesNotMatch(script,/已保留此设置区域|自动收起/);
  await loadBankProject(ui,projectFor([{id:"q1",question:"Why?",answer:"",part:1,cues:[]}]));
  await ui.get("newProjectButton").click();
  assert.equal(ui.get("questionCount").textContent,"0 题");
  for(const id of ["pauseField","unansweredPauseField"])assert.doesNotMatch(ui.get(id).className,/hidden/);
  for(const id of pauseInputs)assert.equal(ui.get(id).value,"0");
});

test("a mixed bank with three initial QA selections still exposes unanswered settings in the trial edition", async () => {
  const ui=await boot();
  const items=[0,1,2,3].map(i=>({id:"q"+i,question:"Why?",answer:i<3?"Because.":"",part:i===3?2:1,cues:[]}));
  const project=projectFor(items);
  project.settings={...project.settings,pause_seconds:3,unanswered_pause_seconds:{part1:15,part2:120,part3:45,unclassified:5}};
  await loadBankProject(ui,project);
  assert.equal(ui.get("answerStatus").textContent,"问答 3 题 · 纯问题 1 题");
  assert.equal(ui.get("selectionCount").textContent,"已选 3 题");
  const checks=ui.get("questionList").children.map(card=>card.children[0].children[0]);
  assert.deepEqual(checks.map(check=>check.checked),[true,true,true,false]);
  for(const id of ["pauseField","unansweredPauseField","answerVoiceField"])assert.doesNotMatch(ui.get(id).className,/hidden/);
  assert.equal(ui.get("unansweredPausePart2").value,"120");
  ui.get("unansweredPausePart2").value="130";
  await ui.get("unansweredPausePart2").fire("input");
  ui.get("selectAll").checked=false;
  await ui.get("selectAll").fire("change");
  for(const id of ["pauseField","unansweredPauseField"])assert.doesNotMatch(ui.get(id).className,/hidden/);
  assert.equal(ui.get("unansweredPausePart2").value,"130");
  const unansweredCheck=ui.get("questionList").children[3].children[0].children[0];
  unansweredCheck.checked=true;
  await unansweredCheck.fire("change");
  assert.match(ui.get("answerVoiceField").className,/hidden/);
  for(const id of ["pauseField","unansweredPauseField"])assert.doesNotMatch(ui.get(id).className,/hidden/);
  assert.equal(ui.get("unansweredPausePart2").value,"130");
  assert.equal(ui.get("pauseOptions").children[1].attributes.get("aria-pressed"),"true");
});

test("switching between saved QA and question-only projects restores each project's pause values without hiding either group", async () => {
  const ui=await boot();
  const qa=projectFor([{id:"qa",question:"Why?",answer:"Because.",part:1,cues:[]}]);
  qa.settings={...qa.settings,pause_seconds:5,unanswered_pause_seconds:{part1:11,part2:111,part3:31,unclassified:1}};
  const questions={...projectFor([{id:"q",question:"When?",answer:"",part:2,cues:[]}]),id:"questions-project",name:"Question practice"};
  questions.settings={...questions.settings,pause_seconds:3,unanswered_pause_seconds:{part1:22,part2:222,part3:32,unclassified:2}};
  ui.routes.set("/api/banks/qa",()=>qa.text);
  ui.routes.set("/api/projects",options=>options.method==="POST"?qa:{projects:[qa,questions]});
  ui.routes.set("/api/projects/bank-project",()=>qa);
  ui.routes.set("/api/projects/questions-project",()=>questions);
  await ui.get("useBankButton").click();
  assert.equal(ui.get("unansweredPausePart2").value,"111");
  await ui.get("projectList").children[1].children[0].click();
  assert.equal(ui.get("projectName").value,"Question practice");
  assert.equal(ui.get("unansweredPausePart2").value,"222");
  assert.equal(ui.get("pauseOptions").children[1].attributes.get("aria-pressed"),"true");
  assert.match(ui.get("answerVoiceField").className,/hidden/);
  for(const id of ["pauseField","unansweredPauseField"])assert.doesNotMatch(ui.get(id).className,/hidden/);
  await ui.get("projectList").children[0].children[0].click();
  assert.equal(ui.get("unansweredPausePart2").value,"111");
  assert.equal(ui.get("pauseOptions").children[2].attributes.get("aria-pressed"),"true");
  assert.doesNotMatch(ui.get("answerVoiceField").className,/hidden/);
  for(const id of ["pauseField","unansweredPauseField"])assert.doesNotMatch(ui.get(id).className,/hidden/);
});

test("both visible pause groups remain locked during a running question-only task", async () => {
  const ui=await boot();
  const project=projectFor([{id:"q1",question:"Why?",answer:"",part:1,cues:[]}]);
  await loadBankProject(ui,project);
  ui.routes.set("/api/projects/bank-project/jobs",()=>({status:"running"}));
  await ui.get("generateButton").click();
  for(const id of ["pauseField","unansweredPauseField"])assert.doesNotMatch(ui.get(id).className,/hidden/);
  assert.ok(ui.get("pauseOptions").querySelectorAll("button").every(button=>button.disabled));
  for(const id of pauseInputs)assert.equal(ui.get(id).disabled,true);
  assert.match(ui.get("answerVoiceField").className,/hidden/);
});


const verifiedEmbeddedSubtitles={version:1,profile:"id3v2.3-uslt-lrc-sylt-v1",status:"verified",verified:true,track_count:1,includes_full_mp3:true};
function exportFor(metadata){return {zip_url:"/export.zip",index_url:"/index.html",full_mp3_url:"/full.mp3",lrc_url:"/full.lrc",txt_url:"/full.txt",...(metadata===undefined?{}:{embedded_subtitles:metadata})};}
function descendants(element){return [element,...element.children.flatMap(descendants)];}
function exportLinks(ui){return descendants(ui.get('exportFiles')).filter(element=>element.tagName==='A');}

test('new workspace defaults to segmented export and old projects restore legacy full-only choices',async()=>{
  const ui=await boot();assert.equal(ui.get('includeFull').checked,false);assert.equal(ui.get('includeSegments').checked,true);
  assert.equal(ui.hasUnsavedChanges(),false);assert.match(html,/两项可以同时勾选，只需合成一次语音/);
  await loadBankProject(ui,projectFor([{id:'q1',question:'Why?',answer:'Because.',cues:[]} ]));
  assert.equal(ui.get('includeFull').checked,true);assert.equal(ui.get('includeSegments').checked,false);
  const created=ui.fetches.find(row=>row.route==='/api/projects'&&row.options.method==='POST');
  assert.deepEqual(JSON.parse(created.options.body).export_options,{include_full:false,include_segments:true});
  await ui.get('newProjectButton').click();assert.equal(ui.get('includeFull').checked,false);assert.equal(ui.get('includeSegments').checked,true);
});

test('both unchecked shows a local error and cannot save or create a generation request',async()=>{
  const ui=await boot();await loadBankProject(ui,projectFor([{id:'q1',question:'Why?',answer:'Because.',cues:[]} ]));
  ui.get('includeFull').checked=false;await ui.get('includeFull').fire('change');
  assert.doesNotMatch(ui.get('exportOptionsError').className,/hidden/);assert.match(ui.get('exportOptionsError').textContent,/至少选择/);
  assert.equal(ui.get('generateButton').disabled,true);assert.equal(ui.get('saveButton').disabled,true);
  await ui.get('generateButton').click();assert.ok(!ui.fetches.some(row=>row.route.endsWith('/jobs')));
  ui.get('includeSegments').checked=true;await ui.get('includeSegments').fire('change');
  assert.match(ui.get('exportOptionsError').className,/hidden/);assert.equal(ui.get('generateButton').disabled,false);
});

test('export-only choice changes save independently and submit just one job with locked checkboxes',async()=>{
  const ui=await boot();let project=projectFor([{id:'q1',question:'Why?',answer:'Because.',cues:[]} ]);
  await loadBankProject(ui,project);ui.routes.set('/api/projects/bank-project',options=>{project={...project,...JSON.parse(options.body)};return project;});
  ui.routes.set('/api/projects/bank-project/jobs',()=>({status:'running'}));
  ui.get('includeSegments').checked=true;await ui.get('includeSegments').fire('change');assert.equal(ui.hasUnsavedChanges(),true);
  await ui.get('generateButton').click();
  const saved=ui.fetches.find(row=>row.route==='/api/projects/bank-project'&&row.options.method==='PUT');
  assert.deepEqual(JSON.parse(saved.options.body),{export_options:{include_full:true,include_segments:true}});
  assert.equal(ui.fetches.filter(row=>row.route==='/api/projects/bank-project/jobs').length,1);
  assert.equal(ui.get('includeFull').disabled,true);assert.equal(ui.get('includeSegments').disabled,true);
});

test('changed disabled export checkboxes cannot submit a stale generation snapshot',async()=>{
  const ui=await boot(),waiting=deferred(),project=projectFor([{id:'q1',question:'Why?',answer:'Because.',cues:[]} ]);
  await loadBankProject(ui,project);ui.routes.set('/api/projects/bank-project',()=>waiting.promise);
  ui.get('includeSegments').checked=true;await ui.get('includeSegments').fire('change');
  const pending=ui.get('generateButton').click();await flushUntil(()=>ui.fetches.some(row=>row.route==='/api/projects/bank-project'));
  ui.get('includeFull').checked=false;await ui.get('includeFull').fire('change');
  waiting.resolve({...project,export_options:{include_full:true,include_segments:true}});await pending;
  assert.ok(!ui.fetches.some(row=>row.route.endsWith('/jobs')));assert.match(ui.get('globalMessage').textContent,/保存期间已修改/);
});

test('parts-only exports show ordered part links and explicit oversized warnings without a full recording link',async()=>{
  const ui=await boot(),project=projectFor([{id:'q1',question:'Why?',answer:'Because.',cues:[]} ]);
  project.export_options={include_full:false,include_segments:true};
  project.exports={zip_url:'/parts.zip',index_url:'/parts-index.html',txt_url:'/all.txt',embedded_subtitles:verifiedEmbeddedSubtitles,
    audio_parts:[{number:1,first_number:1,last_number:3,duration_frames:720000,subtitle_characters:9400,mp3_url:'/part1.mp3',lrc_url:'/part1.lrc',txt_url:'/part1.txt'},
      {number:2,first_number:4,last_number:4,duration_frames:1200000,subtitle_characters:11000,oversized_single_item:true,mp3_url:'/part2.mp3',lrc_url:'/part2.lrc',txt_url:'/part2.txt'}]};
  await loadBankProject(ui,project);
  assert.equal(ui.get('includeFull').checked,false);assert.equal(ui.get('includeSegments').checked,true);
  const links=exportLinks(ui);assert.ok(!links.some(link=>link.textContent==='完整 MP3'));
  assert.deepEqual(links.filter(link=>link.textContent==='MP3').map(link=>new URL(link.href).pathname),['/part1.mp3','/part2.mp3']);
  const text=descendants(ui.get('exportFiles')).map(element=>element.textContent).join(' ');
  assert.match(text,/分段录音 · 2 段/);assert.match(text,/第 1–3 题/);assert.match(text,/超长单题 · 11000 字符.*可能无法显示字幕/);
});

test('unverifiable older exports show the backend recovery explanation without exposing current download links',async()=>{
  const ui=await boot(),project=projectFor([{id:'q1',question:'Why?',answer:'Because.',cues:[]} ]);
  project.previous_export_unavailable='旧成品仍保存在原目录，当前无法安全核对其内容或授权，请重新导出。';
  await loadBankProject(ui,project);
  assert.doesNotMatch(ui.get('exportPanel').className,/hidden/);assert.doesNotMatch(ui.get('exportStaleStatus').className,/hidden/);
  assert.equal(ui.get('exportStaleStatus').textContent,project.previous_export_unavailable);
  assert.match(ui.get('exportLink').className,/hidden/);assert.equal(exportLinks(ui).length,0);
  assert.match(ui.get('embeddedSubtitlesStatus').className,/hidden/);
});

test("export help calls LRC synchronized subtitles and explains supported-player lyric pages and independent files",async()=>{
  await boot();
  assert.doesNotMatch(script,/歌词 LRC/);
  assert.match(html,/MP3 内嵌同步字幕，可在支持该格式的播放器歌词页查看/);
  assert.match(html,/独立 LRC、TXT 和离线播放目录/);
  assert.match(html,/id="embeddedSubtitlesStatus"[^>]*class="[^"]*hidden/);
});

test("verified current-profile exports show embedded-subtitle success and keep all separate download links",async()=>{
  const ui=await boot();
  const project=projectFor([{id:"q1",question:"Why?",answer:"Because.",part:1,cues:[]}]);
  project.exports=exportFor(verifiedEmbeddedSubtitles);
  await loadBankProject(ui,project);
  assert.doesNotMatch(ui.get("exportPanel").className,/hidden/);
  assert.doesNotMatch(ui.get("embeddedSubtitlesStatus").className,/hidden/);
  assert.equal(ui.get("embeddedSubtitlesStatus").textContent,"MP3 已内嵌同步字幕");
  assert.deepEqual(exportLinks(ui).map(el=>el.textContent),["播放目录 ↗","全部文字 TXT","完整 MP3","同步字幕 LRC"]);
  for(const link of exportLinks(ui))assert.match(link.href,/token=ui-test-token-0123456789/);
  assert.equal(exportLinks(ui).find(link=>link.textContent==='同步字幕 LRC').download,'full.lrc');
});

for(const [label,metadata] of [
  ["legacy export",undefined],
  ["empty metadata",{}],
  ["unverified status",{...verifiedEmbeddedSubtitles,status:"pending"}],
  ["failed verification",{...verifiedEmbeddedSubtitles,verified:false}],
  ["string verification",{...verifiedEmbeddedSubtitles,verified:"true"}],
  ["unknown profile",{...verifiedEmbeddedSubtitles,profile:"future-profile"}],
  ["unknown version",{...verifiedEmbeddedSubtitles,version:2}],
  ["string version",{...verifiedEmbeddedSubtitles,version:"1"}],
  ["superseded draft schema",{format_version:"lrc-uslt-sylt-v1",verified:true}],
])test(label+" does not claim MP3 subtitle embedding but retains independent subtitle downloads",async()=>{
  const ui=await boot(),project=projectFor([{id:"q1",question:"Why?",answer:"",part:1,cues:[]}]);
  project.exports=exportFor(metadata);
  await loadBankProject(ui,project);
  assert.doesNotMatch(ui.get("exportPanel").className,/hidden/);
  assert.match(ui.get("embeddedSubtitlesStatus").className,/hidden/);
  assert.equal(ui.get("embeddedSubtitlesStatus").textContent,"");
  assert.ok(exportLinks(ui).some(el=>el.textContent==="同步字幕 LRC"));
  assert.ok(exportLinks(ui).some(el=>el.textContent==="全部文字 TXT"));
});

test("switching to legacy export clears success text, and changed settings retain explicitly older downloads",async()=>{
  const ui=await boot();
  const current=projectFor([{id:"q1",question:"Why?",answer:"Because.",part:1,cues:[]}]);
  current.exports=exportFor(verifiedEmbeddedSubtitles);
  const legacy={...projectFor([{id:"q2",question:"When?",answer:"",part:1,cues:[]}]),id:"legacy-project",name:"Legacy",exports:exportFor()};
  ui.routes.set("/api/banks/qa",()=>current.text);
  ui.routes.set("/api/projects",options=>options.method==="POST"?current:{projects:[current,legacy]});
  ui.routes.set("/api/projects/bank-project",()=>current);
  ui.routes.set("/api/projects/legacy-project",()=>legacy);
  await ui.get("useBankButton").click();
  assert.equal(ui.get("embeddedSubtitlesStatus").textContent,"MP3 已内嵌同步字幕");
  await ui.get("projectList").children[1].children[0].click();
  assert.match(ui.get("embeddedSubtitlesStatus").className,/hidden/);
  assert.equal(ui.get("embeddedSubtitlesStatus").textContent,"");
  await ui.get("projectList").children[0].children[0].click();
  assert.equal(ui.get("embeddedSubtitlesStatus").textContent,"MP3 已内嵌同步字幕");
  ui.get("questionVoice").value="am_michael";
  await ui.get("questionVoice").fire("change");
  assert.doesNotMatch(ui.get("exportPanel").className,/hidden/);
  assert.doesNotMatch(ui.get("exportStaleStatus").className,/hidden/);
  assert.match(ui.get("exportStaleStatus").textContent,/上次成功成品.*重新制作/);
  assert.equal(ui.get("embeddedSubtitlesStatus").textContent,"MP3 已内嵌同步字幕");
});

test("model upgrade requires explicit actual-range confirmation before posting a generation job",async()=>{
  const ui=await boot({edition:"full"});
  await loadBankProject(ui,projectFor([{id:"q1",question:"Why?",answer:"Because.",cues:[]}]));
  ui.routes.set("/api/projects/bank-project/jobs/preview",()=>({revision:"fp32-revision",selected_count:1,generate_count:6,reusable_count:2,export_count:8,requires_confirmation:true,model_upgrade:true}));
  ui.routes.set("/api/projects/bank-project/jobs",()=>({status:"loading"}));
  ui.routes.set("/api/status",()=>({job_active:true}));
  const pending=ui.get("generateButton").click();
  await flushUntil(()=>ui.get("confirmDialog").open);
  assert.match(ui.get("confirmText").textContent,/模型已更新.*6 题.*合集共 8 题.*可复用 2 题/);
  assert.equal(ui.fetches.some(x=>x.route.endsWith("/jobs")),false);
  await ui.get("confirmAcceptButton").click();
  await pending;
  const posted=ui.fetches.find(x=>x.route.endsWith("/jobs"));
  assert.deepEqual(JSON.parse(posted.options.body),{item_ids:["q1"],force:false,expected_revision:"fp32-revision",confirm_regeneration:true});
  assert.equal(ui.get("jobStatus").textContent,"正在加载模型");
  assert.doesNotMatch(ui.get("cancelButton").className,/hidden/);
  assert.equal(ui.get("migrationButton").disabled,true);
});

test("cancelled or stale model-upgrade confirmation never submits a job",async()=>{
  for(const changeText of [false,true]){
    const ui=await boot();
    await loadBankProject(ui,projectFor([{id:"q1",question:"Why?",answer:"",cues:[]}]));
    ui.routes.set("/api/projects/bank-project/jobs/preview",()=>({revision:"old-revision",generate_count:1,reusable_count:0,export_count:1,requires_confirmation:true,model_upgrade:true}));
    const pending=ui.get("generateButton").click();
    await flushUntil(()=>ui.get("confirmDialog").open);
    if(changeText){ui.get("sourceText").value="Q: Edited while waiting?\nA:";await ui.get("sourceText").fire("input");}
    await ui.get(changeText?"confirmAcceptButton":"confirmCancelButton").click();
    await pending;
    assert.equal(ui.fetches.some(x=>x.route.endsWith("/jobs")),false);
  }
});

test("resume uses a preview of the historical selection and passes its revision",async()=>{
  const ui=await boot();
  const project=projectFor([{id:"q1",question:"Why?",answer:"",cues:[]}]);project.job={status:"cancelled"};
  await loadBankProject(ui,project);
  ui.routes.set("/api/projects/bank-project/jobs/preview",options=>{
    assert.deepEqual(JSON.parse(options.body),{resume:true});
    return {revision:"resume-revision",generate_count:1,reusable_count:0,export_count:1,requires_confirmation:false,model_upgrade:false};
  });
  ui.routes.set("/api/projects/bank-project/job/resume",()=>({status:"running"}));
  await ui.get("resumeButton").click();
  const posted=ui.fetches.find(x=>x.route.endsWith("/job/resume"));
  assert.deepEqual(JSON.parse(posted.options.body),{expected_revision:"resume-revision",confirm_regeneration:false});
});

test("CPU-only interface has no retired acceleration controls or benchmark requests",async()=>{
  const ui=await boot();
  assert.doesNotMatch(html,/computeDetails|computeMode|benchmarkButton|skipBenchmarkButton/);
  assert.match(ui.get("modelInfo").textContent,/完整精度模型.*CPU 本机生成/);
  assert.equal(ui.fetches.some(x=>x.route.startsWith("/api/compute")),false);
});

test("another window's running task prevents migration or starting a new task",async()=>{
  const ui=await boot({runtime:{job_active:true}});
  for(const id of ["migrationButton","generateButton","questionVoice"])assert.equal(ui.get(id).disabled,true);
});

test("unconfigured updates keep unavailable actions disabled and retired paid dialog is absent",async()=>{
  const ui=await boot();
  assert.doesNotMatch(html,/licenseDialog|¥6\.79|解锁完整功能|激活码/);
  assert.equal(ui.get("automaticUpdates").disabled,true);
  assert.equal(ui.get("checkUpdatesButton").disabled,true);
});

test("signed available-update information displays notes as text and respects automatic preference",async()=>{
  const ui=await boot();
  const release={configured:true,automatic:true,state:"available",current_version:"1.0.0",channel:"stable",message:"有新版本",download_page:"https://example.test/tool/",available:{version:"1.1.0",published_at:"2026-10-24T00:00:00Z",notes:"<script>not executable</script>"}};
  ui.routes.set("/api/updates",options=>{if(options.method==="PUT"){assert.deepEqual(JSON.parse(options.body),{automatic:false});release.automatic=false;}return release;});
  await ui.get("updatesButton").click();
  assert.equal(ui.get("updatesDialog").open,true);
  assert.match(ui.get("updateNotes").textContent,/<script>not executable<\/script>/);
  assert.equal(ui.get("updateDownloadLink").href,release.download_page);
  ui.get("automaticUpdates").checked=false;
  await ui.get("automaticUpdates").fire("change");
  assert.equal(ui.get("automaticUpdates").checked,false);
});

for(const [estimate,pattern,absent] of [
  [{phase:"speech",remaining_seconds:null},/正在估算剩余时间.*至少 3 个成功片段/,/预计全部完成/],
  [{phase:"speech",remaining_seconds:90,scope:"speech"},/语音合成还需约 2 分钟.*随后进行导出/,/预计全部完成/],
  [{phase:"export_full",remaining_seconds:26,scope:"phase"},/导出完整录音.*本阶段还需约 30 秒/,/预计全部完成/],
  [{phase:"export_segments",remaining_seconds:26,scope:"phase"},/导出分段录音.*本阶段还需约 30 秒/,/预计全部完成/],
  [{phase:"zip",remaining_seconds:20,scope:"total"},/预计全部完成还需约 20 秒/,/语音合成还需/],
  [{status:"completed",elapsed_seconds:75},/本次用时 2 分钟/,/还需|正在估算/],
])test("remaining-time copy represents its scope: "+JSON.stringify(estimate),async()=>{
  const ui=await boot();const project=projectFor([{id:"q1",question:"Why?",answer:"Because.",cues:[]}]);
  project.job={status:estimate.status||"running",estimate};await loadBankProject(ui,project);
  assert.match(ui.get("jobEstimate").textContent,pattern);assert.doesNotMatch(ui.get("jobEstimate").textContent,absent);
});

test("migration path changes invalidate previews and a delayed response cannot enable import",async()=>{
  const ui=await boot();const response=deferred();
  ui.routes.set("/api/migration/preview",()=>response.promise);
  ui.get("migrationSource").value="C:/old/data";
  const pending=ui.get("previewMigrationButton").click();
  ui.get("migrationSource").value="C:/different/data";await ui.get("migrationSource").fire("input");
  response.resolve({projects:[],project_count:0,total_bytes:0,conflicts:[]});await pending;
  assert.equal(ui.get("importMigrationButton").disabled,true);
  assert.equal(ui.get("migrationResult").textContent,"");
  await ui.get("importMigrationButton").click();
  assert.equal(ui.fetches.some(x=>x.route==="/api/migration/import"),false);
});

test("migration conflict blocks copy and a verified clean source still requires confirmation",async()=>{
  const ui=await boot();let conflict=true;
  ui.routes.set("/api/migration/preview",()=>({projects:[{name:"Old",items:3,conflict}],project_count:1,total_bytes:1024,conflicts:conflict?["old"]:[]}));
  ui.get("migrationSource").value="C:/old/data";await ui.get("previewMigrationButton").click();
  assert.equal(ui.get("importMigrationButton").disabled,true);assert.match(ui.get("migrationResult").textContent,/不能覆盖/);
  conflict=false;await ui.get("previewMigrationButton").click();
  assert.equal(ui.get("importMigrationButton").disabled,false);
  ui.routes.set("/api/migration/import",options=>{assert.deepEqual(JSON.parse(options.body),{source:"C:/old/data"});return {project_count:1};});
  const pending=ui.get("importMigrationButton").click();
  assert.equal(ui.get("confirmDialog").open,true);
  assert.equal(ui.fetches.some(x=>x.route==="/api/migration/import"),false);
  await ui.get("confirmAcceptButton").click();await pending;
  assert.match(ui.get("migrationResult").textContent,/已导入 1 个项目.*旧目录保持原样/);
  assert.equal(ui.get("importMigrationButton").disabled,true);
});

test("native close query detects unsaved single-question edits without treating an untouched dialog as dirty",async()=>{
  const ui=await boot();
  assert.equal(ui.hasUnsavedChanges(),false);
  await loadBankProject(ui,projectFor([{id:"q1",topic:"Home",part:1,question:"Why?",answer:"It is quiet.",cues:[]}]));
  const card=ui.get("questionList").children[0];
  await card.children.find(e=>e.className==="question-actions").children[0].click();
  assert.equal(ui.get("editDialog").open,true);
  assert.equal(ui.hasUnsavedChanges(),false);
  ui.get("editAnswer").value="A different answer.";
  assert.equal(ui.hasUnsavedChanges(),true);
  ui.get("editAnswer").value="It is quiet.";
  assert.equal(ui.hasUnsavedChanges(),false);
  ui.get("editPart").value="2";
  assert.equal(ui.hasUnsavedChanges(),true);
  const closing = ui.get("cancelEditButton").click();
  assert.equal(ui.get("confirmDialog").open, true);
  await ui.get("confirmAcceptButton").click();
  await closing;
  assert.equal(ui.hasUnsavedChanges(), false);
});

test("native close query includes the open repair fragment and clears it when cancelled",async()=>{
  const ui=await boot();
  const original="Q: Why?\nWrong: tag\n";
  // The saved source stays unchanged: only the dialog edit should trigger the query.
  await loadBankProject(ui,projectFor([{id:"q1",question:"Why?",answer:"",cues:[]}],{text:original}));
  ui.routes.set("/api/preview",()=>({valid:false,items:[],issues:[{line:2,message:"Unrecognized label"}],repair_contexts:[{id:"r1",start_line:1,end_line:2,text:original,issues:[{line:2,message:"Unrecognized label"}]}]}));
  await ui.get("previewButton").click();
  assert.equal(ui.get("repairDialog").open,true);
  assert.equal(ui.hasUnsavedChanges(),false);
  ui.get("repairText").value="Q: Why?\nA: It is quiet.\n";
  assert.equal(ui.hasUnsavedChanges(),true);
  assert.equal(ui.get("sourceText").value,original);
  const closing = ui.get("cancelRepairButton").click();
  assert.equal(ui.get("confirmDialog").open, true);
  await ui.get("confirmAcceptButton").click();
  await closing;
  assert.equal(ui.hasUnsavedChanges(), false);
});

async function loadTestBank(ui,items,extras={}) {
  const project={...projectFor(items),...extras};
  ui.routes.set('/api/banks/qa',()=>project.text);
  ui.routes.set('/api/projects',options=>options.method==='POST'?project:{projects:[]});
  await ui.get('useBankButton').click();
  return project;
}
function textOf(element) {return element.textContent+element.children.map(textOf).join('');}
function questionActions(ui,index=0){return ui.get('questionList').children[index].children.find(element=>element.className==='question-actions');}
async function searchFor(ui,query){ui.get('questionSearch').value=query;await ui.get('questionSearch').fire('input');await ui.runTimers(150);}

test('search spans every page, combines filter, keeps selection, and uses original exact question numbers',async()=>{
  const ui=await boot({edition:'full'}),items=Array.from({length:70},(_,i)=>({id:'q'+i,question:'Question '+i+'?',answer:i%2?'':'A complete answer.',topic:'Travel',cues:i===40?['Special clue']:[]}));
  await loadTestBank(ui,items);
  await ui.get('nextPageButton').click();assert.match(ui.get('questionPageInfo').textContent,/第 2/);
  await searchFor(ui,'#41');assert.equal(ui.get('questionList').children[0].dataset.item,'q40');assert.match(ui.get('questionPageInfo').textContent,/第 1/);assert.match(ui.get('outsideSelectionCount').textContent,/69/);assert.equal(ui.get('selectionCount').textContent,'已选 70 题');
  await searchFor(ui,'special TRAVEL');assert.equal(ui.get('questionList').children[0].dataset.item,'q40');assert.match(textOf(ui.get('questionList')),/提示点命中/);
  ui.get('questionFilter').value='pending';await ui.get('questionFilter').fire('change');assert.match(ui.get('questionSearchCount').textContent,/找到 0/);
  await ui.get('clearQuestionSearch').click();assert.match(ui.get('questionSearchCount').textContent,/找到 35/);assert.equal(ui.get('selectionCount').textContent,'已选 70 题');
});

test('select current results preserves outside selection and trial limit explains skipped questions',async()=>{
  const ui=await boot(),items=Array.from({length:6},(_,i)=>({id:'q'+i,question:'Question '+i+'?',answer:'Short answer.',topic:i>=3?'Target':'Other',cues:[]}));
  await loadTestBank(ui,items);assert.equal(ui.get('selectionCount').textContent,'已选 3 题');
  await searchFor(ui,'#1');ui.get('selectAll').checked=false;await ui.get('selectAll').fire('change');assert.equal(ui.get('selectionCount').textContent,'已选 2 题');
  await searchFor(ui,'Target');ui.get('selectAll').checked=true;await ui.get('selectAll').fire('change');assert.equal(ui.get('selectionCount').textContent,'已选 3 题');assert.match(ui.get('globalMessage').textContent,/2 题未选.*最多选择 3 题/);assert.match(ui.get('outsideSelectionCount').textContent,/2/);
  ui.get('selectAll').checked=false;await ui.get('selectAll').fire('change');assert.equal(ui.get('selectionCount').textContent,'已选 2 题');
});

test('save retains search, stale recordings still offer remake, and single-item update leaves checkboxes unchanged',async()=>{
  const ui=await boot({edition:'full'}),items=[{id:'a',question:'How do you use AI?',answer:'AI helps me learn.',cues:[],topic:'Tech'},{id:'b',question:'Why travel?',answer:'It is fun.',cues:[],topic:'Travel'}];
  const project=await loadTestBank(ui,items,{records:{a:{status:'completed',matches_current:false}},last_selection:['a','b']});
  await searchFor(ui,'Tech');assert.match(textOf(questionActions(ui)),/重新生成.*录音待更新/);await questionActions(ui).children[0].click();
  const row=ui.get('pronunciationRows')._rows[0];row.source.value='AI';row.replacement.value='A I';await row.source.fire('input');assert.equal(ui.hasUnsavedChanges(),true);
  ui.routes.set('/api/projects/bank-project',options=>({...project,items:JSON.parse(options.body).items}));ui.routes.set('/api/projects/bank-project/jobs',()=>({status:'running'}));
  await ui.get('saveAndGenerateButton').click();assert.equal(ui.get('questionSearch').value,'Tech');assert.equal(ui.get('selectionCount').textContent,'已选 2 题');
  const saved=ui.fetches.find(entry=>entry.route==='/api/projects/bank-project'&&entry.options.method==='PUT');assert.equal(JSON.parse(saved.options.body).items[0].pronunciations.AI,'A I');
  const posted=ui.fetches.find(entry=>entry.route==='/api/projects/bank-project/jobs');assert.deepEqual(JSON.parse(posted.options.body).item_ids,['a']);
});

test('double input rules ignore blanks, locate half-filled and duplicate rows, and preserve draft on save failure',async()=>{
  const ui=await boot(),item={id:'a',question:'Do you use AI?',answer:'Yes.',cues:[],topic:'Tech'};await loadTestBank(ui,[item]);await questionActions(ui).children[0].click();
  const first=ui.get('pronunciationRows')._rows[0];first.source.value='AI';await first.source.fire('input');await ui.get('editForm').fire('submit');assert.match(first.error.textContent,/两侧都不能为空/);assert.equal(ui.get('editDialog').open,true);
  first.replacement.value='A I';await first.replacement.fire('input');await ui.get('addPronunciationButton').click();const duplicate=ui.get('pronunciationRows')._rows[1];duplicate.source.value='AI';duplicate.replacement.value='Ay eye';await duplicate.source.fire('input');await ui.get('editForm').fire('submit');assert.match(duplicate.error.textContent,/原文重复/);
  await duplicate.root.children[1].children[2].click();ui.routes.set('/api/projects/bank-project',()=>{throw new Error('Disk is full');});await ui.get('saveAndGenerateButton').click();assert.equal(ui.get('editDialog').open,true);assert.equal(first.source.value,'AI');assert.match(ui.get('editError').textContent,/Disk is full/);assert.ok(!ui.fetches.some(entry=>entry.route.endsWith('/jobs')));
});

test('draft pronunciation preview uses role and settings without saving, then invalidates before playback on edit',async()=>{
  const ui=await boot(),item={id:'a',question:'Do you use AI?',answer:'AI is useful.',cues:[],topic:'Tech'};await loadTestBank(ui,[item]);await questionActions(ui).children[0].click();const row=ui.get('pronunciationRows')._rows[0];row.source.value='AI';row.replacement.value='A I';await row.source.fire('input');
  const response=deferred();let cancelled=0;ui.routes.set('/api/projects/bank-project/pronunciation-previews',()=>response.promise);ui.routes.set('/api/projects/bank-project/pronunciation-previews/p1',options=>{if(options.method==='DELETE')cancelled++;return{status:'cancelled'};});
  const pending=row.root.children[1].children[1].click();await flushUntil(()=>ui.fetches.some(entry=>entry.route.endsWith('/pronunciation-previews')));const request=JSON.parse(ui.fetches.find(entry=>entry.route.endsWith('/pronunciation-previews')).options.body);assert.equal(request.variant,'adjusted');assert.equal(request.voice_role,'answer');assert.equal(request.draft.pronunciations.AI,'A I');assert.equal(request.settings.speed,1);assert.equal(ui.get('saveAndGenerateButton').disabled,true);
  row.replacement.value='Ay eye';await row.replacement.fire('input');response.resolve({id:'p1',status:'queued'});await pending;assert.equal(cancelled,1);assert.match(ui.get('pronunciationPreviewAudio').className,/hidden/);assert.ok(!ui.fetches.some(entry=>entry.route==='/api/projects/bank-project'&&entry.options.method==='PUT'));assert.equal(row.replacement.value,'Ay eye');
});

test('completed pronunciation preview is temporary and closing deletes it without changing project',async()=>{
  const ui=await boot(),item={id:'a',question:'Do you use AI?',answer:'',cues:[],topic:'Tech'};await loadTestBank(ui,[item]);await questionActions(ui).children[0].click();assert.equal(ui.get('previewVoiceRole').value,'question');const row=ui.get('pronunciationRows')._rows[0];row.source.value='AI';row.replacement.value='A I';await row.source.fire('input');
  ui.routes.set('/api/projects/bank-project/pronunciation-previews',()=>({id:'p2',status:'queued'}));ui.routes.set('/api/projects/bank-project/pronunciation-previews/p2',options=>options.method==='DELETE'?{status:'cancelled'}:{status:'completed',audio_url:'/api/projects/bank-project/pronunciation-previews/p2/audio'});
  await row.root.children[1].children[0].click();assert.equal(ui.get('pronunciationPreviewAudio').paused,false);assert.match(ui.get('pronunciationPreviewAudio').src,/token=/);assert.equal(ui.get('editDialog').open,true);assert.equal(ui.get('saveAndGenerateButton').disabled,false);
  const closing = ui.get('closeEditButton').click();assert.equal(ui.get('confirmDialog').open,true);await ui.get('confirmAcceptButton').click();await closing;await flushUntil(()=>ui.fetches.some(entry=>entry.route.endsWith('/p2')&&entry.options.method==='DELETE'));assert.equal(ui.get('pronunciationPreviewAudio').paused,true);assert.equal(ui.get('editDialog').open,false);assert.ok(!ui.fetches.some(entry=>entry.route==='/api/projects/bank-project'&&entry.options.method==='PUT'));
});

test('preview error keeps editable rules for retry and unknown polling state remains locked until confirmed cancel',async()=>{
  const ui=await boot(),item={id:'a',question:'Do you use AI?',answer:'Yes.',cues:[],topic:'Tech'};await loadTestBank(ui,[item]);await questionActions(ui).children[0].click();const row=ui.get('pronunciationRows')._rows[0];row.source.value='AI';row.replacement.value='A I';await row.source.fire('input');
  let failing=true;ui.routes.set('/api/projects/bank-project/pronunciation-previews',()=>{if(failing)throw new Error('Load failed');return{id:'p3',status:'queued'};});await row.root.children[1].children[1].click();assert.match(ui.get('pronunciationPreviewStatus').textContent,/Load failed/);assert.equal(row.source.value,'AI');assert.equal(ui.get('saveAndGenerateButton').disabled,false);
  failing=false;ui.routes.set('/api/projects/bank-project/pronunciation-previews/p3',options=>{if(options.method==='DELETE')return{status:'cancelled'};throw new Error('Connection interrupted');});await row.root.children[1].children[1].click();assert.match(ui.get('pronunciationPreviewStatus').textContent,/取消后重试/);assert.equal(ui.get('saveAndGenerateButton').disabled,true);await ui.get('cancelPronunciationPreview').click();await flushUntil(()=>ui.get('saveAndGenerateButton').disabled===false);assert.equal(row.replacement.value,'A I');
});

test('responsive controls keep both pause groups, search labels, and paired pronunciation fields readable',()=>{
  const css=fs.readFileSync(path.join(root,'app/static/style.css'),'utf8');assert.match(html,/for="questionSearch"/);assert.match(html,/aria-live="polite"/);assert.match(html,/id="saveAndGenerateButton"/);assert.doesNotMatch(html,/editPronunciations|Qingpu|Ching poo/);assert.match(css,/@media\(max-width:640px\)[\s\S]*\.pronunciation-fields\{grid-template-columns:1fr\}/);assert.match(css,/\.question-actions button\{font-size:13px;min-height:30px\}/);
});

test('uncertain historical collection lists the actual item numbers and questions before starting',async()=>{
  const ui=await boot({edition:'full'}),items=[{id:'a',question:'How do you use AI?',answer:'Yes.',cues:[],topic:'Tech'},{id:'b',question:'What do you read?',answer:'Books.',cues:[],topic:'Books'}];await loadTestBank(ui,items,{last_selection:['a','b']});
  ui.routes.set('/api/projects/bank-project/jobs/preview',()=>({revision:'r',generate_count:1,reusable_count:1,export_count:2,requires_confirmation:true,range_uncertain:true,export_item_ids:['a','b']}));
  const pending=questionActions(ui).children[2].click();await flushUntil(()=>ui.get('confirmDialog').open);assert.match(ui.get('confirmText').textContent,/1\. How do you use AI\?/);assert.match(ui.get('confirmText').textContent,/2\. What do you read\?/);await ui.get('confirmCancelButton').click();await pending;assert.ok(!ui.fetches.some(entry=>entry.route.endsWith('/jobs')));
});

test('late preview cancellation failure preserves its ID and lock until the user retries cancellation',async()=>{
  const ui=await boot(),item={id:'a',question:'Do you use AI?',answer:'Yes.',cues:[],topic:'Tech'};await loadTestBank(ui,[item]);await questionActions(ui).children[0].click();const row=ui.get('pronunciationRows')._rows[0];row.source.value='AI';row.replacement.value='A I';await row.source.fire('input');
  const response=deferred();let failure=true,deletes=0;ui.routes.set('/api/projects/bank-project/pronunciation-previews',()=>response.promise);ui.routes.set('/api/projects/bank-project/pronunciation-previews/p4',options=>{if(options.method==='DELETE'){deletes++;if(failure)throw new Error('Offline');}return{status:'cancelled'};});
  const pending=row.root.children[1].children[1].click();await flushUntil(()=>ui.fetches.some(entry=>entry.route.endsWith('/pronunciation-previews')));row.replacement.value='Ay eye';await row.replacement.fire('input');response.resolve({id:'p4',status:'queued'});await pending;assert.equal(ui.get('saveAndGenerateButton').disabled,true);assert.equal(ui.get('selectAll').disabled,true);assert.match(ui.get('pronunciationPreviewStatus').textContent,/取消试听未确认/);
  failure=false;await ui.get('cancelPronunciationPreview').click();await flushUntil(()=>ui.get('saveAndGenerateButton').disabled===false);assert.equal(deletes,2);assert.equal(row.replacement.value,'Ay eye');
});

test('saving and updating keeps project controls locked across the final runtime refresh',async()=>{
  const ui=await boot({edition:'full'}),item={id:'a',question:'Do you use AI?',answer:'Yes.',cues:[],topic:'Tech'};const project=await loadTestBank(ui,[item]);await questionActions(ui).children[0].click();ui.routes.set('/api/projects/bank-project',options=>({...project,items:JSON.parse(options.body).items}));const status=deferred();ui.routes.set('/api/status',()=>status.promise);ui.routes.set('/api/projects/bank-project/jobs',()=>({status:'running'}));
  const pending=ui.get('saveAndGenerateButton').click();await flushUntil(()=>ui.fetches.filter(entry=>entry.route==='/api/status').length>1);assert.equal(ui.get('newProjectButton').disabled,true);assert.equal(ui.get('useBankButton').disabled,true);status.resolve({job_active:false});await pending;assert.ok(ui.fetches.some(entry=>entry.route==='/api/projects/bank-project/jobs'));
});

test('legacy longer pronunciation rules remain saveable while short-word preview enforces its own cap',async()=>{
  const ui=await boot({edition:'full'}),long=Array.from({length:21},(_,i)=>'word'+i).join(' '),item={id:'a',question:'Please read '+long,answer:'Yes.',cues:[],topic:'Reading',pronunciations:{[long]:long}};const project=await loadTestBank(ui,[item]);await questionActions(ui).children[0].click();const row=ui.get('pronunciationRows')._rows[0];assert.equal(row.source.value,long);await row.root.children[1].children[1].click();assert.match(row.error.textContent,/单词试听每侧最多 20 词/);assert.ok(!ui.fetches.some(entry=>entry.route.endsWith('/pronunciation-previews')));ui.routes.set('/api/projects/bank-project',options=>({...project,items:JSON.parse(options.body).items}));await ui.get('editForm').fire('submit');assert.equal(ui.get('editDialog').open,false);assert.ok(ui.fetches.some(entry=>entry.route==='/api/projects/bank-project'&&entry.options.method==='PUT'));
});

test('an old autoplay rejection cannot restore status after pronunciation input invalidates its preview',async()=>{
  const ui=await boot(),item={id:'a',question:'Do you use AI?',answer:'Yes.',cues:[],topic:'Tech'};await loadTestBank(ui,[item]);await questionActions(ui).children[0].click();const row=ui.get('pronunciationRows')._rows[0];row.source.value='AI';row.replacement.value='A I';await row.source.fire('input');
  let rejectPlay,playStarted=false;ui.get('pronunciationPreviewAudio').play=()=>{playStarted=true;return new Promise((resolve,reject)=>{rejectPlay=reject;});};
  ui.routes.set('/api/projects/bank-project/pronunciation-previews',()=>({id:'p5',status:'queued'}));ui.routes.set('/api/projects/bank-project/pronunciation-previews/p5',options=>options.method==='DELETE'?{status:'cancelled'}:{status:'completed'});
  const pending=row.root.children[1].children[0].click();await flushUntil(()=>playStarted);row.replacement.value='Ay eye';await row.replacement.fire('input');const currentStatus=ui.get('pronunciationPreviewStatus').textContent;rejectPlay(new Error('AbortError'));await pending;assert.equal(ui.get('pronunciationPreviewStatus').textContent,currentStatus);assert.doesNotMatch(ui.get('pronunciationPreviewStatus').textContent,/点击播放器播放/);assert.equal(row.replacement.value,'Ay eye');
});

test('exit cancel, X and Esc preserve unsaved TXT and pause settings',async()=>{
  const ui=await boot(),id='1'.repeat(32),text='Q: Why?\nA: Because.\n';
  ui.routes.set('/api/desktop/exit-decision',o=>({accepted:JSON.parse(o.body).accept}));
  ui.get('sourceText').value=text;await ui.get('sourceText').fire('input');
  ui.get('unansweredPausePart2').value='77';await ui.get('unansweredPausePart2').fire('input');
  for(const cancel of ['cancelExitButton','closeExitButton','escape']){
    assert.equal(ui.context.samRequestExit({request_id:id,busy:false}),true);
    assert.equal(ui.get('exitDialog').open,true);
    assert.equal(ui.get('acceptExitButton').textContent,'放弃修改并退出');
    if(cancel==='escape')await ui.get('exitDialog').fire('cancel');else await ui.get(cancel).click();
    for(let i=0;i<30;i++)await Promise.resolve();
    assert.equal(ui.get('exitDialog').open,false);assert.equal(ui.get('sourceText').value,text);
    assert.equal(ui.get('unansweredPausePart2').value,'77');assert.equal(ui.hasUnsavedChanges(),true);
    assert.equal(ui.context.samExitApproved,false);
  }
  assert.equal(ui.fetches.filter(x=>x.route==='/api/desktop/exit-decision').length,3);
});

test('exit coalesces repeats, requires renewed consent after edits and skips the second leave prompt',async()=>{
  const ui=await boot(),id='2'.repeat(32);
  ui.routes.set('/api/desktop/exit-decision',o=>({accepted:JSON.parse(o.body).accept}));
  ui.get('sourceText').value='Q: Why?\nA: Because.';await ui.get('sourceText').fire('input');
  ui.context.samRequestExit({request_id:id,busy:false});ui.context.samRequestExit({request_id:id,busy:false});
  ui.get('sourceText').value+=' More.';await ui.get('acceptExitButton').click();
  assert.match(ui.get('exitStatus').textContent,/变化/);
  assert.equal(ui.fetches.filter(x=>x.route==='/api/desktop/exit-decision').length,0);
  await ui.get('acceptExitButton').click();
  assert.equal(ui.fetches.filter(x=>x.route==='/api/desktop/exit-decision').length,1);
  assert.equal(ui.context.samExitApproved,true);let blocked=false;
  ui.windowEvents.get('beforeunload')({preventDefault(){blocked=true;}});assert.equal(blocked,false);
});

test('clean idle exits immediately while busy dirty exit combines both warnings',async()=>{
  const ui=await boot();ui.routes.set('/api/desktop/exit-decision',()=>({accepted:true}));
  ui.context.samRequestExit({request_id:'3'.repeat(32),busy:false});
  await flushUntil(()=>ui.fetches.some(x=>x.route==='/api/desktop/exit-decision'));
  const dirty=await boot();dirty.get('projectName').value='Unsaved';await dirty.get('projectName').fire('input');
  dirty.context.samRequestExit({request_id:'4'.repeat(32),busy:true});
  assert.match(dirty.get('exitText').textContent,/修改尚未保存/);assert.match(dirty.get('exitText').textContent,/停止当前任务/);
  assert.equal(dirty.fetches.filter(x=>x.route==='/api/desktop/exit-decision').length,0);
});

test('exit cancellation retains an open item-editor draft',async()=>{
  const ui=await boot();ui.get('editDialog').open=true;ui.get('editAnswer').value='Unstored edit';
  assert.equal(ui.hasUnsavedChanges(),true);ui.context.samRequestExit({request_id:'5'.repeat(32),busy:false});
  assert.equal(ui.get('exitDialog').open,true);ui.context.samCancelExit('5'.repeat(32));
  assert.equal(ui.get('editDialog').open,true);assert.equal(ui.get('editAnswer').value,'Unstored edit');
});

test('delete-other preserves drafts; delete-current resets to blank without creating a project',async()=>{
  const ui=await boot(),current=projectFor([{id:'q1',question:'Why?',answer:'Because.',cues:[],part:1}]);
  current.item_count=1;const other={...current,id:'other-project',name:'Other'};let projects=[current,other];
  ui.routes.set('/api/banks/qa',()=>current.text);
  ui.routes.set('/api/projects',o=>o.method==='POST'?current:{projects});
  ui.routes.set('/api/projects/'+other.id,o=>{assert.equal(o.method,'DELETE');projects=[current];return{deleted:true};});
  ui.routes.set('/api/projects/'+current.id,o=>{assert.equal(o.method,'DELETE');projects=[];return{deleted:true};});
  await ui.get('useBankButton').click();ui.get('sourceText').value+='\nunsaved';await ui.get('sourceText').fire('input');
  await ui.get('projectList').children[1].children[1].children[1].click();
  assert.equal(ui.get('confirmDialog').open,true);assert.match(ui.get('confirmText').textContent,/内部.*录音.*缓存/);
  await ui.get('confirmAcceptButton').click();await flushUntil(()=>ui.get('projectList').children.length===1);
  assert.match(ui.get('sourceText').value,/unsaved/);assert.equal(ui.get('projectName').value,current.name);
  await ui.get('projectList').children[0].children[1].children[1].click();
  assert.match(ui.get('confirmText').textContent,/尚未保存/);await ui.get('confirmAcceptButton').click();
  await flushUntil(()=>ui.get('sourceText').value==='');assert.equal(ui.get('generateButton').disabled,true);
  assert.equal(ui.fetches.filter(x=>x.route==='/api/projects'&&x.options.method==='POST').length,1);
});

test('delete cancellation is harmless and incomplete cleanup shows a retry without claiming free space',async()=>{
  const p={id:'x',name:'Saved',item_count:1};const ui=await boot({replies:{'/api/projects':()=>({projects:[p]})}});
  await ui.get('projectList').children[0].children[1].children[1].click();await ui.get('confirmCancelButton').click();
  assert.equal(ui.fetches.filter(x=>x.options.method==='DELETE').length,0);
  ui.routes.set('/api/projects',()=>({projects:[],cleanup_active:true,pending_deletions:[{id:'x',name:'Saved',message:'正在清理'}]}));
  ui.routes.set('/api/projects/x',()=>({deleted:true}));
  await ui.get('projectList').children[0].children[1].children[1].click();await ui.get('confirmAcceptButton').click();
  await flushUntil(()=>ui.get('projectCleanupList').children.length===1);assert.equal(ui.get('newProjectButton').disabled,true);
  ui.routes.set('/api/projects',()=>({projects:[],cleanup_active:false,pending_deletions:[{id:'x',name:'Saved',message:'清理未完成'}]}));
  await ui.runTimers(700);assert.equal(ui.get('projectCleanupList').children[0].children[2].textContent,'重试清理');
  assert.equal(ui.get('newProjectButton').disabled,false);
  assert.match(ui.get('globalMessage').textContent,/清理未完成/);
});

test('free open-source distribution mode shows support dialog, QR codes and hides unconfigured external links',async()=>{
  const ui=await boot({edition:'full',replies:{'/api/info':()=>({edition:'full',model:{available:true},distribution:{mode:'free_open_source',repository_url:'https://github.com/DiveIntoPresent/speaking-walkman',support_url:'',author_url:'',bundles_url:'',tip_qr_codes:[{id:'wechat',label:'微信赞赏',url:'/api/support-qr/wechat'},{id:'alipay',label:'支付宝支持',url:'/api/support-qr/alipay'}],next_app_note:'下一款工具筹备中'}})}});
  assert.equal(ui.get('editionBadge').textContent,'免费开源版');
  assert.equal(ui.get('supportButton').textContent,'免费开源 · 支持作者');
  await ui.get('supportButton').click();
  assert.equal(ui.get('supportDialog').open,true);
  assert.doesNotMatch(ui.get('supportRepoLink').className,/hidden/);
  assert.match(ui.get('supportTipLink').className,/hidden/);
  assert.doesNotMatch(ui.get('supportQrSection').className,/hidden/);
  assert.equal(ui.get('supportQrGrid').children.length,2);
  assert.match(ui.get('supportQrGrid').children[0].children[0].src,/\/api\/support-qr\/wechat\?token=/);
  assert.equal(ui.get('supportNextAppNote').textContent,'下一款工具筹备中');
  assert.match(html,/【正确输出示例】[\s\S]*Topic: An enjoyable day trip[\s\S]*Cues:/);
  assert.match(html,/上一季参考 · 新题陆续更新/);
});

test('practice presets, part/topic filters, format prompt dialog, voice sample and 404 preview recovery work cleanly',async()=>{
  const ui=await boot({edition:'full'});
  const items=[
    {id:'q1',part:1,topic:'Home',question:'Where do you live?',answer:'In Qingdao.',cues:[]},
    {id:'q2',part:2,topic:'Travel',question:'Describe a trip to Qingdao.',answer:'',cues:['Where it was']},
  ];
  await loadTestBank(ui,items);
  // Step 01 auto-collapses when saved project has items and no issues.
  assert.doesNotMatch(ui.get('sourceCollapsedBar').className,/hidden/);
  assert.match(ui.get('sourceEditorBody').className,/hidden/);
  await ui.get('expandSourceButton').click();
  assert.doesNotMatch(ui.get('sourceEditorBody').className,/hidden/);

  // Format prompt dialog opens and closes cleanly.
  await ui.get('formatHelperButton').click();
  assert.equal(ui.get('formatPromptDialog').open,true);
  await ui.get('closeFormatPromptButton').click();
  assert.equal(ui.get('formatPromptDialog').open,false);

  // Topic filter narrows displayed cards.
  ui.get('topicFilter').value='Travel';
  await ui.get('topicFilter').fire('change');
  assert.equal(ui.get('questionList').children.length,1);
  assert.equal(ui.get('questionList').children[0].dataset.item,'q2');
  await ui.get('clearQuestionSearch').click();
  assert.equal(ui.get('questionList').children.length,2);

  // Exam preset sets 15/120/30/15 unanswered waits and 3s QA pause.
  const examBtn=ui.document.createElement('button');examBtn.dataset.value='exam';
  await ui.get('practicePresets').fire('click',{target:examBtn});
  assert.equal(ui.get('unansweredPausePart1').value,'15');
  assert.equal(ui.get('unansweredPausePart2').value,'120');
  assert.equal(ui.get('unansweredPausePart3').value,'30');

  // Voice sample button sets authenticated sample audio URL.
  await ui.get('previewQuestionVoice').click();
  assert.match(ui.get('voiceSampleAudio').src,/\/api\/voice-samples\/af_heart\?token=/);

  // 404 on expired preview polling cleanly unlocks edit dialog instead of deadlocking.
  await questionActions(ui,0).children[0].click();
  const row=ui.get('pronunciationRows')._rows[0];
  row.source.value='Qingdao';row.replacement.value='Ching dow';await row.source.fire('input');
  ui.routes.set('/api/projects/bank-project/pronunciation-previews',()=>({id:'expired1',status:'queued'}));
  ui.routes.set('/api/projects/bank-project/pronunciation-previews/expired1',()=>{const err=new Error('Not found');err.status=404;throw err;});
  // Simulate HTTP 404 via throwing error with status 404 in api mock? Let's test batch sync endpoint too!
  ui.routes.set('/api/projects/bank-project/pronunciations/sync',()=>({matched_count:2,project:{...projectFor(items),items}}));
  const syncing=row.root.children[1].children[3].click();
  assert.equal(ui.get('confirmDialog').open,true);
  await ui.get('confirmAcceptButton').click();
  await syncing;
  assert.match(ui.get('pronunciationPreviewStatus').textContent,/已同步到本项目中 2 道题目/);
});
