"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const search = require("../app/static/search.js");
const player = require("../app/static/player.js");

// A small DOM/audio harness runs the shipped player directly. HTML injection is
// prohibited here so search rendering must use real text nodes and marks.
function environment(tracks, catalogueOptions = {}, withoutIds = []) {
  class Element {
    constructor(tag = "div") {
      this.tagName = tag.toUpperCase(); this.children = []; this.listeners = new Map();
      this.dataset = {}; this.hidden = false; this.disabled = false; this.value = "";
      this._text = ""; this.ownerDocument = document;
    }
    set innerHTML(_) { throw new Error("Search may not use innerHTML"); }
    get textContent() { return this._text + this.children.map(child => child.textContent).join(""); }
    set textContent(value) { this._text = String(value); this.children = []; }
    append(...children) { this.children.push(...children); }
    appendChild(child) { this.append(child); return child; }
    replaceChildren(...children) { this._text = ""; this.children = children; }
    addEventListener(name, callback) { this.listeners.set(name, callback); }
    dispatch(name) { const callback = this.listeners.get(name); if (callback) callback({target: this}); }
    focus() { this.focused = true; }
    querySelector(selector) { return this.children.find(child => child.className === selector.slice(1)); }
    getAttribute(name) { return this[name] ?? null; }
  }
  const document = {createElement: tag => new Element(tag), createTextNode: text => {
    const node = new Element("#text"); node.textContent = text; return node;
  }};
  const elements = Object.fromEntries(["catalogue", "audio", "lyric", "status", "track-search", "clear-search",
    "search-count", "search-empty", "empty-clear-search", "full", "parts", "part", "topic"].map(id => [id, new Element()]));
  for(const id of withoutIds)delete elements[id];
  const rows = tracks.map((track, index) => {
    const row = new Element("article"); row.dataset.trackIndex = String(index);
    for (const className of ["question-text", "search-excerpt"]) {
      const child = new Element("p"); child.className = className; row.append(child);
    }
    return row;
  });
  const seekButtons = tracks.map((_, index) => {const el = new Element("button"); el.dataset.seek = String(index); return el;});
  const itemButtons = tracks.map((_, index) => {const el = new Element("button"); el.dataset.item = String(index); return el;});
  document.getElementById = id => elements[id];
  document.querySelectorAll = selector => ({"[data-track-index]": rows, "[data-seek]": seekButtons, "[data-item]": itemButtons}[selector] || []);
  const segments = tracks.flatMap((track, index) => [{kind: "question", text: track.question,
    start_frame: track.start_frame, end_frame: track.start_frame + 24000, track: index}]);
  elements.catalogue.textContent = JSON.stringify({tracks, segments, full_mp3: "全集 #100%.mp3", ...catalogueOptions});
  const audio = elements.audio;
  audio.currentTime = 0; audio.loadCount = 0; audio.playCount = 0; audio.pauseCount = 0;
  audio.load = () => {audio.loadCount += 1;};
  audio.play = () => {audio.playCount += 1; return Promise.resolve();};
  audio.pause = () => {audio.pauseCount += 1;};
  const instance = player.create(document, search);
  function query(text) {elements["track-search"].value = text; elements["track-search"].dispatch("input");}
  return {elements, rows, seekButtons, itemButtons, audio, instance, query};
}

function tracks(count = 3) {
  return Array.from({length: count}, (_, index) => ({number: index + 1, id: "item-" + index,
    topic: index === 1 ? "旅行" : "城市", part: 1, question: "Question " + (index + 1) + "?",
    cues: index === 1 ? ["Where you travelled"] : [], answer: index === 2 ? "I prefer a café." : "A normal answer.",
    mp3: "tracks/" + index + " #100%.mp3", start_frame: index * 240000, duration_frames: 120000}));
}

test("filtering preserves original track indices and exact #18 routing", () => {
  const items = tracks(20), env = environment(items);
  env.query("#18");
  assert.deepEqual(env.rows.flatMap((row, index) => row.hidden ? [] : [index]), [17]);
  assert.equal(env.elements["search-count"].textContent, "显示 1 / 20 题");
  env.seekButtons[17].dispatch("click");
  assert.equal(env.audio.currentTime, items[17].start_frame / 24000);
  env.itemButtons[17].dispatch("click");
  assert.equal(env.instance.getState().item, 17);
  assert.equal(env.audio.src, "tracks/17%20%23100%25.mp3");
  env.audio.dispatch("loadedmetadata");
  env.audio.currentTime = .2; env.audio.dispatch("timeupdate");
  assert.equal(env.elements.lyric.textContent, items[17].question);
  assert.equal(items[17].start_frame, 4080000);
});

