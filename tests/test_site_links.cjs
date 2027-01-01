"use strict";
const assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path"),vm=require("node:vm"),test=require("node:test");
const script=fs.readFileSync(path.join(__dirname,"../website/assets/site.js"),"utf8");
async function render(url,{inline=true,base="file:///C:/preview/tools/speaking-audio-maker/index.html"}={}){
  const elements=new Map(["installer","releaseMeta","hashes","releaseNotes"].map(id=>[id,{textContent:"",disabled:true,classList:{remove(){this.removed=true;}},removeAttribute(){this.disabled=false;}}]));
  const data={version:"1.0.0rc1",date:"2026-10-24",installer_size_mib:400,files:{installer:{url,name:"setup.exe",sha256:"a".repeat(64)}},notes:"<script>plain text</script>"};
  const fetched=[];const context={URL,document:{baseURI:base,getElementById:id=>elements.get(id)},window:{},fetch:async url=>{fetched.push(String(url));return {ok:true,json:async()=>data};}};
  if(inline)context.window.SAM_RELEASE=data;
  await vm.runInNewContext(script,context);return {link:elements.get("installer"),fetched,elements};
}
test("file preview consumes generated inline metadata and relative downloads without network",async()=>{
  const result=await render("downloads/setup.exe");assert.equal(result.link.href,"file:///C:/preview/downloads/setup.exe");assert.equal(result.link.disabled,false);assert.deepEqual(result.fetched,[]);
});
test("absolute HTTPS R2 links are not prefixed with the website path",async()=>{
  const result=await render("https://downloads.example.test/v1/setup.exe");assert.equal(result.link.href,"https://downloads.example.test/v1/setup.exe");assert.equal(result.link.disabled,false);
});
test("HTTP preview fetches site-root metadata when no inline copy exists",async()=>{
  const result=await render("downloads/setup.exe",{inline:false,base:"http://localhost:9010/tools/speaking-audio-maker/"});assert.deepEqual(result.fetched,["http://localhost:9010/release.json"]);assert.equal(result.link.href,"http://localhost:9010/downloads/setup.exe");
});
for(const url of ["file:///C:/private/secret.txt","C:/private/secret.txt","../private/secret.txt","/private/secret.txt","\\\\server\\share\\file","//external.test/file","javascript:alert(1)","data:text/html,x","https://user:secret@example.test/file","http://example.test/setup.exe"])
  test("invalid download URL remains unavailable: "+url,async()=>{const result=await render(url);assert.equal(result.link.href,undefined);assert.equal(result.link.disabled,true);});
test("notes stay plain text",async()=>{const result=await render("downloads/setup.exe");assert.equal(result.elements.get("releaseNotes").textContent,"<script>plain text</script>");});
test("production release hides preview suffix and validates optional HTTPS external links and tip QR codes",async()=>{
  const ids=["installer","releaseMeta","hashes","releaseNotes","mirrorInstaller","supportLink","siteFooterNote","siteQrSection","siteQrGrid"];
  const elements=new Map(ids.map(id=>{const el={textContent:"",disabled:true,children:[],hidden:["mirrorInstaller","supportLink","siteQrSection"].includes(id),removeAttribute(){el.disabled=false;},replaceChildren(...c){el.children=c;},append(...c){el.children.push(...c);}};el.classList={remove(c){if(c==="hidden")el.hidden=false;},add(c){if(c==="hidden")el.hidden=true;}};return[id,el];}));
  const data={version:"1.0.0",date:"2026-12-27",preview_only:false,installer_size_mib:410,mirror_url:"https://mirror.example.test/pkg",support_url:"http://insecure.example.test/tip",tip_qr_codes:[{id:"wechat",label:"微信赞赏",url:"assets/support/wechat-tip.jpg"},{id:"alipay",label:"bad",url:"../secret.png"}],files:{installer:{url:"https://downloads.example.test/setup.exe",name:"setup.exe",sha256:"b".repeat(64)},evilId:{url:"https://evil.example.test/x",name:"x",sha256:"c".repeat(64)}},notes:"正式版"};
  const makeEl=tag=>({tagName:tag,children:[],append(...c){this.children.push(...c);}});
  const context={URL,document:{baseURI:"https://site.example.test/tools/speaking-audio-maker/index.html",getElementById:id=>elements.get(id),createElement:makeEl},window:{SAM_RELEASE:data},fetch:async()=>{throw new Error("no fetch");}};
  await vm.runInNewContext(script,context);
  assert.match(elements.get("releaseMeta").textContent,/1\.0\.0 免费开源正式版/);
  assert.doesNotMatch(elements.get("releaseMeta").textContent,/本地预览/);
  assert.equal(elements.get("mirrorInstaller").href,"https://mirror.example.test/pkg");
  assert.equal(elements.get("mirrorInstaller").hidden,false);
  assert.equal(elements.get("supportLink").href,undefined);
  assert.equal(elements.get("supportLink").hidden,true);
  assert.equal(elements.get("siteQrSection").hidden,false);
  assert.equal(elements.get("siteQrGrid").children.length,1);
  assert.equal(elements.get("siteQrGrid").children[0].children[0].src,"https://site.example.test/assets/support/wechat-tip.jpg");
});
