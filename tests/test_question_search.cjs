"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const Search = require("../app/static/search.js");
const item = {question:"Do you use AI?", cues:["Where you tried it"], answer:"My café is in Shanghai.", topic:"科技"};
test("question search folds Unicode and case, combines every token, and covers all fields",()=>{
  assert.equal(Search.matches(item,18,"AI shanghai 科技"),true);
  assert.equal(Search.matches(item,18,"cafe\u0301 TRIED"),true);
  assert.equal(Search.matches(item,18,"AI Beijing"),false);
  assert.equal(Search.matches(item,18,"18"),true);
  assert.equal(Search.matches(item,18,"  "),true);
});
test("a single #number uses original question numbering exactly",()=>{
  assert.equal(Search.matches({...item,answer:"#18"},180,"#18"),false);
  assert.equal(Search.matches(item,18," #18 "),true);
  assert.equal(Search.matches(item,18,"#1"),false);
});
test("answer and cue hits supply readable excerpts without changing source",()=>{
  assert.deepEqual(Search.excerpt(item,"SHANGHAI"),{text:item.answer,field:"答案"});
  assert.deepEqual(Search.excerpt(item,"tried"),{text:item.cues[0],field:"提示点"});
  assert.equal(Search.excerpt(item,"#18"),null);
  assert.equal(Search.excerpt(item,"科技"),null);
});
test("highlight builds safe text nodes even for HTML-looking text and regex punctuation",()=>{
  const document={createElement:tag=>({tagName:tag,textContent:"",children:[],append(child){this.children.push(child);}})};
  const root=document.createElement("div");root.ownerDocument=document;
  Search.appendHighlight(root,'<img src=x onerror=alert(1)> A.I. [x]',"<img A.I. [x]");
  assert.equal(root.children.map(child=>child.textContent).join(""),'<img src=x onerror=alert(1)> A.I. [x]');
  assert.equal(root.children.filter(child=>child.tagName==="mark").length,3);
  assert.ok(root.children.every(child=>["span","mark"].includes(child.tagName)));
});
test("588 and 1000 item searches retain original identity and complete promptly",()=>{
  for(const count of [588,1000]){const items=Array.from({length:count},(_,i)=>({...item,id:i,answer:i%2?"Shanghai":"Hangzhou"}));const start=performance.now(),result=items.filter((entry,index)=>Search.matches(entry,index+1,"shanghai"));assert.equal(result.length,Math.floor(count/2));assert.equal(result[0],items[1]);assert.ok(performance.now()-start<1000);}
});
