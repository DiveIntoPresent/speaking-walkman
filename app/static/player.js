/* Self-contained offline player: search keeps global track/time identities. */
(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else { root.QuestionPlayer = factory(); root.QuestionPlayer.create(root.document, root.QuestionSearch); }
}(typeof globalThis === 'object' ? globalThis : this, function () {
  'use strict';

  function create(document, search) {
    const data = JSON.parse(document.getElementById('catalogue').textContent);
    const audio = document.getElementById('audio'), lyric = document.getElementById('lyric');
    const status = document.getElementById('status'), query = document.getElementById('track-search');
    const clear = document.getElementById('clear-search'), count = document.getElementById('search-count');
    const empty = document.getElementById('search-empty'), partSelect = document.getElementById('part');
    const speedSelect = document.getElementById('speed'), rewindButton = document.getElementById('rewind-5');
    const loopButton = document.getElementById('loop-item'), blindButton = document.getElementById('blind-mode');
    const parts = Array.isArray(data.audio_parts) ? data.audio_parts : [];
    const rows = Array.from(document.querySelectorAll('[data-track-index]'));
    let item = null, pending = null, activeTrack = null, playbackMessage = '';
    let mode = parts.length ? 'parts' : 'full', partIndex = parts.length ? 0 : null;
    let loopItem = false, blindMode = false, currentLyric = '', searchTimer = null;

    function uri(path) { return String(path).split('/').map(encodeURIComponent).join('/'); }
    function label() { return mode === 'item' ? '单题播放' : mode === 'parts' ? '分段播放 · 第 ' + (partIndex + 1) + ' / ' + parts.length + ' 段' : '全集播放'; }
    function renderLyric() {
      if (blindMode) {
        lyric.textContent = currentLyric ? '（盲听模式已开启 · 点击“显示字幕”查看）' : '';
      } else {
        lyric.textContent = currentLyric;
      }
    }
    function highlightActiveRow() {
      rows.forEach(function (row, index) {
        if (row.classList && typeof row.classList.toggle === 'function') {
          row.classList.toggle('is-active', activeTrack === index);
        }
      });
    }
    function updateStatus() {
      let message = playbackMessage;
      if (loopItem) message += (message ? ' · ' : '') + '单题循环中';
      if (activeTrack !== null && rows[activeTrack] && rows[activeTrack].hidden) message += (message ? ' · ' : '') + '当前播放题目未显示在搜索结果中';
      status.textContent = message;
      highlightActiveRow();
    }
    function applyPlaybackRate() {
      if (speedSelect) {
        const rate = Number(speedSelect.value || 1);
        if (Number.isFinite(rate) && rate > 0) audio.playbackRate = rate;
      }
    }
    function setSource(src, frame, nextMode, nextItem, nextPart) {
      const same = audio.getAttribute('src') === uri(src) && mode === nextMode && item === nextItem && partIndex === nextPart;
      mode = nextMode; item = nextItem; partIndex = nextPart; activeTrack = nextItem;
      if (partSelect && nextPart !== null) partSelect.value = String(nextPart);
      playbackMessage = label() + (item === null ? '' : ' · 第 ' + (item + 1) + ' 题');
      currentLyric = ''; renderLyric();
      if (same && audio.readyState !== 0) {
        pending = null;
        audio.currentTime = frame / 24000;
        applyPlaybackRate();
        audio.play().catch(function () { playbackMessage = '请点击播放按钮开始播放。'; updateStatus(); });
      } else {
        pending = frame / 24000;
        if (!same) { audio.src = uri(src); audio.load(); }
        else { audio.load(); }
      }
      updateStatus();
    }
    function playPart(index, localFrame) {
      if (!parts[index]) return;
      setSource(parts[index].mp3, localFrame || 0, 'parts', null, index);
    }
    function seek(globalFrame) {
      if (mode === 'full' && data.full_mp3) setSource(data.full_mp3, globalFrame, 'full', null, null);
      else if (parts.length) {
        let found = parts.length - 1;
        for (let index = 0; index < parts.length; index += 1) {
          if (globalFrame < parts[index].global_start_frame + parts[index].duration_frames) { found = index; break; }
        }
        playPart(found, Math.max(0, globalFrame - parts[found].global_start_frame));
      } else if (data.full_mp3) setSource(data.full_mp3, globalFrame, 'full', null, null);
    }
    function renderSearch() {
      let visible = 0;
      rows.forEach(function (row, index) {
        const track = data.tracks[index];
        row.hidden = !search.matches(track, index + 1, query.value);
        if (!row.hidden) visible += 1;
        const topicEl = row.querySelector('.topic-label');
        if (topicEl) {
          topicEl.replaceChildren();
          search.appendHighlight(topicEl, track.topic || '未分组', query.value, document);
        }
        const question = row.querySelector('.question-text'); question.replaceChildren();
        search.appendHighlight(question, track.question || '', query.value, document);
        const excerpt = row.querySelector('.search-excerpt'), match = row.hidden ? null : search.excerpt(track, query.value);
        excerpt.replaceChildren(); excerpt.hidden = !match;
        if (match) {
          const field = match.field === 'answer' ? '答案' : match.field === 'cues' ? '提示点' : match.field;
          excerpt.appendChild(document.createTextNode(field + '：'));
          search.appendHighlight(excerpt, match.text, query.value, document);
        }
      });
      count.textContent = '显示 ' + visible + ' / ' + data.tracks.length + ' 题';
      clear.disabled = !query.value; empty.hidden = visible !== 0; updateStatus();
    }
    function clearSearch() {
      if (searchTimer !== null && typeof clearTimeout === 'function') { clearTimeout(searchTimer); searchTimer = null; }
      query.value = ''; renderSearch(); query.focus();
    }

    audio.addEventListener('loadedmetadata', function () {
      applyPlaybackRate();
      if (pending !== null) {
        audio.currentTime = pending; pending = null;
        audio.play().catch(function () { playbackMessage = '请点击播放按钮开始播放。'; updateStatus(); });
      }
    });
    const fullButton = document.getElementById('full'), partsButton = document.getElementById('parts');
    if (fullButton) { fullButton.disabled = !data.full_mp3; fullButton.addEventListener('click', function () { if (data.full_mp3) setSource(data.full_mp3, 0, 'full', null, null); }); }
    if (partsButton) {
      partsButton.disabled = !parts.length;
      partsButton.addEventListener('click', function () {
        const chosen = partSelect && partSelect.value !== '' ? Number(partSelect.value) : 0;
        playPart(Number.isInteger(chosen) && parts[chosen] ? chosen : 0, 0);
      });
    }
    if (partSelect) partSelect.addEventListener('change', function () { if (partSelect.value !== '') playPart(Number(partSelect.value), 0); });
    if (speedSelect) speedSelect.addEventListener('change', applyPlaybackRate);
    if (rewindButton) rewindButton.addEventListener('click', function () { audio.currentTime = Math.max(0, (audio.currentTime || 0) - 5); });
    if (loopButton) loopButton.addEventListener('click', function () {
      loopItem = !loopItem;
      loopButton.textContent = loopItem ? '取消单题循环' : '单题循环';
      if (loopButton.classList && typeof loopButton.classList.toggle === 'function') loopButton.classList.toggle('active', loopItem);
      if (typeof loopButton.setAttribute === 'function') loopButton.setAttribute('aria-pressed', String(loopItem));
      updateStatus();
    });
    if (blindButton) blindButton.addEventListener('click', function () {
      blindMode = !blindMode;
      blindButton.textContent = blindMode ? '显示字幕' : '盲听模式';
      if (blindButton.classList && typeof blindButton.classList.toggle === 'function') blindButton.classList.toggle('active', blindMode);
      if (typeof blindButton.setAttribute === 'function') blindButton.setAttribute('aria-pressed', String(blindMode));
      if (lyric.classList && typeof lyric.classList.toggle === 'function') lyric.classList.toggle('is-blind', blindMode);
      renderLyric();
    });
    document.getElementById('topic').addEventListener('change', function (event) {
      if (event.target.value !== '') {
        seek(Number(event.target.value));
        event.target.value = '';
      }
    });
    document.querySelectorAll('[data-seek]').forEach(function (button) { button.addEventListener('click', function () { seek(data.tracks[Number(button.dataset.seek)].start_frame); }); });
    document.querySelectorAll('[data-item]').forEach(function (button) { button.addEventListener('click', function () { const index = Number(button.dataset.item); setSource(data.tracks[index].mp3, 0, 'item', index, null); }); });
    audio.addEventListener('timeupdate', function () {
      const offset = mode === 'item' ? data.tracks[item].start_frame : mode === 'parts' ? parts[partIndex].global_start_frame : 0;
      let frame = Math.round(audio.currentTime * 24000) + offset;
      const limit = mode === 'item' ? data.tracks[item].duration_frames : mode === 'parts' ? parts[partIndex].duration_frames : null;
      const afterEnd = limit !== null && frame >= offset + limit;
      if (afterEnd) frame = offset + limit - 1;
      let lo = 0, hi = data.segments.length - 1, found = null;
      while (lo <= hi) {
        const mid = (lo + hi) >> 1, segment = data.segments[mid];
        if (segment.start_frame <= frame) { found = segment; lo = mid + 1; } else hi = mid - 1;
      }
      currentLyric = !afterEnd && found && frame < found.end_frame ? found.text : '';
      renderLyric();
      if (mode !== 'item') {
        let left = 0, right = data.tracks.length - 1; activeTrack = null;
        while (left <= right) {
          const mid = (left + right) >> 1;
          if (data.tracks[mid].start_frame <= frame) { activeTrack = mid; left = mid + 1; } else right = mid - 1;
        }
      } else activeTrack = item;
      playbackMessage = label() + (activeTrack === null ? '' : ' · 第 ' + (activeTrack + 1) + ' 题'); updateStatus();
    });
    audio.addEventListener('ended', function () {
      currentLyric = ''; renderLyric();
      if (loopItem && mode === 'item' && item !== null) {
        audio.currentTime = 0;
        applyPlaybackRate();
        audio.play().catch(function () {});
        return;
      }
      if (mode === 'parts' && partIndex + 1 < parts.length) playPart(partIndex + 1, 0);
      else { playbackMessage = label() + ' · 播放完成'; updateStatus(); }
    });
    audio.addEventListener('error', function () { playbackMessage = '无法读取音频，请保留 index.html、录音文件和 tracks 文件夹的相对位置。'; updateStatus(); });
    query.addEventListener('input', renderSearch);
    clear.addEventListener('click', clearSearch);
    document.getElementById('empty-clear-search').addEventListener('click', clearSearch);
    if (parts.length) { audio.src = uri(parts[0].mp3); if (partSelect) partSelect.value = '0'; }
    else if (data.full_mp3) audio.src = uri(data.full_mp3);
    playbackMessage = label(); renderSearch();
    return {renderSearch: renderSearch, getState: function () { return {item: item, activeTrack: activeTrack, pending: pending, mode: mode, partIndex: partIndex, loopItem: loopItem, blindMode: blindMode}; }};
  }
  return {create: create};
}));
