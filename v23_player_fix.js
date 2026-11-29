(() => {
  'use strict';

  const $ = s => document.querySelector(s);
  const $$ = s => [...document.querySelectorAll(s)];
  const video = $('#videoPlayer');
  const viewer = $('#viewer');
  const compatBtn = $('#compatBtn');
  const notice = $('#playerNotice');
  const noticeTitle = $('#playerNoticeTitle');
  const noticeText = $('#playerNoticeText');
  const diagnostics = $('#mediaDiagnostics');
  const pathNode = $('#viewerPath');
  const toastNode = $('#toast');

  document.documentElement.dataset.interactionFix = '2.4.2-unified-timeline';

  // Media diagnostics are useful, but they are never allowed to hold the player
  // hostage. smart_ui calls the global fetch binding at request time, so this
  // small guard gives only /api/media/probe a strict browser-side deadline.
  const nativeFetch = window.fetch.bind(window);
  window.fetch = function localHubFetch(input, init = {}) {
    const url = typeof input === 'string' ? input : String(input?.url || '');
    if (!url.includes('/api/media/probe')) return nativeFetch(input, init);

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 6500);
    const upstream = init?.signal;
    if (upstream) {
      if (upstream.aborted) controller.abort();
      else upstream.addEventListener('abort', () => controller.abort(), {once:true});
    }
    return nativeFetch(input, {...init, signal:controller.signal}).finally(() => clearTimeout(timer));
  };

  let diagnosticsTimer = null;
  function armDiagnosticsDeadline() {
    clearTimeout(diagnosticsTimer);
    diagnosticsTimer = setTimeout(() => {
      if (!viewer?.open) return;
      const text = (diagnostics?.textContent || '').trim();
      if (/正在读取媒体信息|正在获取媒体信息|诊断失败.*abort/i.test(text)) {
        diagnostics.textContent = '媒体诊断暂未返回 · 不影响直接播放';
      }
      const title = (noticeTitle?.textContent || '').trim();
      if ((video?.currentSrc || video?.src) && /正在分析媒体|正在分析/.test(title)) {
        notice?.classList.add('hidden');
      }
    }, 6800);
  }
  if (pathNode) {
    new MutationObserver(armDiagnosticsDeadline).observe(pathNode, {subtree:true,childList:true,characterData:true});
  }
  video?.addEventListener('loadedmetadata', () => {
    const title = (noticeTitle?.textContent || '').trim();
    if (/正在分析媒体|正在分析/.test(title)) notice?.classList.add('hidden');
  });
  viewer?.addEventListener('close', () => clearTimeout(diagnosticsTimer));

  function toast(message) {
    if (!toastNode || !message) return;
    toastNode.textContent = message;
    toastNode.classList.add('show');
    clearTimeout(toast.t);
    toast.t = setTimeout(() => toastNode.classList.remove('show'), 1800);
  }

  async function api(url, opt = {}) {
    const response = await fetch(url, {cache:'no-store', ...opt});
    let data = {};
    try { data = await response.json(); } catch {}
    if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
    return data;
  }

  // -----------------------------------------------------------------------
  // One drag implementation only.
  // v23_features has an older document-level drag handler. These window-capture
  // handlers intercept video-card pointer events before that legacy handler so
  // only this cleaned-up state machine runs.
  // -----------------------------------------------------------------------
  let armedDrag = null;
  let suppressClickUntil = 0;

  function sourceFolder(path) {
    const parts = String(path || '').replace(/\\/g, '/').split('/');
    parts.pop();
    return parts.join('/');
  }

  function markCardMediaNonDraggable(root = document) {
    root.querySelectorAll?.('.card[data-id] img').forEach(img => {
      img.draggable = false;
      img.setAttribute('draggable', 'false');
    });
  }

  const grid = $('#grid');
  if (grid) {
    new MutationObserver(records => {
      for (const record of records) {
        for (const node of record.addedNodes) {
          if (node.nodeType === 1) markCardMediaNonDraggable(node);
        }
      }
    }).observe(grid, {childList:true});
  }
  markCardMediaNonDraggable();

  window.addEventListener('dragstart', event => {
    if (event.target?.closest?.('.card[data-id]')) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }, true);

  function draggableCardFrom(target) {
    const card = target?.closest?.('.card[data-id]');
    if (!card?.querySelector('.video-thumb')) return null;
    if (target.closest?.('button,input,select,a,[contenteditable="true"]')) return null;
    return card;
  }

  function clearDropTargets() {
    $$('.v23-drop-hover').forEach(node => node.classList.remove('v23-drop-hover'));
  }

  function dropTargetAt(x, y, path) {
    const node = document.elementFromPoint(x, y)?.closest?.('.folder-nav button,.main-nav button[data-route="root"]');
    if (!node) return null;
    const folder = node.matches('.main-nav button[data-route="root"]') ? '' : (node.dataset.folder ?? null);
    if (folder == null || folder === sourceFolder(path)) return null;
    return {node, folder};
  }

  function cleanDrag(state = armedDrag, suppressClick = false) {
    if (!state) return;
    clearTimeout(state.timer);
    state.card?.classList.remove('v23-dragging');
    state.ghost?.remove();
    clearDropTargets();
    document.body.classList.remove('v23-is-dragging');
    if (armedDrag === state) armedDrag = null;
    if (suppressClick) suppressClickUntil = Date.now() + 650;
  }

  function positionDrag(state, x, y) {
    if (state.ghost) state.ghost.style.transform = `translate3d(${x + 14}px,${y + 14}px,0)`;
    clearDropTargets();
    state.target = dropTargetAt(x, y, state.path);
    state.target?.node?.classList.add('v23-drop-hover');
  }

  function activateDrag(state, x, y) {
    if (!state || armedDrag !== state || state.active) return;
    state.active = true;
    clearTimeout(state.timer);
    document.body.classList.add('v23-is-dragging');
    state.card.classList.add('v23-dragging');
    state.card.dispatchEvent(new Event('mouseleave'));
    const ghost = document.createElement('div');
    ghost.className = 'v23-drag-ghost';
    ghost.textContent = state.card.querySelector('.card-title')?.textContent || '视频';
    document.body.appendChild(ghost);
    state.ghost = ghost;
    positionDrag(state, x, y);
  }

  function migrateLocalState(oldId, newId) {
    if (!oldId || !newId || oldId === newId) return;
    try {
      const exposure=JSON.parse(localStorage.getItem('localhub:recommend-exposure')||'{}');
      if(exposure[oldId]){exposure[newId]=exposure[oldId];delete exposure[oldId];localStorage.setItem('localhub:recommend-exposure',JSON.stringify(exposure));}
    } catch {}
    window.localHubUserState?.refresh();
  }

  async function finishMove(path, folder, card) {
    try {
      await window.localHubUserState?.flush();
      const data = await api('/api/manage', {
        method:'POST', headers:{'Content-Type':'application/json'},
        body:JSON.stringify({action:'move', paths:[path], folder, create:false})
      });
      const moved = data.moved?.[0];
      if (!moved) throw new Error('移动失败');
      migrateLocalState(path, moved.new);
      card?.remove();
      toast(`已移动到 ${folder || '根目录'}`);
      api('/api/smart/rescan').then(() => {
        const activeFolder = $('.folder-nav button.active');
        const activeRoute = $('.main-nav button.active');
        if (activeFolder) activeFolder.click();
        else if (activeRoute) activeRoute.click();
      }).catch(() => {});
    } catch (error) {
      toast(error.message || '移动失败');
    }
  }

  window.addEventListener('pointerdown', event => {
    const card = draggableCardFrom(event.target);
    if (!card) return;
    event.stopPropagation();
    const state = {
      card,
      path: card.dataset.id,
      pointerId: event.pointerId,
      pointerType: event.pointerType || 'mouse',
      startX: event.clientX,
      startY: event.clientY,
      active: false,
      target: null,
      ghost: null,
      timer: null,
    };
    armedDrag = state;
    const delay = state.pointerType === 'touch' ? 360 : 180;
    state.timer = setTimeout(() => activateDrag(state, state.startX, state.startY), delay);
  }, true);

  window.addEventListener('pointermove', event => {
    const state = armedDrag;
    if (!state || state.pointerId !== event.pointerId) return;
    event.stopPropagation();
    const distance = Math.hypot(event.clientX - state.startX, event.clientY - state.startY);
    if (!state.active) {
      if (state.pointerType === 'touch') {
        if (distance > 12) cleanDrag(state, false);
        return;
      }
      if (distance > 6) activateDrag(state, event.clientX, event.clientY);
      else return;
    }
    event.preventDefault();
    positionDrag(state, event.clientX, event.clientY);
  }, true);

  window.addEventListener('pointerup', event => {
    const state = armedDrag;
    if (!state || state.pointerId !== event.pointerId) return;
    event.stopPropagation();
    const target = state.active ? (dropTargetAt(event.clientX, event.clientY, state.path) || state.target) : null;
    const wasActive = state.active;
    if (wasActive) event.preventDefault();
    cleanDrag(state, wasActive);
    if (wasActive && target?.folder != null) finishMove(state.path, target.folder, state.card);
  }, true);

  const cancelActiveDrag = () => {
    const state = armedDrag;
    if (state) cleanDrag(state, !!state.active);
  };
  window.addEventListener('pointercancel', cancelActiveDrag, true);
  window.addEventListener('blur', cancelActiveDrag);
  document.addEventListener('visibilitychange', () => { if (document.hidden) cancelActiveDrag(); });
  window.addEventListener('keydown', event => { if (event.key === 'Escape') cancelActiveDrag(); }, true);
  window.addEventListener('click', event => {
    if (Date.now() < suppressClickUntil) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }, true);

  // smart_ui.js is the sole owner of the timeline, including drag previews,
  // pointer capture, keyboard input and seek completion.
  viewer?.addEventListener('close', cancelActiveDrag);
})();
