(() => {
  'use strict';

  const $ = s => document.querySelector(s);
  const video = $('#videoPlayer');
  const viewer = $('#viewer');
  const stage = $('#viewerStage');
  const pathNode = $('#viewerPath');
  const compatBtn = $('#compatBtn');
  const notice = $('#playerNotice');
  const noticeTitle = $('#playerNoticeTitle');
  const noticeText = $('#playerNoticeText');
  if (!video || !viewer || !stage || !pathNode) return;

  // This file is deliberately NOT a second player controller. smart_ui.js owns
  // media probing, source selection, video.src and compatibility jobs. Keeping
  // one source owner avoids src/load/probe races that can wedge Chromium.

  let lastMediaTime = 0;
  let lastWallTime = 0;
  let lastSeekAt = 0;
  let anomalies = [];
  let stalls = [];
  let unstableNotifiedAt = 0;

  function showPassiveNotice(title, text) {
    if (!notice) return;
    if (noticeTitle) noticeTitle.textContent = title;
    if (noticeText) noticeText.textContent = text;
    notice.classList.remove('hidden');
    compatBtn?.classList.add('recommended');
  }

  function resetWatchdog() {
    lastMediaTime = Number(video.currentTime) || 0;
    lastWallTime = performance.now();
    lastSeekAt = performance.now();
    anomalies = [];
    stalls = [];
  }

  function markUnstable(reason) {
    if (!viewer.open || video.seeking) return;
    const now = performance.now();
    if (now - unstableNotifiedAt < 6000) return;
    unstableNotifiedAt = now;
    try { video.pause(); } catch {}
    showPassiveNotice('浏览器播放时间轴不稳定', `${reason}。建议使用“兼容播放”或系统播放器，LocalHub 不会自动启动后台转码。`);
  }

  // Normal web-player interaction. No media source mutation happens here.
  video.style.cursor = 'pointer';
  video.addEventListener('click', event => {
    if (event.button && event.button !== 0) return;
    event.preventDefault();
    event.stopPropagation();
    if (!video.currentSrc && !video.src) return;
    if (video.paused || video.ended) video.play().catch(() => {});
    else video.pause();
  });

  video.addEventListener('dblclick', event => {
    event.preventDefault();
    if (document.fullscreenElement) document.exitFullscreen?.();
    else ($('#playerShell') || stage).requestFullscreen?.().catch(() => {});
  });

  // Rotate only the presentation. Source selection, decoding and seeking remain
  // owned by smart_ui.js; rotating never reloads a file or changes currentTime.
  const controls = $('.player-controls');
  let rotation = 0;
  let rotationPath = pathNode.textContent.trim();
  let fitFrame = 0;
  let rotateBtn = null;
  let resetRotationBtn = null;
  let rotationLabel = null;

  if (controls) {
    rotateBtn = document.createElement('button');
    rotateBtn.id = 'rotateBtn';
    rotateBtn.type = 'button';
    rotateBtn.className = 'control-icon small lh-rotation-control';
    const icon = document.createElement('span');
    icon.textContent = '↻';
    icon.setAttribute('aria-hidden', 'true');
    rotationLabel = document.createElement('span');
    rotationLabel.className = 'lh-rotation-angle';
    rotationLabel.setAttribute('aria-hidden', 'true');
    rotateBtn.append(icon, rotationLabel);
    resetRotationBtn = document.createElement('button');
    resetRotationBtn.id = 'resetRotationBtn';
    resetRotationBtn.type = 'button';
    resetRotationBtn.className = 'control-icon small lh-rotation-reset';
    resetRotationBtn.textContent = '归位';
    resetRotationBtn.title = '恢复原始方向';
    resetRotationBtn.setAttribute('aria-label', '恢复原始方向');
    controls.insertBefore(rotateBtn, $('#fullscreenBtn'));
    controls.insertBefore(resetRotationBtn, $('#fullscreenBtn'));
    rotateBtn.addEventListener('click', () => setRotation(rotation + 90));
    resetRotationBtn.addEventListener('click', () => setRotation(0));
  }

  function updateRotationControls() {
    stage.dataset.rotation = String(rotation);
    stage.style.setProperty('--lh-video-rotation', rotation + 'deg');
    const ready = viewer.open && video.videoWidth > 0 && video.videoHeight > 0;
    if (rotateBtn) {
      rotateBtn.disabled = !ready;
      rotateBtn.title = `顺时针旋转 90°（R，Shift+R 反向）· 当前 ${rotation}°`;
      rotateBtn.setAttribute('aria-label', `顺时针旋转 90 度，当前 ${rotation} 度`);
    }
    if (rotationLabel && rotationLabel.textContent !== rotation + '°') rotationLabel.textContent = rotation + '°';
    if (resetRotationBtn) resetRotationBtn.disabled = !ready || rotation === 0;
  }

  function applyOrientation(width, height) {
    const swapped = rotation % 180 !== 0;
    const displayWidth = swapped ? height : width;
    const displayHeight = swapped ? width : height;
    const portrait = displayHeight > displayWidth * 1.08;
    viewer.classList.toggle('lh-player-portrait', portrait);
    viewer.classList.toggle('lh-player-landscape', !portrait);
    stage.classList.toggle('lh-stage-portrait', portrait);
    stage.style.setProperty('--lh-media-aspect', `${displayWidth}/${displayHeight}`);
  }

  function fitIntrinsic() {
    updateRotationControls();
    if (!viewer.open) return;
    const width = video.videoWidth, height = video.videoHeight;
    if (!width || !height) {
      stage.style.removeProperty('--lh-video-width');
      stage.style.removeProperty('--lh-video-height');
      return;
    }
    applyOrientation(width, height);
    const availableWidth = stage.clientWidth, availableHeight = stage.clientHeight;
    if (!availableWidth || !availableHeight) return;
    const swapped = rotation % 180 !== 0;
    const scale = Math.min(availableWidth / (swapped ? height : width), availableHeight / (swapped ? width : height));
    // The unrotated element can exceed one stage dimension at 90/270 degrees.
    // Its transformed bounds are fitted to the stage, without cropping/stretching.
    stage.style.setProperty('--lh-video-width', (width * scale).toFixed(2) + 'px');
    stage.style.setProperty('--lh-video-height', (height * scale).toFixed(2) + 'px');
  }

  function scheduleFit() {
    if (fitFrame) return;
    fitFrame = requestAnimationFrame(() => { fitFrame = 0; fitIntrinsic(); });
  }

  function setRotation(value) {
    if (!viewer.open || !video.videoWidth || !video.videoHeight) return;
    rotation = ((value % 360) + 360) % 360;
    fitIntrinsic();
    scheduleFit();
    stage.dispatchEvent(new CustomEvent('localhub:rotationchange', {detail: {rotation}}));
  }

  function resetRotation() {
    rotation = 0;
    updateRotationControls();
    stage.style.removeProperty('--lh-video-width');
    stage.style.removeProperty('--lh-video-height');
  }

  // A native -> compatibility source switch is the same media item and keeps
  // the user's orientation. Opening another item (or closing) resets it.
  new MutationObserver(() => {
    const nextPath = pathNode.textContent.trim();
    if (nextPath !== rotationPath) {
      rotationPath = nextPath;
      resetRotation();
      scheduleFit();
    }
  }).observe(pathNode, {childList: true, subtree: true, characterData: true});
  new MutationObserver(scheduleFit).observe(viewer, {attributes: true, attributeFilter: ['open']});
  if (typeof ResizeObserver !== 'undefined') new ResizeObserver(scheduleFit).observe(stage);
  window.addEventListener('resize', scheduleFit);
  document.addEventListener('fullscreenchange', scheduleFit);
  document.addEventListener('keydown', event => {
    if (!viewer.open || event.repeat || event.ctrlKey || event.altKey || event.metaKey) return;
    if (event.target.closest?.('input,textarea,select,[contenteditable="true"]')) return;
    if (event.key.toLowerCase() !== 'r') return;
    event.preventDefault();
    setRotation(rotation + (event.shiftKey ? -90 : 90));
  });

  video.addEventListener('loadedmetadata', () => {
    fitIntrinsic();
    scheduleFit();
    resetWatchdog();
  });
  video.addEventListener('loadeddata', scheduleFit);
  video.addEventListener('resize', scheduleFit);
  video.addEventListener('seeking', () => { lastSeekAt = performance.now(); });
  video.addEventListener('seeked', resetWatchdog);
  video.addEventListener('emptied', () => { resetWatchdog(); scheduleFit(); });
  updateRotationControls();

  // Runtime guard only OBSERVES playback. It never changes src and never starts
  // FFmpeg. Two clear timestamp jumps in a short window pause playback and offer
  // the existing compatibility path instead of letting a broken file loop frames.
  video.addEventListener('timeupdate', () => {
    if (!viewer.open || video.paused || video.seeking) {
      lastMediaTime = Number(video.currentTime) || 0;
      lastWallTime = performance.now();
      return;
    }
    const now = performance.now();
    const mediaNow = Number(video.currentTime) || 0;
    if (lastWallTime > 0 && now - lastSeekAt > 1200) {
      const wallDelta = Math.max(0.001, (now - lastWallTime) / 1000);
      const mediaDelta = mediaNow - lastMediaTime;
      const expected = wallDelta * Math.max(0.25, Number(video.playbackRate) || 1);
      if (mediaDelta < -1.25 || mediaDelta > Math.max(7, expected * 6 + 2)) {
        anomalies.push(now);
        anomalies = anomalies.filter(t => now - t < 6500);
        if (anomalies.length >= 2) {
          anomalies = [];
          markUnstable(mediaDelta < 0 ? '检测到播放时间反复倒退' : '检测到播放时间异常跳跃');
        }
      }
    }
    lastMediaTime = mediaNow;
    lastWallTime = now;
  });

  function noteStall() {
    if (!viewer.open || video.paused || video.seeking) return;
    const now = performance.now();
    stalls.push(now);
    stalls = stalls.filter(t => now - t < 9000);
    // A single buffering event is normal. Repeated events are only surfaced as
    // a recommendation; they do not trigger compatibility work automatically.
    if (stalls.length >= 5) {
      stalls = [];
      markUnstable('浏览器连续多次等待视频数据');
    }
  }
  video.addEventListener('waiting', noteStall);
  video.addEventListener('stalled', noteStall);

  viewer.addEventListener('close', () => {
    resetWatchdog();
    resetRotation();
    viewer.classList.remove('lh-player-portrait','lh-player-landscape');
    stage.classList.remove('lh-stage-portrait');
    clearRecommendationHover();
  });

  // Recommendation hover: explicit user interaction only, maximum 3 frames,
  // sequential requests. The backend itself yields during seeking.
  let rec = null;
  let recToken = 0;
  const recUrls = new Set();

  function clearRecommendationHover(card = null) {
    recToken++;
    const state = rec;
    if (state?.controller) state.controller.abort();
    if (state?.timer) clearTimeout(state.timer);
    const target = card || state?.card;
    if (target) {
      const img = target.querySelector('img[data-rec-thumb]');
      if (img?.dataset.baseRecSrc) img.src = img.dataset.baseRecSrc;
      target.classList.remove('hover-previewing');
    }
    for (const url of recUrls) URL.revokeObjectURL(url);
    recUrls.clear();
    rec = null;
  }

  async function fetchRecFrame(path, slot, state, token) {
    if (!state || token !== recToken || rec !== state || !state.card.matches(':hover')) return null;
    const controller = new AbortController();
    state.controller = controller;
    try {
      const response = await fetch(`/api/smart/hover-interactive?path=${encodeURIComponent(path)}&slot=${slot}`, {
        cache:'no-store', signal:controller.signal,
      });
      if (response.status === 204 || !response.ok) return null;
      const blob = await response.blob();
      if (token !== recToken || rec !== state || !state.card.matches(':hover')) return null;
      const url = URL.createObjectURL(blob);
      recUrls.add(url);
      return url;
    } catch { return null; }
    finally { if (state.controller === controller) state.controller = null; }
  }

  function startRecommendationHover(card) {
    const path = card?.dataset.recId || '';
    const img = card?.querySelector('img[data-rec-thumb]');
    if (!path || !img) return;
    clearRecommendationHover();
    if (!img.dataset.baseRecSrc) img.dataset.baseRecSrc = img.currentSrc || img.src || '';
    const state = {card, controller:null, timer:null};
    rec = state;
    const token = ++recToken;
    state.timer = setTimeout(async () => {
      const frames = [];
      for (const slot of [0, 2, 4]) {
        if (token !== recToken || rec !== state || !card.matches(':hover')) return;
        const url = await fetchRecFrame(path, slot, state, token);
        if (url) {
          frames.push(url);
          img.src = url;
          card.classList.add('hover-previewing');
        }
      }
      if (frames.length < 2) return;
      let index = 0;
      while (token === recToken && rec === state && card.matches(':hover')) {
        img.src = frames[index++ % frames.length];
        await new Promise(resolve => state.timer = setTimeout(resolve, 680));
      }
    }, 520);
  }

  document.addEventListener('mouseover', event => {
    const card = event.target.closest?.('.v23-rec-card');
    if (!card || card.contains(event.relatedTarget)) return;
    startRecommendationHover(card);
  });
  document.addEventListener('mouseout', event => {
    const card = event.target.closest?.('.v23-rec-card');
    if (!card || card.contains(event.relatedTarget)) return;
    if (rec?.card === card) clearRecommendationHover(card);
  });
})();