test("search does not load, pause, seek or interrupt a playing item hidden by the query", () => {
  const env = environment(tracks());
  env.itemButtons[2].dispatch("click"); env.audio.dispatch("loadedmetadata");
  env.audio.currentTime = .4; env.audio.dispatch("timeupdate");
  const before = [env.audio.src, env.audio.currentTime, env.audio.loadCount, env.audio.playCount, env.audio.pauseCount];
  env.query("旅行");
  assert.equal(env.rows[2].hidden, true);
  assert.match(env.elements.status.textContent, /第 3 题.*未显示/);
  assert.deepEqual([env.audio.src, env.audio.currentTime, env.audio.loadCount, env.audio.playCount, env.audio.pauseCount], before);
  assert.equal(env.elements.lyric.textContent, "Question 3?");
});

test("full collection playback and subtitle indices remain unchanged while searching", () => {
  const env = environment(tracks());
  env.audio.currentTime = 20.3; env.audio.dispatch("timeupdate");
  env.query("旅行");
  assert.equal(env.instance.getState().item, null);
  assert.equal(env.instance.getState().activeTrack, 2);
  assert.equal(env.audio.currentTime, 20.3);
  assert.equal(env.elements.lyric.textContent, "Question 3?");
  assert.match(env.elements.status.textContent, /全集播放.*第 3 题.*未显示/);
});

test("zero results can be cleared without changing playback", () => {
  const env = environment(tracks()); env.audio.currentTime = 12;
  env.query("no such text");
  assert.equal(env.elements["search-empty"].hidden, false);
  assert.ok(env.rows.every(row => row.hidden));
  env.elements["empty-clear-search"].dispatch("click");
  assert.ok(env.rows.every(row => !row.hidden));
  assert.equal(env.elements["track-search"].value, "");
  assert.equal(env.elements["search-empty"].hidden, true);
  assert.equal(env.elements["clear-search"].disabled, true);
  assert.equal(env.audio.currentTime, 12);
});

test("Chinese, multiple AND terms, NFC and case folding search every exported field", () => {
  const env = environment(tracks());
  env.query("旅行 TRAVELLED");
  assert.deepEqual(env.rows.map(row => !row.hidden), [false, true, false]);
  assert.match(env.rows[1].querySelector(".search-excerpt").textContent, /提示点：Where you travelled/);
  assert.ok(env.rows[1].querySelector(".search-excerpt").children.some(child => child.tagName === "MARK"));
  env.query("PREFER cafe\u0301");
  assert.deepEqual(env.rows.map(row => !row.hidden), [false, false, true]);
  assert.match(env.rows[2].querySelector(".search-excerpt").textContent, /答案：I prefer a café/);
  env.query("#0"); assert.ok(env.rows.every(row => row.hidden));
  env.query("#300"); assert.ok(env.rows.every(row => row.hidden));
});

test("legacy metadata without cues and answer remains searchable", () => {
  const old = tracks(2).map(({cues, answer, ...track}) => track);
  const env = environment(old); env.query("旅行");
  assert.deepEqual(env.rows.map(row => !row.hidden), [false, true]);
  assert.equal(env.rows[1].querySelector(".search-excerpt").hidden, true);
});

test("untrusted question and query are only text nodes or safe highlight marks", () => {
  const evil = '</script><img src=x onerror="alert(1)">';
  const items = tracks(1); items[0].question = evil; items[0].answer = evil;
  const env = environment(items); env.query(evil);
  assert.equal(env.rows[0].hidden, false);
  assert.equal(env.rows[0].querySelector(".question-text").textContent, evil);
  const tags = node => [node.tagName, ...node.children.flatMap(tags)];
  assert.ok(tags(env.rows[0]).every(tag => ["ARTICLE", "P", "SPAN", "MARK", "#TEXT"].includes(tag)));
});

test("a 1000-track catalogue filters without losing sequence", () => {
  const env = environment(tracks(1000));
  const start = performance.now(); env.query("#588"); const elapsed = performance.now() - start;
  assert.deepEqual(env.rows.flatMap((row, index) => row.hidden ? [] : [index]), [587]);
  assert.ok(elapsed < 1500, "1000-track filtering took " + elapsed + " ms");
  env.elements["clear-search"].dispatch("click");
  assert.equal(env.rows.filter(row => !row.hidden).length, 1000);
});

