"use strict";

(() => {
  const $ = id => document.getElementById(id);
  const helpAssets = {example:""};
  const sourceEditor = window.SourceEditor.create($("sourceText"),$("sourceGutter"),$("sourceMirror"));
  const state = {info:null,project:null,items:[],selected:new Set(),banks:[],bankNotice:"",sourceDirty:false,settingsDirty:false,exportDirty:false,busy:false,job:null,poll:null,editId:null,speed:1,pause:1,page:0,summaryItems:[],summaryPage:0,summarySource:"",runtime:null,runtimePoll:null,migrationSource:null,searchQuery:"",searchTimer:null,partFilter:"all",topicFilter:"",sourceCollapsed:false,previewSerial:0,previewId:null,previewProjectId:null,previewPoll:null,previewPending:false,previewRequest:null,previewCancel:null,editSaving:false,updatesPoll:null,updatesPollCount:0,cancelInFlight:false,previousFocus:null,dragDepth:0,exportFolderSaving:false};
  const PAGE_SIZE = 25;
  state.cleanupActive=false;state.cleanupPoll=null;state.exitPending=null;
  const spokenUsage = new Map();
  function usageFingerprint(item){return JSON.stringify([normalize(item.question),(item.cues||[]).map(normalize),normalize(item.answer),Object.entries(item.pronunciations||{}).sort(([a],[b])=>a.localeCompare(b))]);}
  function rememberSpokenUsage(project,{reset=false}={}){if(reset)spokenUsage.clear();for(const item of project.items||[]){const usage=project.item_usage?.[item.id];if(usage?.adjusted)spokenUsage.set(usageFingerprint(item),usage.adjusted);}if(spokenUsage.size>2000)spokenUsage.clear();}
  let editSnapshot = "";
  function editValues(){return JSON.stringify([["editTopic","editPart","editQuestion","editCues","editAnswer"].map(id=>$(id).value),pronunciationRows().map(row=>[row.source.value,row.replacement.value])]);}
  // Read-only native close guard; no data or filesystem operations are exposed.
  window.samHasUnsavedChanges = () => Boolean(state.sourceDirty || state.settingsDirty || state.exportDirty || ($("editDialog").open && editValues() !== editSnapshot) || repair.hasUnsavedChanges());
  const UNANSWERED_PAUSES = [["part1","unansweredPausePart1","Part 1"],["part2","unansweredPausePart2","Part 2"],["part3","unansweredPausePart3","Part 3"],["unclassified","unansweredPauseUnclassified","未分类"]];
  const urlToken = new URLSearchParams(location.search).get("token");
  if (urlToken) {
    sessionStorage.setItem("sam-token",urlToken);
    try {
      const clean = new URL(location.href || (location.origin + "/" + location.search));
      if (clean.searchParams.has("token")) {
        clean.searchParams.delete("token");
        window.history?.replaceState?.(null,"",clean.pathname+clean.search+clean.hash);
      }
    } catch {}
  }
  const token = urlToken || sessionStorage.getItem("sam-token") || "";

  function safeHttpsUrl(value){try{const u=new URL(String(value||"").trim());return u.protocol==="https:"&&!u.username&&!u.password?u.href:"";}catch{return "";}}
  function node(tag,className,text) {const el=document.createElement(tag);if(className)el.className=className;if(text!==undefined)el.textContent=String(text);return el;}
  function show(el,visible=true) {el.classList.toggle("hidden",!visible);}
  function message(text,type="") {const el=$("globalMessage");el.textContent=text;el.className="notice"+(type?" "+type:"");show(el,!!text);}
  function mediaUrl(path) {const u=new URL(path,location.origin);u.searchParams.set("token",token);return u.href;}
  function formatApiDetail(detail,status){
    if(typeof detail==="string")return detail;
    if(Array.isArray(detail)){
      const parts=detail.map(entry=>{if(typeof entry==="string")return entry;if(entry&&typeof entry==="object"){const field=Array.isArray(entry.loc)?entry.loc.filter(p=>p!=="body").join("."):"";return(field?field+"：":"")+(entry.msg||entry.message||"输入无效");}return "";}).filter(Boolean);
      return parts.length?parts.join("；"):`输入格式有误（${status}）`;
    }
    if(detail&&typeof detail==="object")return detail.message||JSON.stringify(detail);
    return `请求失败（${status}）`;
  }
  async function api(path,options={}) {
    const headers={"X-App-Token":token,...(options.body?{"Content-Type":"application/json"}:{}),...(options.headers||{})};
    const response=await fetch(path,{...options,headers,cache:"no-store"});
    let data;try{data=await response.json();}catch{data={};}
    if(!response.ok){const detail=data.detail??data.error??data.message;const err=new Error(formatApiDetail(detail,response.status));err.data=data;err.status=response.status;throw err;}
    return data;
  }
  function report(err) {message(err.message||String(err),"error");if(err.data){const d=typeof err.data.detail==="object"&&!Array.isArray(err.data.detail)?err.data.detail:err.data;if(d&&d.issues)renderIssues(d.issues);}}
  function downloadBlob(name,blob){const u=URL.createObjectURL(blob);const a=node("a");a.href=u;a.download=name;document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(u),120000);}
  function download(name,text){downloadBlob(name,new Blob(["\ufeff",text.replace(/^\uFEFF/,"")],{type:"text/plain;charset=utf-8"}));}
  function stopAudioElement(audio){if(!audio)return;audio.pause?.();audio.removeAttribute?.("src");audio.src="";audio.load?.();}
  function isRunning() {return !!state.job&&["queued","benchmarking","loading","running","cancelling","exporting","pending"].includes(state.job.status);}
  function setBusy(value) {
    state.busy=value;
    const locked=value||isRunning()||!!state.runtime?.job_active||state.previewPending||state.cleanupActive,invalid=unansweredPauseErrors().length>0||exportOptionsErrors().length>0;
    for(const id of ["previewButton","saveButton","newProjectButton","useBankButton","exampleButton","questionVoice","answerVoice","includeFull","includeSegments",...UNANSWERED_PAUSES.map(([,id])=>id)])$(id).disabled=locked||(id==="saveButton"&&invalid)||(id==="useBankButton"&&!state.banks.length)||(id==="exampleButton"&&!helpAssets.example);
    for(const id of ["speedOptions","pauseOptions","practicePresets"])for(const button of $(id).querySelectorAll("button"))button.disabled=locked;
    $("generateButton").disabled=locked||invalid||!state.project||!state.selected.size||state.sourceDirty||!!selectionUsage().errs.length;
    for(const id of ["migrationButton","importMigrationButton"])$(id).disabled=locked||(id==="importMigrationButton"&&!state.migrationSource);
    $("saveExportFolderButton").disabled=locked||state.exportFolderSaving;
    $("emptyUseBankButton").disabled=locked||!state.banks.length;$("emptyExampleButton").disabled=locked||!helpAssets.example;$("emptyUploadButton").disabled=locked;
    if($("editDialog").open)renderPreviewLocks();
    for(const button of $("questionList").querySelectorAll("button"))if(button.dataset.lockable)button.disabled=locked||button.dataset.unavailable==="true";
    for(const input of $("questionList").querySelectorAll("input"))input.disabled=locked||input.dataset.unavailable==="true";
    for(const button of $('projectList').querySelectorAll('button'))button.disabled=locked;
    for(const button of $('projectCleanupList').querySelectorAll('button'))button.disabled=locked;
    syncSelectAll();
  }
  let confirmResolve=null;
  function confirmAction(text,title="确认操作",accept="继续"){if(confirmResolve)return Promise.resolve(false);$("confirmHeading").textContent=title;$("confirmText").textContent=text;$("confirmAcceptButton").textContent=accept;$("confirmDialog").showModal();return new Promise(resolve=>{confirmResolve=resolve;});}
  function settleConfirm(value){const resolve=confirmResolve;confirmResolve=null;$("confirmDialog").close();resolve?.(value);}
  $("confirmAcceptButton").addEventListener("click",()=>settleConfirm(true));$("confirmCancelButton").addEventListener("click",()=>settleConfirm(false));$("confirmDialog").addEventListener("cancel",e=>{e.preventDefault();settleConfirm(false);});
  function exitSnapshot(){return JSON.stringify([$('sourceText').value,$('projectName').value,generationInputsSnapshot(),$('editDialog').open?editValues():null,$('repairDialog').open?$('repairText').value:null]);}
  function renderExit(payload){
    const dirty=window.samHasUnsavedChanges(),busy=payload.busy||isRunning()||state.previewPending||state.cleanupActive;
    state.exitPending={...payload,snapshot:exitSnapshot(),submitting:false};
    if(!dirty&&!busy){submitExit(true);return;}
    state.previousFocus=document.activeElement;
    $('exitHeading').textContent=dirty?'尚未保存修改':'退出软件';
    $('exitText').textContent=[dirty?'当前修改尚未保存，退出将放弃这些修改。':'',busy?'退出会停止当前任务，已完成进度保留；未完成的清理可下次继续。':''].filter(Boolean).join('\n');
    $('exitStatus').textContent='';$('acceptExitButton').textContent=dirty?'放弃修改并退出':'停止任务并退出';
    for(const id of ['acceptExitButton','cancelExitButton','closeExitButton'])$(id).disabled=false;
    if(!$('exitDialog').open)$('exitDialog').showModal();
    $('cancelExitButton').focus();
  }
  window.samRequestExit=payload=>{
    try{if(!payload||typeof payload.request_id!=='string')return false;
      if(state.exitPending?.request_id===payload.request_id&&$('exitDialog').open)return true;
      renderExit(payload);return true;
    }catch{return false;}
  };
  window.samCancelExit=requestId=>{if(state.exitPending?.request_id===requestId){state.exitPending=null;window.samExitApproved=false;if($('exitDialog').open)$('exitDialog').close();}};
  async function submitExit(accept){
    const pending=state.exitPending;if(!pending||pending.submitting)return;
    if(accept&&pending.snapshot!==exitSnapshot()){renderExit(pending);$('exitStatus').textContent='内容已发生变化，请重新确认。';return;}
    pending.submitting=true;for(const id of ['acceptExitButton','cancelExitButton','closeExitButton'])$(id).disabled=true;
    window.samExitApproved=accept;
    try{
      if(pending.request_id)await api('/api/desktop/exit-decision',{method:'POST',body:JSON.stringify({request_id:pending.request_id,accept})});
      else if(accept)await api('/api/shutdown',{method:'POST'});
      if(state.exitPending!==pending)return;
      if(!accept){state.exitPending=null;if($('exitDialog').open)$('exitDialog').close();(state.previousFocus?.focus?state.previousFocus:$('sourceText')).focus();}
      else{$('exitStatus').textContent='正在退出…';if(state.poll)clearTimeout(state.poll);if(state.runtimePoll)clearTimeout(state.runtimePoll);if(state.cleanupPoll)clearTimeout(state.cleanupPoll);if(state.updatesPoll)clearTimeout(state.updatesPoll);}
    }catch(e){
      if(state.exitPending!==pending)return;
      window.samExitApproved=false;
      if(!accept||e.status===409){state.exitPending=null;if($('exitDialog').open)$('exitDialog').close();if(accept)message('退出确认已失效，修改已保留，请重新退出。','warning');}
      else{pending.submitting=false;if(!$('exitDialog').open)$('exitDialog').showModal();$('exitStatus').textContent='退出未完成：'+e.message;for(const id of ['acceptExitButton','cancelExitButton','closeExitButton'])$(id).disabled=false;}
    }
  }
  async function requestPageExit(){try{const response=await api('/api/desktop/exit-request',{method:'POST'});if(response.desktop===false)renderExit({request_id:null,busy:isRunning()||!!state.runtime?.job_active});}catch(e){report(e);}}
  $('acceptExitButton').addEventListener('click',()=>submitExit(true));
  for(const id of ['cancelExitButton','closeExitButton'])$(id).addEventListener('click',()=>submitExit(false));
  $('exitDialog').addEventListener('cancel',event=>{event.preventDefault();submitExit(false);});
  function normalize(text){return String(text||"").replace(/^\uFEFF/,"").replace(/[\u200B-\u200D\u2060]/g,"").normalize("NFC").replace(/\r\n?/g,"\n").split("\n").map(s=>s.replace(/[^\S\n]+/g," ").trim()).join("\n").trim();}
  function words(text) {return (normalize(text).match(/[\p{L}\p{N}]+(?:['’][\p{L}\p{N}]+)*/gu)||[]).length;}
  function replacements(text,prs){const entries=Object.entries(prs||{}).map(([a,b])=>[normalize(a),normalize(b)]).filter(([a])=>a).sort((a,b)=>b[0].length-a[0].length);if(!entries.length)return normalize(text);const map=new Map(entries.map(([a,b])=>[a.replace(/[’‘]/g,"'").toLowerCase(),b]));const alternatives=entries.map(([a])=>a.replace(/[’‘]/g,"'").replace(/[.*+?^${}()|[\]\\]/g,"\\$&").replace(/'/g,"['’‘]")).join("|");const pattern=new RegExp(`(?<![\\p{L}\\p{N}_])(?:${alternatives})(?![\\p{L}\\p{N}_])`,"giu");return normalize(normalize(text).replace(pattern,m=>map.get(m.replace(/[’‘]/g,"'").toLowerCase())??m));}
  function counts(item,adjusted=false) {const actual=adjusted?spokenUsage.get(usageFingerprint(item)):null;if(actual&&['prompt_words','answer_words','total_words','characters'].every(key=>Number.isInteger(actual[key])&&actual[key]>=0))return{prompt:actual.prompt_words,answer:actual.answer_words,total:actual.total_words,chars:actual.characters};let q=normalize(item.question);const cues=(item.cues||[]).map(normalize).filter(Boolean);if(cues.length)q+=(/\byou\s+should\s+say\s*[:：]?\s*$/i.test(q)?'':'\nYou should say:')+'\n'+cues.join('\n');let a=normalize(item.answer);if(adjusted){q=replacements(q,item.pronunciations);a=replacements(a,item.pronunciations);}const text=normalize(q+'\n'+a);return{prompt:words(q),answer:words(a),total:words(text),chars:[...text].length};}
  function selectionUsage(chosen=state.items.filter(i=>state.selected.has(i.id))){const totals={total:0,chars:0,prompt:0,answer:0},originalTotal={...totals},adjustedTotal={...totals};const errs=[];const trial=state.info?.edition!=='full';chosen.forEach(item=>{const original=counts(item),adjusted=counts(item,true);for(const key of Object.keys(totals)){originalTotal[key]+=original[key];adjustedTotal[key]+=adjusted[key];}if(trial&&Math.max(original.prompt,adjusted.prompt)>120)errs.push('第 '+(state.items.indexOf(item)+1)+' 题问题和提示点超过 120 词');if(trial&&Math.max(original.answer,adjusted.answer)>300)errs.push('第 '+(state.items.indexOf(item)+1)+' 题答案超过 300 词');});for(const key of Object.keys(totals))totals[key]=Math.max(originalTotal[key],adjustedTotal[key]);if(trial){if(chosen.length>3)errs.unshift('每次最多选择 3 题');if(totals.total>600)errs.push('本次超过 600 词（当前 '+totals.total+' 词）');if(totals.chars>6000)errs.push('本次超过 6000 字符（当前 '+totals.chars+' 字符）');}else if(chosen.length>1000)errs.push('每个项目最多 1000 题');return{chosen,totals,errs,trial};}
  function renderUsage(){const{chosen,totals,errs,trial}=selectionUsage();renderAnswerControls(chosen);$('selectionCount').textContent='已选 '+chosen.length+' 题';$('usageWords').textContent=totals.total+' 词 · '+totals.chars+' 字符';$('quotaFill').style.width=(trial?Math.min(100,Math.max(totals.total/600,totals.chars/6000,chosen.length/3)*100):chosen.length?100:0)+'%';$('quotaTrack').classList.toggle('over',!!errs.length);$('quotaDescription').textContent=trial?'可编辑整份题库。每次制作及成品导出最多 3 题 / 600 词 / 6000 字符。提问含提示点 ≤120 词，答案 ≤300 词；纯问题仅计实际朗读内容。':'免费开源版 · 完整功能已开放（每项目最多 1000 题），音频全部本机离线合成。';$('quotaErrors').replaceChildren(...errs.map(e=>node('div','',e)));show($('quotaErrors'),!!errs.length);setBusy(state.busy);}
  function renderSourceCollapse(){const canCollapse=!!state.project&&state.items.length>0&&!state.sourceDirty&&!$('issuesList').children.length;const collapsed=canCollapse&&state.sourceCollapsed;show($('toggleSourceButton'),canCollapse);$('toggleSourceButton').textContent=collapsed?'展开原文':'收起原文';show($('sourceCollapsedBar'),collapsed);show($('sourceEditorBody'),!collapsed);if(collapsed){const pending=state.items.filter(i=>!normalize(i.answer)).length;$('sourceCollapsedTitle').textContent=$('projectName').value.trim()||'已载入题库';$('sourceCollapsedMeta').textContent=`共 ${state.items.length} 题（问答 ${state.items.length-pending} 题 · 纯问题 ${pending} 题）· 已保存到本机`;}}
  function normalizeIssue(issue) {if(typeof issue==="string")return{message:issue};return issue||{};}
  function renderIssues(issues=[]) {const list=$("issuesList");list.replaceChildren();for(const raw of issues){const i=normalizeIssue(raw);const row=node("div","issue"+(i.severity==="error"||i.level==="error"?" error":""));const line=i.line??i.line_number??i.source_line;if(line){const jump=node("button","issue-line",`第 ${line} 行`);jump.type="button";jump.setAttribute("aria-label",`定位到第 ${line} 行`);jump.addEventListener("click",()=>{state.sourceCollapsed=false;renderSourceCollapse();sourceEditor.goToLine(Number(line));});row.append(jump);}row.append(node("span","",i.message||i.description||i.code||String(raw)));list.append(row);}show(list,issues.length>0);if(issues.length)state.sourceCollapsed=false;renderSourceCollapse();}
  function clearQuestionSummary(){state.summaryItems=[];state.summaryPage=0;state.summarySource="";$("questionOnlySummary").open=false;show($("questionOnlySummary"),false);$("questionOnlyList").replaceChildren();}
  function renderQuestionSummary(result,text){const items=result.question_only_summary?.items||(result.items||[]).filter(item=>!normalize(item.answer)).map(item=>({id:item.id,line:item.source_lines?.question||0,question:item.question,topic:item.topic}));state.summaryItems=items;state.summaryPage=0;state.summarySource=text;$("questionOnlySummary").open=false;show($("questionOnlySummary"),items.length>0);$("questionOnlyHeading").textContent=`共 ${items.length} 道题没有答案，将只朗读问题和提示点。`;renderSummaryPage();}
  function renderSummaryPage(){const total=state.summaryItems.length,pages=Math.max(1,Math.ceil(total/PAGE_SIZE));state.summaryPage=Math.max(0,Math.min(state.summaryPage,pages-1));const list=$("questionOnlyList");list.replaceChildren();for(const item of state.summaryItems.slice(state.summaryPage*PAGE_SIZE,(state.summaryPage+1)*PAGE_SIZE)){const row=node("div","question-only-row");if(item.line){const jump=node("button","issue-line",`第 ${item.line} 行`);jump.type="button";jump.addEventListener("click",()=>{if($("sourceText").value!==state.summarySource){clearQuestionSummary();message("原文已修改，请重新检查格式。","warning");return;}state.sourceCollapsed=false;renderSourceCollapse();sourceEditor.goToLine(Number(item.line));});row.append(jump);}row.append(node("span","",(item.topic?item.topic+" · ":"")+item.question));list.append(row);}show($("questionOnlyPager"),total>PAGE_SIZE);$("questionOnlyPageInfo").textContent=`第 ${state.summaryPage+1} / ${pages} 页`;$("previousSummaryButton").disabled=state.summaryPage===0;$("nextSummaryButton").disabled=state.summaryPage>=pages-1;}
  function unansweredPauseErrors(){return UNANSWERED_PAUSES.flatMap(([,id,label])=>{const raw=$(id).value.trim(),value=Number(raw);return /^\d+$/.test(raw)&&Number.isSafeInteger(value)&&value>=0&&value<=600?[]:[`${label} 作答时间需填写 0–600 的整数秒。`];});}
  function updatePauseSummary(){const vals=UNANSWERED_PAUSES.map(([,id,label])=>[label,$(id).value.trim()]);const nonZero=vals.filter(([,v])=>v&&v!=="0");$("pauseSummaryTag").textContent=nonZero.length?nonZero.map(([l,v])=>`${l} ${v}s`).join(" · "):"默认 0 秒";if(unansweredPauseErrors().length||nonZero.length)$("advancedPauseDetails").open=true;}
  function renderPauseValidation(){const errors=unansweredPauseErrors();for(const[,id]of UNANSWERED_PAUSES){const raw=$(id).value.trim(),value=Number(raw);$(id).setAttribute("aria-invalid",String(!/^\d+$/.test(raw)||!Number.isSafeInteger(value)||value<0||value>600));}$("unansweredPauseError").textContent=errors.join(" ");show($("unansweredPauseError"),errors.length>0);updatePauseSummary();return errors;}
  function validateSettings(){const errors=renderPauseValidation();if(errors.length){message(errors.join(" "),"warning");return false;}return true;}
  function currentSettings(){return{question_voice:$('questionVoice').value,answer_voice:$('answerVoice').value,speed:state.speed,pause_seconds:state.pause,unanswered_pause_seconds:Object.fromEntries(UNANSWERED_PAUSES.map(([key,id])=>{const raw=$(id).value.trim(),value=Number(raw);return[key,/^\d+$/.test(raw)&&Number.isSafeInteger(value)&&value>=0&&value<=600?value:raw];}))};}
  function currentExportOptions(){return{include_full:!!$('includeFull').checked,include_segments:!!$('includeSegments').checked};}
  function exportOptionsErrors(){const options=currentExportOptions();return options.include_full||options.include_segments?[]:['请至少选择完整录音或分段录音。'];}
  function renderExportValidation(){const errors=exportOptionsErrors();$('exportOptionsError').textContent=errors.join(' ');show($('exportOptionsError'),!!errors.length);return errors;}
  function validateExportOptions(){const errors=renderExportValidation();if(errors.length){message(errors.join(' '),'warning');return false;}return true;}
  function renderExportOptions(options={include_full:false,include_segments:true}){$('includeFull').checked=!!options.include_full;$('includeSegments').checked=!!options.include_segments;state.exportDirty=false;renderExportValidation();}
  function generationInputsSnapshot(){return JSON.stringify({settings:currentSettings(),export_options:currentExportOptions()});}
  function renderSettings(settings={}){$('questionVoice').value=settings.question_voice||'af_heart';$('answerVoice').value=settings.answer_voice||'am_michael';state.speed=Number(settings.speed||1);state.pause=Number(settings.pause_seconds||1);for(const[key,id]of UNANSWERED_PAUSES)$(id).value=String(settings.unanswered_pause_seconds?.[key]??0);for(const[id,val]of[['speedOptions',state.speed],['pauseOptions',state.pause]])for(const b of $(id).querySelectorAll('button')){const active=Number(b.dataset.value)===val;b.classList.toggle('active',active);b.setAttribute('aria-pressed',String(active));}state.settingsDirty=false;renderPauseValidation();}
  function applyPreset(preset){
    if(state.busy||isRunning())return;
    const map={commute:{speed:1,pause:1,unanswered:{part1:0,part2:0,part3:0,unclassified:0},label:"已切换到「通勤磨耳朵」预设（正常语速 · 1 秒停顿）。"},exam:{speed:1,pause:3,unanswered:{part1:15,part2:120,part3:30,unclassified:15},label:"已切换到「考场自测」预设（问答停顿 3 秒 · 纯问题作答时间 15 / 120 / 30 秒）。"},slow:{speed:0.9,pause:3,unanswered:{part1:0,part2:0,part3:0,unclassified:0},label:"已切换到「慢速精听」预设（0.9× 语速 · 3 秒停顿）。"}};
    const cfg=map[preset];if(!cfg)return;
    state.speed=cfg.speed;state.pause=cfg.pause;
    for(const[key,id]of UNANSWERED_PAUSES)$(id).value=String(cfg.unanswered[key]);
    for(const[id,val]of[['speedOptions',state.speed],['pauseOptions',state.pause]])for(const b of $(id).querySelectorAll('button')){const active=Number(b.dataset.value)===val;b.classList.toggle('active',active);b.setAttribute('aria-pressed',String(active));}
    state.settingsDirty=true;renderPauseValidation();refreshRenderedCards();renderExports();renderUsage();message(cfg.label);
  }
  function serialize(items){let t="",topic,part;for(const i of items){if(i.topic!==topic){topic=i.topic;t+=`Topic: ${topic||"未分组"}\n`;}if(String(i.part??"")!==String(part??"")){part=i.part;if(part)t+=`Part: ${part}\n`;}t+=`\nQ: ${i.question}\n`;if(i.cues?.length)t+=`Cues:\n${i.cues.map(c=>"- "+c).join("\n")}\n`;t+=`A: ${i.answer}\n\n`;}return t.trim()+"\n";}
  function effectiveResponseWait(item,settings=currentSettings()){if(normalize(item.answer))return 0;const key=[1,2,3].includes(Number(item.part))?"part"+Number(item.part):"unclassified";return Number(settings.unanswered_pause_seconds?.[key]??0);}
  function recordMatchesSettings(item,record){if(record.matches_current===false)return false;const current=currentSettings(),saved=state.project?.settings||{},hasAnswer=!!normalize(item.answer),wait=effectiveResponseWait(item,current);if(!Number.isInteger(wait)||wait<0||wait>600||Number(record.response_wait_frames??0)!==wait*24000)return false;if(current.question_voice!==(saved.question_voice||"af_heart")||current.speed!==Number(saved.speed||1))return false;if(hasAnswer&&(current.answer_voice!==(saved.answer_voice||"am_michael")||current.pause_seconds!==Number(saved.pause_seconds||1)))return false;return true;}
  function records(){const result=new Map();for(const list of[state.project?.records||{},state.job?.records||{}])for(const[k,r]of(Array.isArray(list)?list.map(r=>[r.item_id||r.id,r]):Object.entries(list))){const item=state.items.find(i=>i.id===k);if(item&&recordMatchesSettings(item,r))result.set(k,{...r,status:r.status||(r.duration_frames>0||r.audio_url?'completed':'pending')});}return result;}
  function syncPartPills(){for(const btn of $('partFilterPills').querySelectorAll('button')){const active=btn.dataset.value===state.partFilter;btn.classList.toggle('active',active);btn.setAttribute('aria-pressed',String(active));}}
  function refreshTopicFilter(){const select=$('topicFilter'),topics=[...new Set(state.items.map(i=>i.topic||'未分组'))];const current=topics.includes(state.topicFilter)?state.topicFilter:'';state.topicFilter=current;const opts=[node('option','','全部话题')];opts[0].value='';for(const t of topics){const o=node('option','',t);o.value=t;opts.push(o);}select.replaceChildren(...opts);select.value=current;}
  function matchingQuestions(){
    const filter=$('questionFilter').value;
    return state.items.filter((item,index)=>{
      if(filter==='pending'&&normalize(item.answer))return false;
      if(filter==='selected'&&!state.selected.has(item.id))return false;
      if(state.partFilter!=='all'){const p=item.part?String(item.part):'none';if(p!==state.partFilter)return false;}
      if(state.topicFilter&&(item.topic||'未分组')!==state.topicFilter)return false;
      return window.QuestionSearch.matches(item,index+1,state.searchQuery);
    });
  }
  function questionHasHistory(id){return !!state.project?.records?.[id]||!!state.job?.records?.[id]||(state.project?.last_selection||[]).includes(id)||(state.project?.last_export_item_ids||[]).includes(id)||(state.project?.exports?.tracks||[]).some(track=>(track.item_id||track.id)===id);}
  function highlighted(tag,className,text){const el=node(tag,className);window.QuestionSearch.appendHighlight(el,text,state.searchQuery);return el;}
  function updateSelectionSummary(){const filtered=matchingQuestions();const outside=[...state.selected].filter(id=>!filtered.some(item=>item.id===id)).length;$('outsideSelectionCount').textContent=outside?`另有 ${outside} 道已选题目不在当前结果中`:'';syncSelectAll();renderUsage();}
  function refreshRenderedCards(){
    const rec=records(),locked=state.busy||isRunning()||!!state.runtime?.job_active||state.previewPending;
    const labels={completed:'已完成',complete:'已完成',cached:'已缓存',done:'已完成',failed:'生成失败',running:'正在合成',pending:'等待中',cancelled:'已取消'};
    for(const article of $('questionList').children){
      const id=article.dataset?.item;if(!id)continue;
      const item=state.items.find(i=>i.id===id);if(!item)continue;
      const index=state.items.indexOf(item),record=rec.get(id),history=questionHasHistory(id);
      const actions=article.children.find(el=>el.className==='question-actions');
      if(actions){
        const remake=actions.children[2];if(remake){remake.textContent=history||record?'重新生成':'生成这一题';remake.disabled=locked||!state.project||!readyForRecording(item);}
        const statusEl=actions.children[3];if(statusEl){const status=record?(labels[record.status]||record.status):history?'录音待更新':'尚未生成';statusEl.textContent=status;statusEl.className='record-status'+(record?.status==='failed'?' failed':!record&&history?' outdated':'');}
      }
      const playable=record&&(['completed','complete','cached','done'].includes(record.status)||record.audio_url||record.path);
      const existingAudio=article.children.find(el=>el.tagName==='AUDIO');
      if(playable){
        const nextSrc=mediaUrl(record.audio_url||'/api/projects/'+state.project.id+'/audio/'+encodeURIComponent(id));
        if(!existingAudio){const audio=node('audio');audio.controls=true;audio.preload='none';audio.setAttribute('aria-label','试听第 '+(index+1)+' 题');audio.src=nextSrc;article.append(audio);}
        else if(existingAudio.src!==nextSrc){stopAudioElement(existingAudio);existingAudio.src=nextSrc;}
      }else if(existingAudio){stopAudioElement(existingAudio);existingAudio.remove();}
    }
  }
  function renderQuestions(){
    const root=$('questionList'),filtered=matchingQuestions(),pages=Math.max(1,Math.ceil(filtered.length/PAGE_SIZE));
    state.page=Math.max(0,Math.min(state.page,pages-1));root.replaceChildren();$('questionCount').textContent=state.items.length+' 题';show($('emptyPreview'),!state.items.length);show($('questionToolbar'),!!state.items.length);show($('questionSearchBar'),!!state.items.length);
    const outside=[...state.selected].filter(id=>!filtered.some(item=>item.id===id)).length;
    $('questionSearchCount').textContent=`找到 ${filtered.length} / ${state.items.length} 题`;$('outsideSelectionCount').textContent=outside?`另有 ${outside} 道已选题目不在当前结果中`:'';$('clearQuestionSearch').disabled=!state.searchQuery&&state.partFilter==='all'&&!state.topicFilter&&$('questionFilter').value==='all';
    const pending=state.items.filter(i=>!normalize(i.answer)).length;$('answerStatus').textContent='问答 '+(state.items.length-pending)+' 题 · 纯问题 '+pending+' 题';
    const rec=records(),locked=state.busy||isRunning()||!!state.runtime?.job_active||state.previewPending;
    for(const item of filtered.slice(state.page*PAGE_SIZE,(state.page+1)*PAGE_SIZE)){
      const index=state.items.indexOf(item),article=node('article','question-card'),meta=node('div','question-meta'),check=node('input');article.dataset.item=item.id;check.type='checkbox';check.checked=state.selected.has(item.id);check.dataset.unavailable=String(!readyForRecording(item));check.disabled=locked||!readyForRecording(item);check.setAttribute('aria-label','选择第 '+(index+1)+' 题');
      check.addEventListener('change',()=>{check.checked?state.selected.add(item.id):state.selected.delete(item.id);if($('questionFilter').value==='selected')renderQuestions();else updateSelectionSummary();});
      meta.append(check,node('span','question-number',String(index+1).padStart(2,'0')),highlighted('span','topic-tag',item.topic||'未分组'),node('span','part-tag',item.part?'Part '+item.part:'未分类'));if(!normalize(item.answer))meta.append(node('span','pending-tag','纯问题'));
      article.append(meta,highlighted('h3','question-text',item.question));if(item.cues?.length){const ul=node('ul','cue-list');for(const cue of item.cues)ul.append(highlighted('li','',cue));article.append(ul);}
      article.append(normalize(item.answer)?highlighted('p','answer-text',normalize(item.answer)):node('p','pending-answer','没有答案，将只朗读问题和提示点；也可以补写答案。'));
      const snippet=window.QuestionSearch.excerpt(item,state.searchQuery);if(snippet){const summary=node('p','search-excerpt');summary.append(node('strong','',snippet.field+'命中：'));window.QuestionSearch.appendHighlight(summary,snippet.text,state.searchQuery);article.append(summary);}
      const actions=node('div','question-actions'),edit=node('button','text-button','编辑问答'),expand=node('button','text-button','展开答案');edit.type=expand.type='button';edit.dataset.lockable='true';edit.disabled=locked;edit.addEventListener('click',()=>openEdit(item.id));expand.disabled=!normalize(item.answer);expand.addEventListener('click',()=>{const expanded=article.classList.toggle('expanded');expand.textContent=expanded?'收起答案':'展开答案';});
      const record=rec.get(item.id),history=questionHasHistory(item.id),remake=node('button','text-button',history||record?'重新生成':'生成这一题');remake.type='button';remake.dataset.lockable='true';remake.dataset.unavailable=String(!state.project||!readyForRecording(item));remake.disabled=locked||!state.project||!readyForRecording(item);remake.addEventListener('click',()=>generate([item.id],true));actions.append(edit,expand,remake);
      const labels={completed:'已完成',complete:'已完成',cached:'已缓存',done:'已完成',failed:'生成失败',running:'正在合成',pending:'等待中',cancelled:'已取消'};const status=record?(labels[record.status]||record.status):history?'录音待更新':'尚未生成';actions.append(node('span','record-status'+(record?.status==='failed'?' failed':!record&&history?' outdated':''),status));article.append(actions);
      if(record&&(['completed','complete','cached','done'].includes(record.status)||record.audio_url||record.path)){const audio=node('audio');audio.controls=true;audio.preload='none';audio.setAttribute('aria-label','试听第 '+(index+1)+' 题');audio.src=mediaUrl(record.audio_url||'/api/projects/'+state.project.id+'/audio/'+encodeURIComponent(item.id));article.append(audio);}root.append(article);
    }
    if(state.items.length&&!filtered.length){const empty=node('div','search-empty');empty.append(node('p','small muted','没有符合条件的题目，可更换关键词或清除筛选。'));const clear=node('button','text-button','清除筛选');clear.type='button';clear.addEventListener('click',clearQuestionSearch);empty.append(clear);root.append(empty);}
    show($('questionPager'),filtered.length>PAGE_SIZE);$('questionPageInfo').textContent='第 '+(state.page+1)+' / '+pages+' 页 · '+filtered.length+' 题';$('previousPageButton').disabled=state.page===0;$('nextPageButton').disabled=state.page>=pages-1;syncSelectAll();renderUsage();
  }
  function syncSelectAll(){const c=$('selectAll'),items=matchingQuestions().filter(readyForRecording),count=items.filter(item=>state.selected.has(item.id)).length;c.checked=items.length>0&&count===items.length;c.indeterminate=count>0&&count<items.length;c.disabled=!items.length||state.busy||isRunning()||!!state.runtime?.job_active||state.previewPending;}
  function clearQuestionSearch(){if(state.searchTimer)clearTimeout(state.searchTimer);state.searchQuery='';$('questionSearch').value='';state.partFilter='all';state.topicFilter='';$('topicFilter').value='';syncPartPills();state.page=0;renderQuestions();}
  function selectMatching(checked){const candidates=matchingQuestions().filter(readyForRecording),skipped=[];for(const item of candidates){if(!checked){state.selected.delete(item.id);continue;}if(state.selected.has(item.id))continue;const chosen=state.items.filter(i=>state.selected.has(i.id)),errs=selectionUsage([...chosen,item]).errs;if(errs.length)skipped.push({item,reason:errs[0]});else state.selected.add(item.id);}renderQuestions();if(skipped.length)message(`已按原顺序选择可用题目，${skipped.length} 题未选：${skipped[0].reason}。搜索结果以外的选择已保留。`,'warning');}
  async function refreshProjects(){
    const data=await api('/api/projects'),projects=Array.isArray(data)?data:data.projects||[];
    const wasCleaning=state.cleanupActive;
    state.cleanupActive=!!data.cleanup_active;
    const list=$('projectList');list.replaceChildren();
    if(!projects.length)list.append(node('p','muted small','还没有项目，先导入一份问答吧。'));
    for(const p of projects){
      const row=node('div','project-row'),b=node('button','project-entry'+(p.id===state.project?.id?' active':''));b.type='button';
      b.append(node('strong','',p.name||'未命名项目'),node('small','',`${p.item_count??0} 道问答 · 本机保存`));
      b.addEventListener('click',()=>loadProject(p.id));
      const more=node('details','project-menu'),summary=node('summary','','更多');summary.setAttribute('aria-label',`${p.name||'未命名项目'}：更多操作`);
      const remove=node('button','project-delete-button','删除项目');remove.type='button';remove.addEventListener('click',()=>{more.open=false;deleteProject(p);});
      more.append(summary,remove);row.append(b,more);list.append(row);
    }
    const pending=$('projectCleanupList');pending.replaceChildren();
    for(const entry of data.pending_deletions||[]){
      const row=node('div','cleanup-entry');row.append(node('strong','',entry.name||'项目'),node('p','small',entry.message||'清理未完成'));
      if(!state.cleanupActive){const retry=node('button','text-button','重试清理');retry.type='button';retry.addEventListener('click',()=>deleteProject(entry,true));row.append(retry);}pending.append(row);
    }
    if(state.cleanupPoll)clearTimeout(state.cleanupPoll);
    if(state.cleanupActive)state.cleanupPoll=setTimeout(()=>refreshProjects().catch(report),700);
    if(wasCleaning&&!state.cleanupActive&&$('globalMessage').textContent==='项目已移出工作台，正在清理内部录音和缓存。')message((data.pending_deletions||[]).length?'项目已移出工作台，但文件清理未完成，请查看下方提示并重试。':'项目及内部录音、字幕和缓存已清理完成。');
    setBusy(state.busy);
  }
  async function deleteProject(project,retry=false){
    if(state.busy||isRunning()||state.previewPending||state.runtime?.job_active||state.cleanupActive)return;
    const current=state.project?.id===project.id;
    if(!retry&&!await confirmAction(`删除「${project.name||'未命名项目'}」（${project.item_count??0} 题）？\n将删除该项目及软件内部保存的录音、字幕和缓存，无法恢复。\n已经下载、复制到其他文件夹的成品不受影响。${current&&window.samHasUnsavedChanges()?'\n当前项目尚未保存的修改也会被放弃。':''}`,'删除项目','删除项目及录音'))return;
    if(state.busy||isRunning()||state.cleanupActive)return;
    setBusy(true);
    if(current){$('sourceText').disabled=true;$('projectName').disabled=true;for(const audio of $('questionList').querySelectorAll('audio'))stopAudioElement(audio);}
    try{await api('/api/projects/'+encodeURIComponent(project.id),{method:'DELETE'});if(current)clearWorkspace();await refreshProjects();message(state.cleanupActive?'项目已移出工作台，正在清理内部录音和缓存。':'项目已移除。若有未完成的文件清理，可在工作台下方重试。');}
    catch(e){report(e);}finally{if(current){$('sourceText').disabled=false;$('projectName').disabled=false;}setBusy(false);}
  }
  function adoptProject(project,{preserveSelection=false}={}){
    const selected=state.selected;state.project=project;state.items=project.items||[];rememberSpokenUsage(project,{reset:true});
    if(!preserveSelection){state.page=0;state.searchQuery="";$("questionSearch").value="";$('questionFilter').value='all';state.partFilter='all';state.topicFilter='';syncPartPills();}
    refreshTopicFilter();
    $('projectName').value=project.name||'我的口语练习';sourceEditor.setValue(project.text??serialize(state.items));state.sourceDirty=false;$('sourceStatus').textContent='已保存到本机。可补写答案、选择题目并开始制作。';
    renderSettings(project.settings);renderExportOptions(project.export_options||{include_full:true,include_segments:false});renderQuestionSummary(project,$('sourceText').value);
    state.selected=preserveSelection?new Set(state.items.filter(i=>selected.has(i.id)&&readyForRecording(i)).map(i=>i.id)):new Set(project.suggested_ids||suggestedSelection());
    state.job=project.job||null;
    const issues=project.content_issues||project.issues||[];
    state.sourceCollapsed=state.items.length>0&&!issues.length;
    renderIssues(issues);renderQuestions();renderJob();renderExports(project.exports);startPolling();
  }
  async function loadProject(id){if(state.busy||isRunning())return;if((state.sourceDirty||state.settingsDirty||state.exportDirty)&&!await confirmAction('切换项目会放弃当前尚未保存的修改。','切换项目'))return;const snapshot=$('sourceText').value,name=$('projectName').value,inputs=generationInputsSnapshot();setBusy(true);try{const p=await api('/api/projects/'+encodeURIComponent(id));if($('sourceText').value!==snapshot||$('projectName').value!==name||generationInputsSnapshot()!==inputs){message('读取期间编辑区已修改，当前内容已保留，请重新切换。','warning');return;}adoptProject(p);await refreshProjects();message('');}catch(e){report(e);}finally{setBusy(false);}}
  async function preview(){const text=$('sourceText').value;if(!text.trim()){message('先载入题库、TXT 或试试示例。','warning');return;}setBusy(true);try{const p=await api('/api/preview',{method:'POST',body:JSON.stringify({text})});if($('sourceText').value!==text){message('检查期间内容已修改，请重新检查格式。','warning');return;}showPreviewResult(p,text);}catch(e){report(e);}finally{setBusy(false);}}
  async function saveSource(){
    if(!validateSettings()||!validateExportOptions())return false;
    const text=$('sourceText').value,name=$('projectName').value.trim()||'我的口语练习',settings=currentSettings(),export_options=currentExportOptions(),inputs=generationInputsSnapshot();
    if(!text.trim()){message('先载入题库、TXT 或试试示例。','warning');return false;}
    setBusy(true);try{
      const p=await api('/api/preview',{method:'POST',body:JSON.stringify({text})});
      if($('sourceText').value!==text||generationInputsSnapshot()!==inputs){message('检查期间内容已修改，请重新保存并预览。','warning');return false;}
      if(!showPreviewResult(p,text))return false;
      const project=await api(state.project?'/api/projects/'+state.project.id:'/api/projects',{method:state.project?'PUT':'POST',body:JSON.stringify({name,text,settings,export_options})});
      const liveText=$('sourceText').value,liveName=$('projectName').value,liveSettings=currentSettings(),liveExports=currentExportOptions();
      adoptProject(project);
      if(liveText!==text||liveName.trim()!==name||JSON.stringify(liveSettings)!==JSON.stringify(settings)||JSON.stringify(liveExports)!==JSON.stringify(export_options)){
        sourceEditor.setValue(liveText);$('projectName').value=liveName;renderSettings(liveSettings);renderExportOptions(liveExports);
        state.settingsDirty=JSON.stringify(liveSettings)!==JSON.stringify(settings);state.exportDirty=JSON.stringify(liveExports)!==JSON.stringify(export_options);state.sourceCollapsed=false;renderIssues();markDirty();await refreshProjects();
        message('已保存之前的内容；编辑区的新修改尚未保存，请再次保存并预览。','warning');return false;
      }
      await refreshProjects();message('已保存 '+state.items.length+' 道问答。可编辑整库，并选择本次制作的题目。');return true;
    }catch(e){report(e);return false;}finally{setBusy(false);}
  }
  async function saveSettings(){
    if(!validateSettings())throw new Error('请先修正作答时间。');if(!validateExportOptions())throw new Error('请至少选择一种导出录音。');
    if(!state.project||(!state.settingsDirty&&!state.exportDirty))return;
    const settings=currentSettings(),export_options=currentExportOptions(),changes={};
    if(state.settingsDirty)changes.settings=settings;if(state.exportDirty)changes.export_options=export_options;
    const p=await api('/api/projects/'+state.project.id,{method:'PUT',body:JSON.stringify(changes)});state.project=p;
    if(JSON.stringify(currentSettings())===JSON.stringify(settings))state.settingsDirty=false;
    if(JSON.stringify(currentExportOptions())===JSON.stringify(export_options))state.exportDirty=false;
  }
  async function generationPrecheck(projectId,request){
    const snapshot=generationInputsSnapshot(),text=$('sourceText').value;
    const preview=await api(`/api/projects/${projectId}/jobs/preview`,{method:'POST',body:JSON.stringify(request)});
    if(preview.requires_confirmation||preview.range_uncertain||preview.spoken_text_upgrade){
      const wording=preview.spoken_text_upgrade?`读音规则已更新，${preview.spoken_text_changed_count} 题的读法需要修正。本次需要生成 ${preview.generate_count} 题。`:preview.model_upgrade?`模型已更新，本次需要重新生成 ${preview.generate_count} 题。`:`本次需要生成 ${preview.generate_count} 题。`;
      const range=preview.range_uncertain?'\n\n无法从旧记录完全确定上次成功合集，请核对本次拟更新范围：\n'+(preview.export_item_ids||[]).map(id=>{const index=state.items.findIndex(item=>item.id===id),item=state.items[index];return item?`${index+1}. ${item.question.replace(/\s+/g,' ').slice(0,180)}`:`待确认题目 ${id}`;}).join('\n'):'';
      if(!await confirmAction(wording+` 合集共 ${preview.export_count} 题，可复用 ${preview.reusable_count} 题。旧成品会保留。`+range,'确认本次制作范围','确认并制作'))return null;
    }
    if(state.project?.id!==projectId||state.sourceDirty||$('sourceText').value!==text||generationInputsSnapshot()!==snapshot){message('预检期间内容或设置已修改，请保存后重新制作。','warning');return null;}
    return {...request,expected_revision:preview.revision,confirm_regeneration:!!(preview.requires_confirmation||preview.range_uncertain)};
  }
  async function generate(ids=state.items.filter(item=>state.selected.has(item.id)).map(item=>item.id),force=false){
    if(state.busy||isRunning()||state.runtime?.job_active||state.previewPending)return;
    if(!validateSettings()||!validateExportOptions())return;
    if(state.sourceDirty){message('问答内容已有修改，请先点击「保存并预览」。','warning');return;}
    if(!ids.length)return;
    const errors=selectionUsage(state.items.filter(i=>ids.includes(i.id))).errs;
    if(errors.length){message(errors.join('；'),'warning');return;}
    const settingsSnapshot=generationInputsSnapshot(),projectId=state.project.id;
    setBusy(true);
    try{
      await saveSettings();
      if(state.sourceDirty||generationInputsSnapshot()!==settingsSnapshot){message('设置或正文在保存期间已修改，请确认后重新制作。','warning');return;}
      const request=await generationPrecheck(projectId,{item_ids:ids,force});
      if(!request)return;
      const job=await api(`/api/projects/${projectId}/jobs`,{method:'POST',body:JSON.stringify(request)});
      state.job=job.job||job;message('任务已开始。可以留在这里试听，也可以稍后回来。');renderJob();refreshRenderedCards();startPolling();
      refreshRuntime().catch(report);
    }catch(e){report(e);}finally{setBusy(false);}
  }
  async function resumeJob(){
    if(state.busy||isRunning()||state.runtime?.job_active||!validateSettings())return;
    if(state.sourceDirty||state.settingsDirty){message('请先保存修改；切换设置后请重新制作所选题目。','warning');return;}
    const projectId=state.project.id;setBusy(true);
    try{if(state.exportDirty){if(!validateExportOptions())return;await saveSettings();}const request=await generationPrecheck(projectId,{resume:true});if(!request)return;
      const {resume,...submission}=request;
      const j=await api(`/api/projects/${projectId}/job/resume`,{method:'POST',body:JSON.stringify(submission)});
      state.job=j.job||j;message('继续任务会沿用该任务开始时的完整／分段选择。新的导出选择用于下一次制作。');renderJob();startPolling();refreshRuntime().catch(report);
    }catch(e){report(e);}finally{setBusy(false);}
  }
  function renderModelInfo(){
    const m=state.info?.model||{};
    const unavailable=m.ready===false||m.available===false;
    const prefix=m.name||m.id?`${m.name||m.id} · `:"";
    const size=m.size_mb?` · ${m.size_mb} MB`:"";
    const rt=state.runtime||state.info?.runtime||{};
    const profile=rt.profile||{};
    let device="CPU 本机生成";
    if(rt.mode==="cuda"||profile.provider==="CUDAExecutionProvider")device=`${profile.device_name||"NVIDIA GPU"} 加速（异常自动回退 CPU）`;
    else if(profile.fallback_from)device="CPU 本机生成（显卡不可用已自动回退）";
    $('modelInfo').textContent=unavailable?`${prefix}完整精度模型 · 模型尚未就绪`:`${prefix}完整精度模型 · ${device}${size}`;
  }
  async function refreshRuntime(){
    state.runtime=await api('/api/status');
    renderModelInfo();
    if(state.runtimePoll)clearTimeout(state.runtimePoll);
    if(state.runtime.job_active&&!isRunning())state.runtimePoll=setTimeout(()=>refreshRuntime().catch(report),2000);
    setBusy(state.busy);return state.runtime;
  }
  function durationText(seconds){if(seconds<60)return `约 ${Math.max(1,Math.ceil(seconds/5)*5)} 秒`;if(seconds<3600)return `约 ${Math.ceil(seconds/60)} 分钟`;return `约 ${Math.floor(seconds/3600)} 小时 ${Math.ceil(seconds%3600/60)} 分钟`;}
  function renderEstimate(j){const e=j.estimate,el=$('jobEstimate');if(!e){el.textContent='';return;}const labels={loading:'加载模型',speech:'合成语音',processing:'处理音频',cache:'复用已有录音',composing:'拼接作答时间',export_validate:'核对音频',export_tracks:'导出逐题音频',export_full:'导出完整录音',export_segments:'导出分段录音',zip:'打包文件'};if(['completed','cancelled','failed','interrupted'].includes(e.status)){el.textContent=`本次用时 ${durationText(e.elapsed_seconds||0).replace('约 ','')}`;return;}const phase=labels[e.phase]||'准备制作';if(e.remaining_seconds===null||e.remaining_seconds===undefined){el.textContent=`${phase} · 正在估算剩余时间${e.phase==='speech'?'（累积至少 3 个成功片段）':''}`;return;}const label=e.scope==='total'?'预计全部完成还需':e.scope==='speech'?'语音合成还需':'本阶段还需';el.textContent=`${phase} · ${label}${durationText(e.remaining_seconds)}${e.scope==='speech'?'，随后进行导出':''}。预估会随实际进度调整。`;}
  function jobProgress(job){
    if(job.status==="exporting"&&job.export_progress&&job.export_progress.total){
      const ep=job.export_progress;
      return Math.min(99,Math.round(85+(ep.done??0)/ep.total*14));
    }
    if(typeof job.progress==="number")return Math.round(job.progress<=1?job.progress*100:job.progress);
    const p=job.progress||{};
    return p.total?Math.round((p.done??p.completed??p.current??0)/p.total*100):job.total?Math.round((job.completed??job.done??0)/job.total*100):0;
  }
  function renderJob(){const j=state.job;show($("jobPanel"),!!j&&j.status!=="idle");if(!j)return;const labels={idle:"等待生成",pending:"等待开始",queued:"等待开始",loading:"正在加载模型",running:"正在制作",exporting:"正在打包",cancelling:"正在取消",cancelled:"任务已取消",completed:"制作完成",complete:"制作完成",failed:"任务中断",paused:"已暂停",interrupted:"上次任务已中断"};const percent=Math.min(["completed","complete"].includes(j.status)?100:99,Math.max(0,jobProgress(j)));$("jobStatus").textContent=labels[j.status]||j.status||"准备中";$("jobPercent").textContent=`${percent}%`;$("jobProgress").value=percent;$("jobMessage").textContent=(j.error||j.message||(j.current_item?`当前题目：${j.current_item}`:"录音会分段生成并保存进度。"));show($("cancelButton"),["queued","pending","benchmarking","loading","running","exporting"].includes(j.status));$("cancelButton").disabled=state.cancelInFlight;show($("resumeButton"),["cancelled","failed","paused","interrupted"].includes(j.status));renderEstimate(j);setBusy(state.busy);}
  function renderExports(exports){
    const p=exports||state.project?.exports,parts=p?.audio_parts||[],ready=!!p&&(p.zip_url||p.index_url||p.full_mp3_url||p.tracks?.length||parts.length),unavailable=!ready&&state.project?.previous_export_unavailable;
    show($('exportPanel'),!!(ready||unavailable));show($('exportLink'),!!ready);
    show($('saveExportFolderButton'),!!(ready&&window.pywebview?.api?.choose_export_folder));
    show($('phoneGuideDetails'),!!ready);
    const stale=ready&&(state.sourceDirty||state.settingsDirty||state.exportDirty||p.stale||p.export_settings_changed);
    $('exportStaleStatus').textContent=unavailable?String(unavailable):stale?'以下是上次成功成品。内容或导出选择已有修改，重新制作后会更新。':'';show($('exportStaleStatus'),!!(stale||unavailable));
    const embedded=p?.embedded_subtitles,verified=ready&&embedded?.version===1&&embedded.profile==='id3v2.3-uslt-lrc-sylt-v1'&&embedded.status==='verified'&&embedded.verified===true;
    $('embeddedSubtitlesStatus').textContent=verified?'MP3 已内嵌同步字幕':'';show($('embeddedSubtitlesStatus'),!!verified);
    const files=$('exportFiles');files.replaceChildren();if(!ready)return;
    $('exportLink').href=mediaUrl(p.zip_url||`/api/projects/${state.project.id}/export`);
    function link(container,path,label,directory=false){if(!path)return;const a=node('a','text-button',label);a.href=mediaUrl(path);if(directory){a.target='_blank';a.rel='noopener';a.title='在电脑浏览器中临时试听本机成品';}else{try{a.download=decodeURIComponent(new URL(path,location.origin).pathname.split('/').pop());}catch{a.download='';}}container.append(a);}
    link(files,p.index_url,'播放目录 ↗',true);link(files,p.txt_url,'全部文字 TXT');
    if(p.full_mp3_url){const group=node('section','export-group');group.append(node('h3','','完整录音'));link(group,p.full_mp3_url,'完整 MP3');link(group,p.lrc_url,'同步字幕 LRC');files.append(group);}
    if(parts.length){const group=node('section','export-group export-parts');group.append(node('h3','',`分段录音 · ${parts.length} 段`));for(const part of parts){const row=node('div','export-part'),number=part.number??parts.indexOf(part)+1,seconds=Number(part.duration_frames||0)/24000||Number(part.duration_seconds||0);row.append(node('strong','',`第 ${String(number).padStart(2,'0')} 段`),node('span','small muted',`第 ${part.first_number}–${part.last_number} 题 · ${durationText(seconds).replace('约 ','')}`));const actions=node('div','export-part-links');link(actions,part.mp3_url,'MP3');link(actions,part.lrc_url,'同步字幕 LRC');link(actions,part.txt_url,'文字 TXT');row.append(actions);if(part.oversized_single_item)row.append(node('p','export-warning',`超长单题 · ${part.subtitle_characters} 字符，音乐播放器可能无法显示字幕。`));group.append(row);}files.append(group);}
  }
  function startPolling(){if(state.poll){clearTimeout(state.poll);state.poll=null;}if(!isRunning())return;state.poll=setTimeout(pollJob,1200);}
  async function pollJob(){
    if(!state.project)return;
    const projectId=state.project.id;
    try{
      const old=state.job?.status;
      const j=await api(`/api/projects/${projectId}/job`);
      if(state.project?.id!==projectId)return;
      state.job=j.job||j;renderJob();await refreshRuntime();
      if(state.project?.id!==projectId)return;
      if(!isRunning()){
        const p=await api(`/api/projects/${projectId}`);
        if(state.project?.id!==projectId)return;
        state.project=p;state.job=p.job||state.job;renderQuestions();renderJob();renderExports(p.exports);
        if(["completed","complete"].includes(state.job?.status))message("制作完成，可以逐题试听、保存到文件夹或下载完整成品。");
        else if(state.job?.status==="failed")message(state.job.error||"部分内容生成失败。已完成的进度会保留，可以继续任务。","warning");
      }else if(old!==state.job?.status)refreshRenderedCards();
    }catch(e){
      if(e.status===401||e.status===403||e.status===404){message(`读取进度已停止：${e.message}`,"error");return;}
      message(`读取进度失败：${e.message}。稍后会自动重试。`,"warning");
    }
    startPolling();
  }
  function pronunciationRows(){return $('pronunciationRows')._rows||[];}
  function pronunciationError(row,text){row.error.textContent=text;show(row.error,!!text);row.source.setAttribute('aria-invalid',String(!!text));row.replacement.setAttribute('aria-invalid',String(!!text));}
  async function syncPronunciationToProject(row){
    if(state.busy||isRunning()||state.editSaving||state.previewPending||state.previewCancel||!state.project)return;
    const source=normalize(row.source.value),replacement=normalize(row.replacement.value);
    if(!source||!replacement){pronunciationError(row,'请先填写原文和希望的读法，再同步到全题。');return;}
    pronunciationError(row,'');
    if(!await confirmAction(`将读音规则「${source} → ${replacement}」同步应用到本项目中所有包含该词的题目？\n当前编辑框内的其他未保存文本修改不会丢失，需稍后点击保存。`,'同步读音到全题','确认同步'))return;
    const projectId=state.project.id;
    state.editSaving=true;renderPreviewLocks();
    try{
      const result=await api(`/api/projects/${projectId}/pronunciations/sync`,{method:'POST',body:JSON.stringify({source,replacement})});
      if(state.project?.id!==projectId)return;
      if(result.project){
        state.project=result.project;state.items=result.project.items||[];rememberSpokenUsage(result.project);renderQuestions();renderExports(result.project.exports);
      }
      $('pronunciationPreviewStatus').textContent=result.matched_count?`已同步到本项目中 ${result.matched_count} 道题目；重新生成相关题目即可生效。`:'本项目中没有需要新增同步的其他题目。';
    }catch(e){pronunciationError(row,e.message);}finally{state.editSaving=false;setBusy(state.busy);renderPreviewLocks();}
  }
  function addPronunciationRow(source='',replacement=''){
    const row={root:node('div','pronunciation-row'),source:node('input','text-input'),replacement:node('input','text-input'),error:node('p','pronunciation-error hidden')},number=pronunciationRows().length+1;
    const fromLabel=node('label','field-label','原文'),toLabel=node('label','field-label','希望这样读');row.source.value=source;row.source.placeholder='Qingdao';row.source.setAttribute('aria-label','读音原文 '+number);row.replacement.value=replacement;row.replacement.placeholder='Ching dow';row.replacement.setAttribute('aria-label','希望这样读 '+number);fromLabel.append(row.source);toLabel.append(row.replacement);const fields=node('div','pronunciation-fields');fields.append(fromLabel,toLabel);
    const buttons=node('div','pronunciation-actions');
    for(const[variant,label]of[['original','试听原文'],['adjusted','试听调整后']]){const b=node('button','button secondary small-button',label);b.type='button';b.addEventListener('click',()=>startPronunciationPreview(row,variant));buttons.append(b);}
    const remove=node('button','text-button pronunciation-remove','删除');remove.type='button';remove.addEventListener('click',()=>{invalidatePronunciationPreview();$('pronunciationRows')._rows=pronunciationRows().filter(item=>item!==row);row.root.remove();updateEditCounts();});buttons.append(remove);
    const syncBtn=node('button','text-button pronunciation-sync','同步到本项目全题');syncBtn.type='button';syncBtn.addEventListener('click',()=>syncPronunciationToProject(row));buttons.append(syncBtn);
    row.root.append(fields,buttons,row.error);$('pronunciationRows').append(row.root);$('pronunciationRows')._rows=[...pronunciationRows(),row];
    for(const input of[row.source,row.replacement])input.addEventListener('input',()=>{invalidatePronunciationPreview();updateEditCounts();});return row;
  }
  function openEdit(id){
    if(state.sourceDirty){message('请先保存当前 TXT 修改，再逐题编辑。','warning');return;}if(state.busy||isRunning()||state.runtime?.job_active||state.previewPending){message('请等待当前任务完成，或取消任务后再编辑。','warning');return;}
    const i=state.items.find(x=>x.id===id);if(!i)return;invalidatePronunciationPreview();state.editId=id;$('editHeading').textContent=`编辑第 ${state.items.indexOf(i)+1} 题`;$('editTopic').value=i.topic||'';$('editPart').value=i.part||'';$('editQuestion').value=i.question||'';$('editCues').value=(i.cues||[]).join('\n');$('editAnswer').value=i.answer||'';
    const pr=i.pronunciations||{},entries=Array.isArray(pr)?pr.map(p=>[p.from||p.original,p.to||p.replacement]):Object.entries(pr);$('pronunciationRows').replaceChildren();$('pronunciationRows')._rows=[];for(const[from,to]of entries)addPronunciationRow(from,to);if(!entries.length)addPronunciationRow();$('pronunciationDetails').open=entries.length>0;$('previewVoiceRole').value=normalize(i.answer)?'answer':'question';show($('editError'),false);updateEditCounts();editSnapshot=editValues();$('editDialog').showModal();renderPreviewLocks();
  }
  function editedItem(){
    const old=state.items.find(i=>i.id===state.editId),pronunciations={},seen=new Set();let firstError='';for(const row of pronunciationRows()){
      const from=normalize(row.source.value),to=normalize(row.replacement.value);let error='';if(!from&&!to){pronunciationError(row,'');continue;}if(!from||!to)error='请填写原文和希望的读法，两侧都不能为空。';else if(seen.has(from))error='原文重复，请合并为一条读音调整。';seen.add(from);pronunciationError(row,error);if(error)firstError||=error;else pronunciations[from]=to;
    }if(firstError)throw new Error(firstError);return{...old,topic:$('editTopic').value.trim()||'未分组',part:$('editPart').value?Number($('editPart').value):null,question:$('editQuestion').value.trim(),cues:$('editCues').value.split(/\r?\n/).map(s=>s.replace(/^\s*[-•]\s*/,'').trim()).filter(Boolean),answer:$('editAnswer').value.trim(),pronunciations};
  }
  function updateEditCounts(){try{const c=counts(editedItem());$('editCounts').textContent=`问题及提示点 ${c.prompt} 词 · 答案 ${c.answer} 词`;}catch{$('editCounts').textContent='请检查标出的读音调整。';}}
  function renderPreviewLocks(){
    const locked=state.editSaving,previewBusy=state.previewPending||!!state.previewCancel;
    for(const id of['submitEditButton','saveAndGenerateButton'])$(id).disabled=locked||previewBusy||state.busy||isRunning();
    for(const id of['editTopic','editPart','editQuestion','editCues','editAnswer','previewVoiceRole','addPronunciationButton','closeEditButton','cancelEditButton'])$(id).disabled=locked;
    for(const row of pronunciationRows()){row.source.disabled=locked;row.replacement.disabled=locked;for(const button of row.root.querySelectorAll('button'))button.disabled=locked||(button.textContent!=='删除'&&(previewBusy||state.busy||isRunning()||!!state.runtime?.job_active));}
    show($('cancelPronunciationPreview'),previewBusy);
  }
  async function cancelPreviewById(projectId,id){
    const path=`/api/projects/${projectId}/pronunciation-previews/${id}`;
    let result;
    try{result=await api(path,{method:'DELETE'});}catch(e){if(e.status===404)return;throw e;}
    while(['queued','loading','running','cancelling'].includes(result.status)){
      await new Promise(resolve=>setTimeout(resolve,150));
      try{result=await api(path);}catch(e){if(e.status===404)return;throw e;}
    }
  }
  function invalidatePronunciationPreview(){
    state.previewSerial++;if(state.previewPoll)clearTimeout(state.previewPoll);state.previewPoll=null;const audio=$('pronunciationPreviewAudio');stopAudioElement(audio);show(audio,false);$('pronunciationPreviewStatus').textContent='';
    const id=state.previewId,projectId=state.previewProjectId;state.previewId=null;
    if(id){
      state.previewPending=true;let confirmed=false;
      const cancel=cancelPreviewById(projectId,id).then(()=>{confirmed=true;}).catch(error=>{state.previewId=id;state.previewProjectId=projectId;$('pronunciationPreviewStatus').textContent='取消试听未确认，请再次点击取消：'+error.message;throw error;}).finally(()=>{if(state.previewCancel===cancel){state.previewCancel=null;state.previewPending=!confirmed;setBusy(state.busy);refreshRuntime().catch(report);}});state.previewCancel=cancel;cancel.catch(()=>{});
    }
    setBusy(state.busy);return state.previewCancel;
  }
  async function stopPronunciationPreview(){invalidatePronunciationPreview();if(state.previewRequest)await state.previewRequest;if(state.previewCancel)await state.previewCancel;if(state.previewPending)throw new Error('试听尚未停止，请稍候再试。');}
  async function pollPronunciationPreview(projectId,id,serial){
    try{const result=await api(`/api/projects/${projectId}/pronunciation-previews/${id}`);if(serial!==state.previewSerial||!$('editDialog').open)return;
      if(['completed','ready'].includes(result.status)){state.previewPending=false;$('pronunciationPreviewStatus').textContent='试听已生成。可重复播放；满意后再保存。';const audio=$('pronunciationPreviewAudio');audio.src=mediaUrl(result.audio_url||`/api/projects/${projectId}/pronunciation-previews/${id}/audio`);show(audio);setBusy(state.busy);refreshRuntime().catch(report);try{await audio.play?.();}catch{if(serial===state.previewSerial&&$('editDialog').open)$('pronunciationPreviewStatus').textContent='试听已生成，请点击播放器播放。';}return;}
      if(['failed','cancelled'].includes(result.status)){state.previewPending=false;state.previewId=null;$('pronunciationPreviewStatus').textContent=result.error||result.message||'试听已取消，可修改后重试。';setBusy(state.busy);refreshRuntime().catch(report);return;}
      $('pronunciationPreviewStatus').textContent=result.message||({'queued':'准备试听…','loading':'首次正在加载模型…','running':'正在生成短词试听…','cancelling':'正在取消试听…'}[result.status]||'正在生成试听…');state.previewPoll=setTimeout(()=>pollPronunciationPreview(projectId,id,serial),500);
    }catch(error){if(serial!==state.previewSerial)return;if(error.status===404){state.previewPending=false;state.previewId=null;$('pronunciationPreviewStatus').textContent='临时试听已过期，可点击重新试听。';setBusy(state.busy);return;}state.previewPending=true;$('pronunciationPreviewStatus').textContent='读取试听失败，请取消后重试：'+error.message;setBusy(state.busy);}
  }
  async function startPronunciationPreview(row,variant){
    if(state.busy||isRunning()||state.previewPending||state.previewCancel||state.runtime?.job_active){$('pronunciationPreviewStatus').textContent='当前任务运行中，请稍候再试听。';return;}
    let draft;try{if(!validateSettings())throw new Error('请先修正作答时间。');draft=editedItem();if(!draft.question)throw new Error('请先填写本题问题。');const source=normalize(row.source.value),replacement=normalize(row.replacement.value);if(!source||!replacement)throw new Error('请填写原文和希望的读法。');if(words(source)>20||words(replacement)>20||[...source].length>200||[...replacement].length>200)throw new Error('单词试听每侧最多 20 词、200 字符；仍可保存较长规则并更新整题试听。');const foldedBody=normalize([draft.question,...draft.cues,draft.answer].join('\n')).replace(/[’‘]/g,"'").toLowerCase(),foldedSource=source.replace(/[’‘]/g,"'").toLowerCase();if(!foldedBody.includes(foldedSource))throw new Error('原文必须出现在当前问题、提示点或答案中。');}catch(error){pronunciationError(row,error.message);return;}
    const draftSnapshot=editValues();try{await stopPronunciationPreview();}catch(error){$('pronunciationPreviewStatus').textContent='请先确认取消当前试听：'+error.message;return;}if(state.previewPending||state.editSaving||!$('editDialog').open||editValues()!==draftSnapshot)return;const serial=++state.previewSerial,projectId=state.project.id;state.previewPending=true;state.previewProjectId=projectId;$('pronunciationPreviewStatus').textContent='准备短词试听，首次需要加载模型…';setBusy(state.busy);
    const request=(async()=>{try{const result=await api(`/api/projects/${projectId}/pronunciation-previews`,{method:'POST',body:JSON.stringify({item_id:state.editId,draft,source:normalize(row.source.value),replacement:normalize(row.replacement.value),variant,voice_role:$('previewVoiceRole').value,settings:currentSettings(),client_revision:String(serial)})});if(serial!==state.previewSerial||!$('editDialog').open){state.previewId=result.id;state.previewProjectId=projectId;await invalidatePronunciationPreview();return;}state.previewId=result.id;await pollPronunciationPreview(projectId,result.id,serial);}catch(error){if(serial===state.previewSerial)$('pronunciationPreviewStatus').textContent='试听失败：'+error.message;if(!state.previewId&&!state.previewCancel)state.previewPending=false;}finally{if(state.previewRequest===request)state.previewRequest=null;setBusy(state.busy);}})();state.previewRequest=request;await request;
  }
  async function closeEdit(){
    if(state.editSaving)return;
    if($('editDialog').open&&editValues()!==editSnapshot){
      if(!await confirmAction('关闭编辑窗口会放弃本题尚未保存的修改。','放弃本题修改','放弃并关闭'))return;
    }
    try{await stopPronunciationPreview();$('editDialog').close();}catch(error){$('pronunciationPreviewStatus').textContent='试听尚未停止，请再次取消后关闭：'+error.message;}
  }
  async function saveEdit(event,updateRecording=false){
    event?.preventDefault();if(state.editSaving||state.previewPending||state.previewCancel)return;state.editSaving=true;renderPreviewLocks();
    try{if(!validateSettings())throw new Error('请先修正作答时间。');if(!validateExportOptions())throw new Error('请至少选择一种导出录音。');const item=editedItem();if(!item.question)throw new Error('请填写英文问题；答案可留空，无答案时只朗读问题。');await stopPronunciationPreview();const items=state.items.map(i=>i.id===item.id?item:i),projectId=state.project.id,snapshot=$('sourceText').value,settings=currentSettings(),export_options=currentExportOptions(),p=await api(`/api/projects/${projectId}`,{method:'PUT',body:JSON.stringify({items,settings,export_options})});
      if(state.project?.id!==projectId)return;if($('sourceText').value!==snapshot){state.project=p;$('editDialog').close();message('单题修改已保存；主编辑区的新修改已保留，请再次保存。','warning');return;}
      adoptProject(p,{preserveSelection:true});await refreshProjects();$('editDialog').close();if(updateRecording){setBusy(true);await refreshRuntime();if(state.project?.id!==projectId)throw new Error('项目已切换，本题修改已保存，请在原项目中更新录音。');state.editSaving=false;setBusy(false);await generate([item.id],true);}else message('修改已保存，录音待更新。可点击该题「重新生成」；更新全集后，手机中的旧文件需重新下载、导入。');
    }catch(e){const issues=e.data?.issues||(typeof e.data?.detail==='object'&&!Array.isArray(e.data?.detail)?e.data.detail.issues:[]);$('editError').textContent=e.message+(issues?.length?'\n'+issues.map(i=>i.message).join('\n'):'');show($('editError'));if(!$('editDialog').open)report(e);}finally{state.editSaving=false;setBusy(false);renderPreviewLocks();}
  }
  function markDirty(){clearQuestionSummary();state.sourceDirty=true;state.sourceCollapsed=false;$("sourceStatus").textContent="有未保存的修改，请保存并预览。";renderSourceCollapse();renderUsage();}
  function decodeTxtBuffer(buffer){
    const bytes=new Uint8Array(buffer);
    if(bytes.length>=2&&bytes[0]===0xFF&&bytes[1]===0xFE)return{text:new TextDecoder('utf-16le').decode(bytes.subarray(2)),encoding:'UTF-16LE'};
    if(bytes.length>=2&&bytes[0]===0xFE&&bytes[1]===0xFF)return{text:new TextDecoder('utf-16be').decode(bytes.subarray(2)),encoding:'UTF-16BE'};
    try{return{text:new TextDecoder('utf-8',{fatal:true}).decode(buffer).replace(/^\uFEFF/,''),encoding:'UTF-8'};}catch{}
    try{return{text:new TextDecoder('gb18030',{fatal:false}).decode(buffer).replace(/^\uFEFF/,''),encoding:'GBK/GB18030'};}catch{}
    throw new Error('无法识别 TXT 文件编码，请用记事本另存为 UTF-8 后重试。');
  }
  async function readFile(file){
    if(!file)return;
    if(state.busy||isRunning()||state.cleanupActive){message('请先完成当前操作，再载入 TXT。','warning');return;}
    if(!file.name.toLowerCase().endsWith('.txt')){message('请选择标准 .txt 文件，可参考 TXT 模板。','warning');return;}
    if(file.size>10*1024*1024){message('TXT 超过 10 MB，请拆分后导入。','warning');return;}
    const previous=$('sourceText').value;
    const prompt=state.project?'当前已打开项目「'+($('projectName').value.trim()||'未命名项目')+'」，载入新 TXT 会替换编辑区内容。若想保留原项目，可先点击左侧「＋」新建项目。':'载入 TXT 会替换编辑区内容，尚未保存的修改请先下载保存。';
    if(previous.trim()&&!await confirmAction(prompt,'载入 TXT'))return;
    try{
      const{text,encoding}=decodeTxtBuffer(await file.arrayBuffer());
      if(text.length>2000000){message('TXT 内容超过 200 万字符，请拆分后再导入。','error');return;}
      if($('sourceText').value!==previous){message('读取期间内容已修改，文件尚未载入，请重试。','warning');return;}
      state.sourceCollapsed=false;sourceEditor.setValue(text);renderIssues();
      if(!state.project)$('projectName').value=file.name.replace(/\.txt$/i,'').slice(0,80);
      markDirty();
      message(encoding==='UTF-8'?'已读取「'+file.name+'」，请检查格式并保存。':`已按 ${encoding} 编码自动转换读取「${file.name}」，请检查格式并保存。`);
    }catch(err){message(err.message||'无法读取该 TXT 文件，请用记事本另存为 UTF-8 后重试。','error');}
  }
  function clearWorkspace(){if(state.poll)clearTimeout(state.poll);state.project=null;state.items=[];state.selected.clear();clearQuestionSummary();state.job=null;state.sourceDirty=false;state.sourceCollapsed=false;state.page=0;state.searchQuery="";state.partFilter="all";state.topicFilter="";$("questionSearch").value="";$('questionFilter').value='all';syncPartPills();refreshTopicFilter();$('projectName').value='我的口语练习';sourceEditor.setValue('');$('sourceStatus').textContent='每题用 Q: 标注问题；A: 可留空或省略，无答案时只朗读问题。';renderSettings();renderExportOptions();renderQuestions();renderIssues();renderJob();show($('exportPanel'),false);message('');$('sourceText').focus();}
  async function resetProject(){if(state.busy||isRunning()||state.cleanupActive)return;if(window.samHasUnsavedChanges()&&!await confirmAction('新建项目会放弃当前尚未保存的修改。','新建项目'))return;clearWorkspace();refreshProjects().catch(report);}

  function renderAnswerControls(chosen){const hasAnswers=!chosen.length||chosen.some(item=>!!normalize(item.answer));renderPauseValidation();show($("answerVoiceField"),hasAnswers);$("recordingNote").textContent=chosen.length&&!hasAnswers?"本次所选题目均无答案，只朗读问题和提示点。":"按每题内容自动朗读；有答案的题目使用回答声线与问答停顿。";}
  function readyForRecording(item){return !Array.isArray(state.project?.ready_ids)||state.project.ready_ids.includes(item.id);}
  function suggestedSelection(){const chosen=[];for(const item of state.items){if(!readyForRecording(item))continue;if(state.info?.edition==="full"||!selectionUsage([...chosen,item]).errs.length)chosen.push(item);if(state.info?.edition!=="full"&&chosen.length===3)break;}return new Set(chosen.map(i=>i.id));}
  const repair=window.FormatRepair.create({document,sourceEditor:window.SourceEditor,getSource:()=>$("sourceText").value,confirmDiscard:confirmAction,onMessage:message,onApply:async text=>{sourceEditor.setValue(text);renderIssues();markDirty();await preview();}});
  function showPreviewResult(p,text){renderIssues(p.issues||[]);renderQuestionSummary(p,text);if(!p.valid){repair.open(text,p);message("发现格式问题，可在弹窗中直接修改对应片段。","warning");return false;}const only=p.question_only_count??(p.items||[]).filter(i=>!normalize(i.answer)).length,qa=p.qa_count??(p.items||[]).length-only;message(`格式检查完成，共 ${p.items?.length||0} 题：问答 ${qa} 题、纯问题 ${only} 题。${p.content_issues?.length?" 部分内容暂不适合朗读，已列出供修改。":"可以保存并选择题目制作。"}`);if(p.content_issues?.length)renderIssues(p.content_issues);return true;}
  function selectedBank(){return state.banks.find(b=>b.id===$("bankSelect").value);}
  function renderBankInfo(){const b=selectedBank();const notice=state.bankNotice||"上一季参考题库，后续新题出现后会陆续更新；也可随时导入自己的 TXT。";$("bankInfo").textContent=b?`${b.question_count} 题 · ${b.topics} 个话题 · ${b.cue_points} 个提示点 · ${b.version}。${notice}`:"暂时无法读取内置题库，仍可载入自己的 TXT。";}
  async function loadBanks(){const data=await api("/api/banks");state.banks=data.banks||[];state.bankNotice=typeof data.notice==="string"?data.notice:"";$("bankSelect").replaceChildren(...state.banks.map(b=>{const o=node("option","",b.title);o.value=b.id;return o;}));$("bankSelect").value=state.banks[0]?.id||"";for(const id of["bankSelect","downloadBankButton","useBankButton"])$(id).disabled=!state.banks.length;$("emptyUseBankButton").disabled=!state.banks.length;renderBankInfo();}
  async function bankResponse(bank){const response=await fetch(bank.download_url||`/api/banks/${encodeURIComponent(bank.id)}`,{headers:{"X-App-Token":token},cache:"no-store"});if(!response.ok)throw new Error("题库读取失败，请重新打开软件后重试。");return response;}
  async function bankText(bank){return(await bankResponse(bank)).text();}
  async function downloadBank(bank){const response=await bankResponse(bank);downloadBlob(bank.filename||bank.title+".txt",new Blob([await response.arrayBuffer()],{type:"text/plain;charset=utf-8"}));}
  async function useBank(){const bank=selectedBank();if(!bank||state.busy||isRunning())return;if(!validateSettings()||!validateExportOptions())return;const previousText=$("sourceText").value,previousName=$("projectName").value,previousSettings=currentSettings(),export_options=currentExportOptions(),inputs=generationInputsSnapshot();if((state.sourceDirty||state.settingsDirty||state.exportDirty)&&!await confirmAction("使用题库将创建新项目，并替换编辑区尚未保存的内容。可先取消并下载当前 TXT。","使用内置题库","创建新项目"))return;setBusy(true);try{const text=await bankText(bank);if($("sourceText").value!==previousText||$("projectName").value!==previousName){message("读取期间内容已修改，题库尚未载入。","warning");return;}const settings=previousSettings,p=await api("/api/projects",{method:"POST",body:JSON.stringify({name:bank.title,text,settings,export_options})});if($("sourceText").value!==previousText||$("projectName").value!==previousName||generationInputsSnapshot()!==inputs){await refreshProjects();message("题库新项目已保存到左侧。当前编辑区的新修改已保留。","warning");return;}adoptProject(p);await refreshProjects();message(`已创建「${bank.title}」，共 ${state.items.length} 题。可直接选题制作，或先微调答案；无答案时只朗读问题。`);}catch(e){report(e);}finally{setBusy(false);}}
  function playVoiceSample(voiceId){
    const voice=(state.info?.voices||[]).find(v=>v.id===voiceId);
    const sampleUrl=voice?.sample_url||`/api/voice-samples/${encodeURIComponent(voiceId)}`;
    const audio=$("voiceSampleAudio");
    stopAudioElement(audio);
    audio.src=mediaUrl(sampleUrl);
    audio.play?.()?.catch?.(()=>message("浏览器阻止了自动试听，请重试或直接制作一题试听。","warning"));
  }
  async function saveExportToFolder(){
    if(!state.project||!window.pywebview?.api?.choose_export_folder||state.busy||isRunning()||state.exportFolderSaving)return;
    state.exportFolderSaving=true;setBusy(state.busy);
    try{
      const destination=await window.pywebview.api.choose_export_folder();
      if(!destination)return;
      const result=await api(`/api/projects/${encodeURIComponent(state.project.id)}/exports/save-to-folder`,{method:"POST",body:JSON.stringify({destination})});
      message(`已将 ${result.file_count} 个成品文件保存到「${result.path}」，可直接打开 index.html 播放或导入手机。`);
    }catch(e){report(e);}finally{state.exportFolderSaving=false;setBusy(state.busy);}
  }
  function renderDistributionUI(){
    const dist=state.info?.distribution||{};
    $("editionBadge").textContent=state.info?.edition==="trial"?"限额测试":"免费开源版";
    $("supportButton").textContent="免费开源 · 支持作者";
    const qrCodes=Array.isArray(dist.tip_qr_codes)?dist.tip_qr_codes.filter(q=>q&&typeof q.url==="string"&&/^\/api\/support-qr\/(?:wechat|alipay)$/.test(q.url)):[];
    const qrGrid=$("supportQrGrid");
    qrGrid.replaceChildren(...qrCodes.map(qr=>{
      const card=node("figure","support-qr-card");
      const img=node("img","support-qr-img");
      img.src=mediaUrl(qr.url);
      img.alt=qr.label||qr.id;
      img.loading="lazy";
      card.append(img,node("figcaption","small",qr.label||qr.id));
      return card;
    }));
    show($("supportQrSection"),qrCodes.length>0);
    const mapping=[["supportTipLink",dist.support_url],["supportBundlesLink",dist.bundles_url],["supportAuthorLink",dist.author_url],["supportRepoLink",dist.repository_url]];
    let visibleLinks=qrCodes.length;
    for(const[id,raw]of mapping){const href=safeHttpsUrl(raw);show($(id),!!href);if(href){$(id).href=href;visibleLinks++;}}
    show($("supportLinksEmpty"),visibleLinks===0);
    if(dist.next_app_note)$("supportNextAppNote").textContent=String(dist.next_app_note);
  }

  $("toggleSourceButton").addEventListener("click",()=>{state.sourceCollapsed=!state.sourceCollapsed;renderSourceCollapse();if(!state.sourceCollapsed)sourceEditor.refresh();});
  $("expandSourceButton").addEventListener("click",()=>{state.sourceCollapsed=false;renderSourceCollapse();sourceEditor.refresh();$("sourceText").focus();});
  $("sourceText").addEventListener("input",()=>{renderIssues();markDirty();});$("projectName").addEventListener("input",markDirty);$("previewButton").addEventListener("click",preview);$("saveButton").addEventListener("click",saveSource);$("newProjectButton").addEventListener("click",resetProject);
  $("exampleButton").addEventListener("click",async()=>{if($("sourceText").value.trim()&&!await confirmAction("将用三题示例替换编辑区内容，尚未保存的修改会被替换。","载入示例"))return;state.sourceCollapsed=false;sourceEditor.setValue(helpAssets.example);renderIssues();markDirty();});
  $("emptyUseBankButton").addEventListener("click",useBank);$("emptyExampleButton").addEventListener("click",()=>$("exampleButton").click());$("emptyUploadButton").addEventListener("click",()=>$("fileInput").click());
  $("formatHelperButton").addEventListener("click",()=>{$("formatPromptStatus").textContent="";$("formatPromptDialog").showModal();});
  $("closeFormatPromptButton").addEventListener("click",()=>$("formatPromptDialog").close());
  $("copyFormatPromptButton").addEventListener("click",()=>{
    const box=$("formatPromptText");box.focus();box.select();
    let copied=false;
    try{copied=Boolean(document.execCommand?.("copy"));}catch{}
    $("formatPromptStatus").textContent=copied?"已复制到剪贴板，可直接粘贴给任意大语言模型整理题库。":"已全选提示词，请按 Ctrl+C 复制。";
  });
  $("templateButton").addEventListener("click",()=>download("口语问答模板.txt",helpAssets.example));$("downloadCurrentButton").addEventListener("click",()=>{if(!$("sourceText").value.trim())return message("编辑区还没有内容。","warning");download(($("projectName").value.trim()||"我的口语练习").replace(/[<>:"/\\|?*]/g,"_")+".txt",$("sourceText").value);});$("bankSelect").addEventListener("change",renderBankInfo);$("useBankButton").addEventListener("click",useBank);$("downloadBankButton").addEventListener("click",async()=>{const b=selectedBank();if(!b)return;try{await downloadBank(b);}catch(e){report(e);}});
  $("fileInput").addEventListener("change",e=>{readFile(e.target.files[0]);e.target.value="";});$("dropZone").addEventListener("click",()=>$("fileInput").click());$("dropZone").addEventListener("keydown",e=>{if(e.key==="Enter"||e.key===" "){e.preventDefault();$("fileInput").click();}});
  $("dropZone").addEventListener("dragenter",e=>{e.preventDefault();state.dragDepth++;$("dropZone").classList.add("dragover");});
  $("dropZone").addEventListener("dragover",e=>{e.preventDefault();$("dropZone").classList.add("dragover");});
  $("dropZone").addEventListener("dragleave",e=>{e.preventDefault();state.dragDepth=Math.max(0,state.dragDepth-1);if(state.dragDepth===0)$("dropZone").classList.remove("dragover");});
  $("dropZone").addEventListener("drop",e=>{e.preventDefault();state.dragDepth=0;$("dropZone").classList.remove("dragover");readFile(e.dataTransfer?.files?.[0]);});
  $("previousSummaryButton").addEventListener("click",()=>{state.summaryPage--;renderSummaryPage();});$("nextSummaryButton").addEventListener("click",()=>{state.summaryPage++;renderSummaryPage();});
  $("selectAll").addEventListener("change",()=>selectMatching($("selectAll").checked));$("questionSearch").addEventListener("input",()=>{if(state.searchTimer)clearTimeout(state.searchTimer);state.searchTimer=setTimeout(()=>{state.searchQuery=$("questionSearch").value;state.page=0;renderQuestions();},150);});$("clearQuestionSearch").addEventListener("click",clearQuestionSearch);$("questionFilter").addEventListener("change",()=>{state.page=0;renderQuestions();});
  $("partFilterPills").addEventListener("click",e=>{const b=e.target.closest("button[data-value]");if(!b)return;state.partFilter=b.dataset.value;state.page=0;syncPartPills();renderQuestions();});
  $("topicFilter").addEventListener("change",()=>{state.topicFilter=$("topicFilter").value;state.page=0;renderQuestions();});
  $("previousPageButton").addEventListener("click",()=>{state.page--;renderQuestions();});$("nextPageButton").addEventListener("click",()=>{state.page++;renderQuestions();});
  $("previewQuestionVoice").addEventListener("click",()=>playVoiceSample($("questionVoice").value));
  $("previewAnswerVoice").addEventListener("click",()=>playVoiceSample($("answerVoice").value));
  $("practicePresets").addEventListener("click",e=>{const b=e.target.closest("button[data-value]");if(b)applyPreset(b.dataset.value);});
  for(const id of["questionVoice","answerVoice"])$(id).addEventListener("change",()=>{state.settingsDirty=true;refreshRenderedCards();renderExports();});
  for(const[id,key]of[["speedOptions","speed"],["pauseOptions","pause"]])$(id).addEventListener("click",e=>{if(state.busy||isRunning())return;const b=e.target.closest("button[data-value]");if(!b)return;state[key]=Number(b.dataset.value);state.settingsDirty=true;for(const x of $(id).querySelectorAll("button")){const active=x===b;x.classList.toggle("active",active);x.setAttribute("aria-pressed",String(active));}refreshRenderedCards();renderExports();});
  for(const[,id]of UNANSWERED_PAUSES)$(id).addEventListener("input",()=>{state.settingsDirty=true;renderPauseValidation();refreshRenderedCards();renderExports();renderUsage();});
  for(const id of['includeFull','includeSegments'])$(id).addEventListener('change',()=>{state.exportDirty=JSON.stringify(currentExportOptions())!==JSON.stringify(state.project?.export_options||(state.project?{include_full:true,include_segments:false}:{include_full:false,include_segments:true}));renderExportValidation();renderUsage();renderExports();});
  $("generateButton").addEventListener("click",()=>generate());
  $("cancelButton").addEventListener("click",async()=>{if(state.cancelInFlight||!state.project)return;state.cancelInFlight=true;$("cancelButton").disabled=true;try{const j=await api(`/api/projects/${state.project.id}/job/cancel`,{method:"POST"});state.job=j.job||j;renderJob();startPolling();}catch(e){report(e);}finally{state.cancelInFlight=false;renderJob();}});
  $("resumeButton").addEventListener("click",resumeJob);
  $("saveExportFolderButton").addEventListener("click",saveExportToFolder);
  $("editForm").addEventListener("submit",event=>saveEdit(event));$("saveAndGenerateButton").addEventListener("click",event=>saveEdit(event,true));$("addPronunciationButton").addEventListener("click",()=>{addPronunciationRow();$("pronunciationDetails").open=true;updateEditCounts();});for(const id of["editQuestion","editCues","editAnswer","editTopic","editPart"])$(id).addEventListener("input",()=>{invalidatePronunciationPreview();updateEditCounts();});$("previewVoiceRole").addEventListener("change",invalidatePronunciationPreview);$("cancelPronunciationPreview").addEventListener("click",invalidatePronunciationPreview);for(const id of["closeEditButton","cancelEditButton"])$(id).addEventListener("click",closeEdit);$("editDialog").addEventListener("cancel",e=>{e.preventDefault();closeEdit();});
  $("helpButton").addEventListener("click",()=>$("helpDialog").showModal());$("closeHelpButton").addEventListener("click",()=>$("helpDialog").close());
  $("closeSupportButton").addEventListener("click",()=>$("supportDialog").close());
  $("shutdownButton").addEventListener("click",requestPageExit);
  window.addEventListener("beforeunload",e=>{if(!window.samExitApproved&&window.samHasUnsavedChanges()){e.preventDefault();e.returnValue="";}});
  document.addEventListener?.("click",e=>{for(const row of $("projectList").children){const menu=row.children?.[1];if(menu?.open&&!menu.contains?.(e.target))menu.open=false;}});
  async function loadHelpAssets(){
    const assets=await api("/api/help-assets");
    if(typeof assets.example!=="string"||!assets.example.trim())throw new Error("三题示例资源不完整。");
    helpAssets.example=assets.example;
    for(const id of["exampleButton","templateButton","emptyExampleButton"])$(id).disabled=false;
  }
  async function init(){
    try{
      state.info=await api("/api/info");
      renderDistributionUI();
      if(state.info.voices?.length){for(const[id,def]of[["questionVoice","af_heart"],["answerVoice","am_michael"]]){$(id).replaceChildren(...state.info.voices.map(v=>{const o=node("option","",v.name||v.id);o.value=v.id;return o;}));$(id).value=def;}}
      const m=state.info.model||{};const unavailable=m.ready===false||m.available===false;
      renderModelInfo();
      if(unavailable)message(m.message||m.error||"模型尚未就绪，请参考软件随附说明。","warning");
      try{await loadHelpAssets();}catch(e){message(`三题示例读取失败：${e.message}。仍可直接导入自己的 TXT。`,"warning");}
      try{await loadBanks();}catch{renderBankInfo();}
      await refreshProjects();renderSettings();renderExportOptions();renderUsage();await refreshUpdates();
      try{await refreshRuntime();}catch(e){message(`无法读取本机运行状态：${e.message}，请重新打开软件。`,"warning");}
    }catch(e){
      $("editionBadge").textContent="连接失败";
      message(e.status===401||e.status===403?"访问凭证无效。请通过软件启动器重新打开页面。":`无法连接本机服务：${e.message}。请通过软件启动器重新打开。`,"error");
    }
  }

  $('supportButton').addEventListener('click',()=>{renderDistributionUI();$('supportDialog').showModal();});
  function renderUpdates(u){
    $('versionStatus').textContent=`当前版本 ${u.current_version} · ${u.channel==='stable'?'稳定版更新渠道':'候选版渠道'}`;
    $('automaticUpdates').checked=u.automatic;$('automaticUpdates').disabled=!u.configured;
    $('checkUpdatesButton').disabled=!u.configured||u.state==='checking';
    $('updatesStatus').textContent=u.message;
    $('updateNotes').textContent=u.available?`${u.available.version} · ${u.available.published_at.slice(0,10)}\n${u.available.notes}`:'';
    show($('updateDownloadLink'),!!u.available);if(u.available)$('updateDownloadLink').href=u.download_page;
    show($('updateBadge'),!!u.available);
    if(state.updatesPoll){clearTimeout(state.updatesPoll);state.updatesPoll=null;}
    if(u.state==='checking'&&state.updatesPollCount<6){
      state.updatesPollCount++;
      state.updatesPoll=setTimeout(()=>refreshUpdates().catch(()=>{}),2000);
    }else if(u.state!=='checking'){state.updatesPollCount=0;}
  }
  async function refreshUpdates(){renderUpdates(await api('/api/updates'));}
  $('updatesButton').addEventListener('click',async()=>{try{await refreshUpdates();$('updatesDialog').showModal();}catch(e){report(e);}});
  $('closeUpdatesButton').addEventListener('click',()=>$('updatesDialog').close());
  $('automaticUpdates').addEventListener('change',async()=>{try{renderUpdates(await api('/api/updates',{method:'PUT',body:JSON.stringify({automatic:$('automaticUpdates').checked})}));}catch(e){report(e);await refreshUpdates();}});
  $('checkUpdatesButton').addEventListener('click',async()=>{$('checkUpdatesButton').disabled=true;$('updatesStatus').textContent='正在检查新版本…';state.updatesPollCount=0;try{renderUpdates(await api('/api/updates/check',{method:'POST'}));}catch(e){$('updatesStatus').textContent=e.message;$('checkUpdatesButton').disabled=false;}});
  $('migrationButton').addEventListener('click',()=>{if($('updatesDialog').open)$('updatesDialog').close();$('migrationDialog').showModal();});$('closeMigrationButton').addEventListener('click',()=>$('migrationDialog').close());
  $('migrationSource').addEventListener('input',()=>{state.migrationSource=null;$('importMigrationButton').disabled=true;$('migrationResult').textContent='';});
  function nativeReady(){show($('chooseMigrationButton'),!!window.pywebview?.api?.choose_migration_folder);renderExports();}
  window.addEventListener('pywebviewready',nativeReady);nativeReady();
  $('chooseMigrationButton').addEventListener('click',async()=>{try{const p=await window.pywebview.api.choose_migration_folder();if(p){$('migrationSource').value=p;state.migrationSource=null;$('importMigrationButton').disabled=true;}}catch(e){$('migrationResult').textContent='无法打开文件夹选择器，可直接粘贴路径。';}});
  $('previewMigrationButton').addEventListener('click',async()=>{const source=$('migrationSource').value.trim();if(!source){$('migrationResult').textContent='请先选择或粘贴旧版 data 文件夹路径。';return;}state.migrationSource=null;$('importMigrationButton').disabled=true;$('previewMigrationButton').disabled=true;try{const r=await api('/api/migration/preview',{method:'POST',body:JSON.stringify({source})});if(source!==$('migrationSource').value.trim())return;const list=r.projects.map(p=>`${p.name} · ${p.items} 题${p.conflict?' · 已存在，不能覆盖':''}`).join('\n');$('migrationResult').textContent=`共 ${r.project_count} 个项目，约 ${(r.total_bytes/1048576).toFixed(1)} MB。\n${list}`;if(!r.conflicts.length){state.migrationSource=source;$('importMigrationButton').disabled=false;}}catch(e){$('migrationResult').textContent=e.message;}finally{$('previewMigrationButton').disabled=false;}});
  $('importMigrationButton').addEventListener('click',async()=>{const source=state.migrationSource;if(!source||source!==$('migrationSource').value.trim()||state.busy||isRunning())return;if(!await confirmAction('将复制已检查的旧项目和录音，原目录保留。请确保旧版已退出。','导入旧数据','开始复制'))return;setBusy(true);$('previewMigrationButton').disabled=true;try{const r=await api('/api/migration/import',{method:'POST',body:JSON.stringify({source})});state.migrationSource=null;$('migrationResult').textContent=`已导入 ${r.project_count} 个项目，旧目录保持原样。可从左侧打开。`;await refreshProjects();}catch(e){$('migrationResult').textContent=e.message;}finally{$('previewMigrationButton').disabled=false;setBusy(false);}});

  init();
})();