function parts(){return [{number:1,global_start_frame:0,duration_frames:480000,mp3:'parts/第一段 #100%.mp3'},
  {number:2,global_start_frame:480000,duration_frames:120000,mp3:'parts/第二段.mp3'}];}

test('parts-only catalogue initializes first part without requiring any full-file element',()=>{
  const env=environment(tracks(),{full_mp3:undefined,audio_parts:parts()},['full']);
  assert.equal(env.instance.getState().mode,'parts');assert.equal(env.instance.getState().partIndex,0);
  assert.equal(env.audio.src,'parts/%E7%AC%AC%E4%B8%80%E6%AE%B5%20%23100%25.mp3');
  assert.equal(env.elements.part.value,'0');assert.equal(env.audio.playCount,0);
  env.seekButtons[2].dispatch('click');assert.equal(env.audio.src,'parts/%E7%AC%AC%E4%BA%8C%E6%AE%B5.mp3');
  assert.equal(env.instance.getState().pending,0);env.audio.dispatch('loadedmetadata');
  env.audio.currentTime=.2;env.audio.dispatch('timeupdate');
  assert.equal(env.elements.lyric.textContent,'Question 3?');assert.equal(env.instance.getState().activeTrack,2);
});

test('part local seeks, global topic routing, and search keep their original question identities',()=>{
  const env=environment(tracks(),{full_mp3:undefined,audio_parts:parts()},['full']);
  env.seekButtons[1].dispatch('click');assert.equal(env.audio.currentTime,10);
  env.audio.currentTime=10.2;env.audio.dispatch('timeupdate');assert.equal(env.elements.lyric.textContent,'Question 2?');
  const before=[env.audio.src,env.audio.currentTime,env.audio.loadCount,env.audio.playCount];
  env.query('#3');assert.deepEqual([env.audio.src,env.audio.currentTime,env.audio.loadCount,env.audio.playCount],before);
  assert.match(env.elements.status.textContent,/第 2 题.*未显示/);
  env.elements.topic.value='480000';env.elements.topic.dispatch('change');env.audio.dispatch('loadedmetadata');
  assert.equal(env.instance.getState().partIndex,1);assert.equal(env.audio.currentTime,0);
  env.audio.currentTime=.2;env.audio.dispatch('timeupdate');assert.equal(env.elements.lyric.textContent,'Question 3?');
});

test('ended advances through parts once, resets local time, and stops after the last part',()=>{
  const env=environment(tracks(),{full_mp3:undefined,audio_parts:parts()},['full']);
  env.audio.dispatch('ended');assert.equal(env.instance.getState().partIndex,1);assert.equal(env.audio.loadCount,1);
  env.audio.dispatch('loadedmetadata');assert.equal(env.audio.currentTime,0);assert.equal(env.audio.playCount,1);
  env.audio.currentTime=4.9;env.audio.dispatch('timeupdate');env.audio.dispatch('ended');
  assert.equal(env.audio.loadCount,1);assert.equal(env.elements.lyric.textContent,'');assert.match(env.elements.status.textContent,/播放完成/);
});

test('both layouts can be selected explicitly and single-track playback does not auto-advance',()=>{
  const env=environment(tracks(),{audio_parts:parts()});
  assert.equal(env.instance.getState().mode,'parts');env.elements.full.dispatch('click');env.audio.dispatch('loadedmetadata');
  assert.equal(env.instance.getState().mode,'full');env.seekButtons[2].dispatch('click');assert.equal(env.audio.currentTime,20);
  env.elements.parts.dispatch('click');env.audio.dispatch('loadedmetadata');assert.equal(env.instance.getState().partIndex,0);
  env.elements.part.value='1';env.elements.part.dispatch('change');assert.equal(env.instance.getState().partIndex,1);
  env.itemButtons[1].dispatch('click');env.audio.dispatch('loadedmetadata');assert.equal(env.instance.getState().mode,'item');
  const loaded=env.audio.loadCount;env.audio.dispatch('ended');assert.equal(env.audio.loadCount,loaded);
});

test('rounding at a part boundary cannot display the next part subtitle before it loads',()=>{
  const env=environment(tracks(),{full_mp3:undefined,audio_parts:parts()},['full']);
  env.audio.currentTime=20.05;env.audio.dispatch('timeupdate');
  assert.equal(env.elements.lyric.textContent,'');assert.equal(env.instance.getState().activeTrack,1);
});
