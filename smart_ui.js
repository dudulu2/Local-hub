(() => {
  'use strict';

  const $ = s => document.querySelector(s);
  const $$ = s => [...document.querySelectorAll(s)];
  const readJSON = (k, fallback) => {
    try { return JSON.parse(localStorage.getItem(k) || JSON.stringify(fallback)); }
    catch { return fallback; }
  };

  const PAGE_SIZE = 30;
  const HOVER_SLOTS = 6;
  const UNSAFE_NATIVE_EXTS = new Set(['avi', 'mpg', 'mpeg', 'ts', 'mkv']);

  const state = {
    route: 'home', folder: '', query: '', offset: 0, total: 0, hasMore: false,
    items: [], folders: [], stats: {}, current: null, currentProbe: null,
    pack: null, packIndex: 0, tagTarget: null, requestToken: 0, clientIds: [], clientKind: '',
    playbackMode: 'native', compatJob: null, compatPoll: null, restoreTime: 0,
    favorites: new Set(),
    progress: Object.create(null)
  };

  const el = {
    grid: $('#grid'), title: $('#pageTitle'), meta: $('#pageMeta'), hint: $('#viewHint'), empty: $('#empty'),
    pager: $('#pager'), prevPage: $('#prevPage'), nextPage: $('#nextPage'), pageInfo: $('#pageInfo'),
    folderNav: $('#folderNav'), search: $('#searchInput'), clearSearch: $('#clearSearch'), rescan: $('#rescanBtn'), brand: $('#brandBtn'),
    viewer: $('#viewer'), closeViewer: $('#closeViewer'), stage: $('#viewerStage'), shell: $('#playerShell'), video: $('#videoPlayer'),
    playerNotice: $('#playerNotice'), playerNoticeTitle: $('#playerNoticeTitle'), playerNoticeText: $('#playerNoticeText'), compatProgress: $('#compatProgress'),
    playBtn: $('#playBtn'), currentTime: $('#currentTime'), seekBar: $('#seekBar'), durationTime: $('#durationTime'), muteBtn: $('#muteBtn'), volumeBar: $('#volumeBar'), speedSelect: $('#speedSelect'), compatBtn: $('#compatBtn'), systemPlayerBtn: $('#systemPlayerBtn'), fullscreenBtn: $('#fullscreenBtn'),
    viewerTitle: $('#viewerTitle'), viewerPath: $('#viewerPath'), viewerTagStrip: $('#viewerTagStrip'), diagnostics: $('#mediaDiagnostics'), playMode: $('#playMode'),
    favorite: $('#favoriteBtn'), manage: $('#manageBtn'), managePanel: $('#managePanel'), manageTags: $('#manageTags'), saveTags: $('#saveTags'), renameInput: $('#renameInput'), renameBtn: $('#renameBtn'), moveInput: $('#moveInput'), moveBtn: $('#moveBtn'),
    reader: $('#reader'), closeReader: $('#closeReader'), readerImage: $('#readerImage'), readerTitle: $('#readerTitle'), readerCounter: $('#readerCounter'), readerPrev: $('#readerPrev'), readerNext: $('#readerNext'),
    tagDialog: $('#tagDialog'), closeTagDialog: $('#closeTagDialog'), cancelTagDialog: $('#cancelTagDialog'), tagDialogName: $('#tagDialogName'), tagDialogInput: $('#tagDialogInput'), saveTagDialog: $('#saveTagDialog'),
    toast: $('#toast')
  };

  let playbackSession=0, sourceGeneration=0, compatGeneration=0, compatPending=false, sourceMetaListener=null, probePromise=null, nativeFallback=false;
  const timeline = {dragging:false, pointerId:null, preview:0, pending:null, timer:null, failedTarget:null};
  let thumbObserver = null, thumbQueue = [], thumbActive = 0, thumbGen = 0, searchTimer = null, lastProgressWrite = 0;
  let hoverTimer = null, hoverToken = 0, hoverCard = null, hoverController = null, hoverUrls = [];
  const controllers = new Set(), objectUrls = new Set(), probeCache = new Map();

  const esc = (s = '') => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const bytes = (n = 0) => { const u=['B','KB','MB','GB','TB']; let x=Number(n)||0,i=0; while(x>=1024&&i<u.length-1){x/=1024;i++;} return `${x>=10||i===0?x.toFixed(0):x.toFixed(1)} ${u[i]}`; };
  const formatTime = sec => {
    sec = Number(sec);
    if (!Number.isFinite(sec) || sec < 0) sec = 0;
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = Math.floor(sec % 60);
    return h ? `${h}:${String(m).padStart(2,'0')}:${String(s).padStart(2,'0')}` : `${m}:${String(s).padStart(2,'0')}`;
  };
  const toast = msg => { el.toast.textContent = msg; el.toast.classList.add('show'); clearTimeout(toast.t); toast.t = setTimeout(() => el.toast.classList.remove('show'), 2100); };
  // The backend owns user records; localStorage is read only for migration.
  // Serialize this tab's operations, while the server merges individual items
  // under its lock, so independent tabs never overwrite an entire collection.
  let userStateReady = false, userStateQueue = Promise.resolve(), migrationDone = false;
  const pendingFavorites = new Set();
  const postUserState = payload => api('/api/user-state', {method:'POST',
    headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload), keepalive:payload.action==='progress'});
  function queueUserState(work) {
    const task = userStateQueue.then(work);
    userStateQueue = task.catch(()=>{});
    return task;
  }
  function applyUserState(data) {
    state.favorites = new Set(data.favorites || []);
    state.progress = Object.assign(Object.create(null), data.progress || {});
    state.clientIds = [];
    userStateReady = true;
    updateViewerFav();
    el.grid.querySelectorAll('[data-fav]').forEach(b=>b.classList.toggle('on', state.favorites.has(b.dataset.fav)));
  }
  async function refreshUserState() {
    return queueUserState(async()=>{
      let data = await api('/api/user-state');
      if(!migrationDone) {
        const marker='localhub:state-v2:'+data.library;
        let done=false;
        try { done=localStorage.getItem(marker)==='1'; } catch {}
        if(!done) {
          const fav=readJSON('localhub:favorites',[]);
          const old=readJSON('localhub:progress',{});
          const ids=[...new Set([...(Array.isArray(fav)?fav:[]),...Object.keys(old&&typeof old==='object'?old:{})])];
          const favoriteSet=new Set(Array.isArray(fav)?fav:[]);
          let unmatched=0;
          // Chunk by serialized size rather than relying on a single large POST.
          for(let offset=0;offset<ids.length;) {
            const batch={action:'import',favorites:[],progress:Object.create(null)};
            let count=0;
            while(offset<ids.length&&count<100) {
              const id=ids[offset];
              if(typeof id!=='string'){offset++;continue;}
              if(favoriteSet.has(id))batch.favorites.push(id);
              if(old&&Object.hasOwn(old,id))batch.progress[id]=old[id];
              if(JSON.stringify(batch).length>60000&&count>0) {
                if(favoriteSet.has(id))batch.favorites.pop();
                delete batch.progress[id];
                break;
              }
              offset++;count++;
            }
            if(count){data=await postUserState(batch);unmatched+=(data.unmatched||[]).length;}
          }
          // Keep the legacy keys intact as a recovery source.
          if(unmatched)toast('部分旧收藏或进度未匹配到当前媒体库，原记录已保留');
          // Retry unmatched entries on a subsequent session; server tombstones
          // ensure a removed favorite cannot be resurrected by an old browser.
          if(!unmatched)try{localStorage.setItem(marker,'1');}catch{}
        }
        migrationDone=true;
      }
      applyUserState(data);
      return data;
    });
  }
  function refreshUserStateUI() {
    return refreshUserState().then(()=>{
      if(state.route==='favorite'||state.route==='continue')return loadClientSubset(state.route,{offset:state.offset,refresh:false});
      // applyUserState already refreshes visible stars without disturbing playback.
    }).catch(e=>toast('用户记录读取失败：'+e.message));
  }
  window.localHubUserState = {
    refresh: refreshUserStateUI,
    progress: () => ({...state.progress}),
    flush: () => {persistProgress(true);return userStateQueue;}
  };
  window.addEventListener('focus',()=>refreshUserStateUI());
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)refreshUserStateUI();});

  async function api(url, opt = {}) {
    const r = await fetch(url, {cache:'no-store', ...opt});
    let data = {};
    try { data = await r.json(); } catch {}
    if (!r.ok) throw new Error(data.error || `HTTP ${r.status}`);
    return data;
  }
  const manage = payload => api('/api/manage', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});

  function showNotice(title, text = '', progress = null) {
    delete el.playerNotice.dataset.kind;
    el.playerNoticeTitle.textContent = title;
    el.playerNoticeText.textContent = text;
    el.playerNotice.classList.remove('hidden');
    if (progress == null) {
      el.compatProgress.classList.add('hidden');
    } else {
      el.compatProgress.classList.remove('hidden');
      el.compatProgress.querySelector('i').style.width = `${Math.max(0, Math.min(100, progress))}%`;
    }
  }
  function hideNotice() { el.playerNotice.classList.add('hidden'); }

  function clearHoverPreview(restore = true) {
    hoverToken++;
    clearTimeout(hoverTimer); hoverTimer = null;
    if (hoverController) { hoverController.abort(); controllers.delete(hoverController); hoverController = null; }
    if (hoverCard) {
      const img = hoverCard.querySelector('img[data-thumb]');
      if (restore && img?.dataset.baseSrc) img.src = img.dataset.baseSrc;
      hoverCard.classList.remove('hover-previewing');
    }
    hoverCard = null;
    for (const u of hoverUrls) { URL.revokeObjectURL(u); objectUrls.delete(u); }
    hoverUrls = [];
  }

  function clearThumbWork() {
    clearHoverPreview(false); thumbGen++; thumbQueue = [];
    for (const c of controllers) c.abort(); controllers.clear(); thumbActive = 0;
    if (thumbObserver) { thumbObserver.disconnect(); thumbObserver = null; }
    for (const u of objectUrls) URL.revokeObjectURL(u); objectUrls.clear();
  }

  function ensureObserver() {
    if (thumbObserver) return;
    thumbObserver = new IntersectionObserver(entries => {
      const gen = thumbGen;
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        thumbObserver.unobserve(entry.target);
        thumbQueue.push({img:entry.target, gen});
      }
      pumpThumbs();
    }, {rootMargin:'320px 0px', threshold:.01});
  }

  async function pumpThumbs() {
    while (thumbActive < 2 && thumbQueue.length) {
      const job = thumbQueue.shift();
      if (!job || job.gen !== thumbGen || !job.img.isConnected) continue;
      thumbActive++;
      const c = new AbortController(); controllers.add(c);
      const thumb = job.img.closest('.thumb'); thumb?.classList.add('thumb-loading');
      try {
        const r = await fetch(job.img.dataset.thumb, {cache:'no-store', signal:c.signal});
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        const blob = await r.blob();
        if (job.gen !== thumbGen || !job.img.isConnected) continue;
        const url = URL.createObjectURL(blob); objectUrls.add(url); job.img.src = url;
        try { await job.img.decode(); } catch { throw new Error('decode failed'); }
        if (job.gen !== thumbGen || !job.img.isConnected) continue;
        job.img.dataset.baseSrc = url; job.img.classList.add('loaded');
        thumb?.classList.remove('thumb-loading','thumb-failed'); thumb?.classList.add('thumb-ready');
      } catch (e) {
        if (e.name !== 'AbortError') {
          thumb?.classList.remove('thumb-loading'); thumb?.classList.add('thumb-failed');
          const p = thumb?.querySelector('.thumb-placeholder'); if (p) p.textContent = '预览不可用';
        }
      } finally {
        controllers.delete(c); thumbActive = Math.max(0, thumbActive - 1); pumpThumbs();
      }
    }
  }

  function observeThumbs() {
    ensureObserver();
    el.grid.querySelectorAll('img[data-thumb]').forEach(img => thumbObserver.observe(img));
  }

  async function requestHoverFrame(card, item, slot, token) {
    if (token !== hoverToken || hoverCard !== card || !card.matches(':hover')) return null;
    const img = card.querySelector('img[data-thumb]'); if (!img?.dataset.baseSrc) return null;
    const c = new AbortController(); hoverController = c; controllers.add(c);
    try {
      const r = await fetch(`/api/smart/hover?path=${encodeURIComponent(item.id)}&slot=${slot}`, {cache:'no-store', signal:c.signal});
      if (r.status === 204 || !r.ok) return null;
      const blob = await r.blob();
      if (token !== hoverToken || hoverCard !== card || !card.matches(':hover')) return null;
      const url = URL.createObjectURL(blob); objectUrls.add(url); hoverUrls.push(url);
      return url;
    } catch { return null; }
    finally { controllers.delete(c); if (hoverController === c) hoverController = null; }
  }

  function scheduleHover(card, item) {
    clearHoverPreview(true); hoverCard = card; const token = ++hoverToken;
    hoverTimer = setTimeout(async () => {
      if (token !== hoverToken || hoverCard !== card || !card.matches(':hover')) return;
      const img = card.querySelector('img[data-thumb]'); if (!img?.dataset.baseSrc) return;
      const frames = [];
      for (let slot = 0; slot < HOVER_SLOTS; slot++) {
        if (token !== hoverToken || hoverCard !== card || !card.matches(':hover')) return;
        const url = await requestHoverFrame(card, item, slot, token);
        if (url) {
          frames.push(url); img.src = url; card.classList.add('hover-previewing');
          try { await img.decode(); } catch {}
        }
        await new Promise(resolve => hoverTimer = setTimeout(resolve, slot < 1 ? 520 : 430));
      }
      if (frames.length < 2) return;
      let i = 0;
      while (token === hoverToken && hoverCard === card && card.matches(':hover')) {
        img.src = frames[i % frames.length]; i++;
        await new Promise(resolve => hoverTimer = setTimeout(resolve, 620));
      }
    }, 650);
  }

  function pct(item) {
    const p = state.progress[item.id];
    return p?.duration ? Math.max(0, Math.min(100, p.time / p.duration * 100)) : 0;
  }
  function tagHtml(item) {
    if (!['video','image'].includes(item.kind)) return '';
    const chips = (item.tags || []).slice(0, 3).map(t => `<button class="tag-chip" data-tag="${esc(t)}">#${esc(t)}</button>`).join('');
    return `<div class="tag-strip" data-tag-strip="${esc(item.id)}">${chips || '<span class="no-tags">暂无标签</span>'}<button class="tag-edit" data-edit-tags="${esc(item.id)}">＋</button></div>`;
  }
  function mediaCard(item) {
    const p = pct(item), fav = state.favorites.has(item.id);
    return `<article class="card clickable" data-id="${esc(item.id)}"><div class="thumb ${item.kind==='video'?'video-thumb':''}"><div class="thumb-placeholder">准备预览</div><img data-thumb="${esc(item.thumb)}" alt="" decoding="async"><span class="badge">${item.kind==='video'?'视频':'图片'}</span><span class="badge ext">${esc((item.ext||'').toUpperCase())}</span><button class="favorite-star ${fav?'on':''}" data-fav="${esc(item.id)}">★</button>${p?`<div class="progress"><i style="width:${p}%"></i></div>`:''}</div><div class="card-title" title="${esc(item.name)}">${esc(item.name)}</div>${tagHtml(item)}<div class="card-meta"><span>${bytes(item.size)}</span><span>${esc(item.folder||'根目录')}</span></div></article>`;
  }
  const folderCard = i => `<article class="card folder-card clickable" data-folder="${esc(i.path)}"><div class="thumb"><div class="folder-glyph">▰</div><span class="badge">文件夹</span></div><div class="card-title">${esc(i.name)}</div><div class="card-meta"><span>${i.videos} 视频</span><span>${i.images} 图片</span></div></article>`;
  const packCard = i => `<article class="card pack-card clickable" data-pack="${esc(i.folder)}"><div class="thumb"><div class="thumb-placeholder">图册封面</div><img data-thumb="${esc(i.coverThumb||i.cover)}" alt="" decoding="async"><span class="pack-count">${i.count} 张</span></div><div class="card-title">${esc(i.name)}</div><div class="card-meta"><span>图包 / 图册</span><span>${esc(i.folder||'根目录')}</span></div></article>`;
  const cardHtml = i => i.kind === 'folder' ? folderCard(i) : i.kind === 'pack' ? packCard(i) : mediaCard(i);

  function updatePager() {
    const paged = state.route !== 'home' && state.total > PAGE_SIZE;
    el.pager.classList.toggle('hidden', !paged); if (!paged) return;
    const page = Math.floor(state.offset / PAGE_SIZE) + 1, pages = Math.max(1, Math.ceil(state.total / PAGE_SIZE));
    el.pageInfo.textContent = `第 ${page} / ${pages} 页`; el.prevPage.disabled = state.offset <= 0; el.nextPage.disabled = !state.hasMore;
  }

  function renderFull() {
    clearThumbWork(); el.grid.innerHTML = state.items.map(cardHtml).join('');
    el.empty.classList.toggle('hidden', state.items.length > 0); bindCards(); observeThumbs(); updatePager();
  }

  function bindCards() {
    el.grid.querySelectorAll('.card:not([data-bound])').forEach(card => {
      card.dataset.bound = '1'; const item = state.items.find(x => x.id === card.dataset.id);
      card.onclick = e => {
        if (e.target.closest('[data-fav],[data-edit-tags],[data-tag]')) return;
        if (card.dataset.folder !== undefined) return openFolder(card.dataset.folder);
        if (card.dataset.pack !== undefined) return openPack(card.dataset.pack);
        if (item) item.kind === 'video' ? openViewer(item) : openSingleImage(item);
      };
      if (item?.kind === 'video') {
        card.addEventListener('mouseenter', () => scheduleHover(card, item));
        card.addEventListener('mouseleave', () => { if (hoverCard === card) clearHoverPreview(true); });
      }
    });
    el.grid.querySelectorAll('[data-fav]:not([data-bound])').forEach(b => {
      b.dataset.bound = '1'; b.onclick = e => { e.stopPropagation(); toggleFavorite(b.dataset.fav); };
    });
    el.grid.querySelectorAll('[data-edit-tags]:not([data-bound])').forEach(b => {
      b.dataset.bound = '1'; b.onclick = e => { e.stopPropagation(); const item = state.items.find(x => x.id === b.dataset.editTags); if (item) openTagDialog(item); };
    });
    el.grid.querySelectorAll('[data-tag]:not([data-bound])').forEach(b => {
      b.dataset.bound = '1'; b.onclick = e => { e.stopPropagation(); el.search.value = b.dataset.tag; searchNow(b.dataset.tag); };
    });
  }

  function updateTagStrip(item) {
    const old = [...el.grid.querySelectorAll('[data-tag-strip]')].find(n => n.dataset.tagStrip === item.id);
    if (!old) return; const box = document.createElement('div'); box.innerHTML = tagHtml(item); old.replaceWith(box.firstElementChild); bindCards();
  }

  function navActive(route) {
    $$('.main-nav button').forEach(b => b.classList.toggle('active', b.dataset.route === route));
    $$('.folder-nav button').forEach(b => b.classList.toggle('active', route === 'folder' && b.dataset.folder === state.folder));
  }
  function renderFolders() {
    el.folderNav.innerHTML = state.folders.map(f => {
      const depth = Math.min(2, (f.path.match(/\//g) || []).length);
      return `<button class="depth-${depth}" data-folder="${esc(f.path)}"><span>▸ ${esc(f.name)}</span><small>${f.videos||f.images}</small></button>`;
    }).join('') || '<div class="side-loading">没有文件夹</div>';
    el.folderNav.querySelectorAll('button').forEach(b => b.onclick = () => openFolder(b.dataset.folder));
  }
  const scrollTopFast = () => window.scrollTo({top:0,left:0,behavior:'instant'});

  async function loadHome() {
    const token = ++state.requestToken; state.route='home'; state.folder=''; state.query=''; state.offset=0; state.total=0; state.hasMore=false; state.clientIds=[];
    navActive('home'); el.title.textContent='首页'; el.meta.textContent='正在读取轻量索引…'; el.hint.textContent='最多 15 个视频';
    const d = await api('/api/smart/home'); if (token !== state.requestToken) return;
    state.items=d.items||[]; state.folders=d.folders||[]; state.stats=d.stats||{}; state.total=state.items.length;
    renderFolders(); renderFull(); el.meta.textContent=`${state.stats.videos||0} 个视频 · ${state.stats.images||0} 张图片 · 首页只展示 ${state.items.length} 个视频`;
  }

  async function loadList(view, {offset=0}={}) {
    const token=++state.requestToken; state.route=view; state.offset=Math.max(0,offset);
    let url=`/api/smart/list?view=${encodeURIComponent(view)}&offset=${state.offset}&limit=${PAGE_SIZE}`;
    if (view==='folder') url+=`&folder=${encodeURIComponent(state.folder)}`;
    if (view==='search') url+=`&q=${encodeURIComponent(state.query)}`;
    const d=await api(url); if(token!==state.requestToken)return;
    state.items=d.items||[]; state.total=d.total||0; state.hasMore=!!d.hasMore; el.title.textContent=d.title||'媒体';
    el.meta.textContent=`${state.total} 项 · 当前页只加载 ${state.items.length} 项`; el.hint.textContent=`每页最多 ${PAGE_SIZE} 项`;
    navActive(view); renderFull(); scrollTopFast();
  }
  function openFolder(folder){state.folder=folder;state.query='';el.search.value='';loadList('folder',{offset:0}).catch(e=>toast(e.message));}
  function searchNow(q){const t=String(q||'').trim();if(!t)return loadHome().catch(e=>toast(e.message));state.query=t;state.folder='';loadList('search',{offset:0}).catch(e=>toast(e.message));}

  async function loadClientSubset(kind,{offset=0,refresh=true}={}){
    const token=++state.requestToken;
    state.route=kind;state.folder='';state.query='';navActive(kind);
    if(refresh)try{await refreshUserState();}catch(e){if(token===state.requestToken)toast('用户记录读取失败：'+e.message);}
    if(token!==state.requestToken)return;
    state.clientKind=kind;
    state.clientIds=kind==='favorite'?[...state.favorites]:Object.entries(state.progress).filter(([,p])=>p?.time>5).sort((a,b)=>(b[1]?.at||0)-(a[1]?.at||0)).map(([id])=>id);
    state.total=state.clientIds.length;
    state.offset=Math.min(Math.max(0,offset),Math.max(0,Math.floor((state.total-1)/PAGE_SIZE)*PAGE_SIZE));
    state.hasMore=state.offset+PAGE_SIZE<state.total;
    el.title.textContent=kind==='favorite'?'收藏':'继续观看';
    el.hint.textContent='媒体库本地记录';
    if(!state.total){el.meta.textContent=userStateReady?'这里还没有内容':'用户记录暂时无法读取';state.items=[];renderFull();return;}
    const ids=state.clientIds.slice(state.offset,state.offset+PAGE_SIZE);
    const d=await api('/api/smart/by-ids?ids='+encodeURIComponent(ids.join('\n')));
    if(token!==state.requestToken)return;
    state.items=d.items||[];
    const missing=ids.length-state.items.length;
    el.meta.textContent='共 '+state.total+' 条记录 · 当前页 '+state.items.length+' 项'+(missing?' · '+missing+' 项暂未找到（记录保留）':'');
    renderFull();scrollTopFast();
  }
  function changePage(delta){const next=Math.max(0,state.offset+delta*PAGE_SIZE);if(next===state.offset)return;if(state.route==='favorite'||state.route==='continue')loadClientSubset(state.route,{offset:next}).catch(e=>toast(e.message));else loadList(state.route,{offset:next}).catch(e=>toast(e.message));}

  async function toggleFavorite(id) {
    if(pendingFavorites.has(id))return;
    pendingFavorites.add(id);
    try {
      if(!userStateReady)await refreshUserState();
      await queueUserState(async()=>{
        const value=!state.favorites.has(id);
        const result=await postUserState({action:'favorite',path:id,value});
        if(result.favorite)state.favorites.add(id);else state.favorites.delete(id);
        state.clientIds=[];
        el.grid.querySelectorAll('[data-fav]').forEach(b=>{if(b.dataset.fav===id)b.classList.toggle('on',result.favorite);});
        updateViewerFav();
      });
      if(state.route==='favorite')await loadClientSubset('favorite',{offset:state.offset});
    }catch(e){toast('收藏保存失败：'+e.message);}
    finally{pendingFavorites.delete(id);}
  }
  function updateViewerFav(){el.favorite.textContent=state.current&&state.favorites.has(state.current.id)?'★ 已收藏':'☆ 收藏';}

  function renderViewerTags(item) {
    const tags = item?.tags || [];
    el.viewerTagStrip.innerHTML = `${tags.map(t=>`<button class="viewer-tag-chip" data-viewer-tag="${esc(t)}">#${esc(t)}</button>`).join('') || '<span class="viewer-no-tags">暂无标签</span>'}<button class="viewer-tag-add" id="viewerTagAdd">＋</button>`;
    el.viewerTagStrip.querySelectorAll('[data-viewer-tag]').forEach(b => b.onclick = () => { closeViewer(); el.search.value=b.dataset.viewerTag; searchNow(b.dataset.viewerTag); });
    const add = $('#viewerTagAdd'); if(add) add.onclick=()=>{if(state.current)openTagDialog(state.current);};
  }

  async function getProbe(item) {
    if (probeCache.has(item.id)) return probeCache.get(item.id);
    const d = await api(`/api/media/probe?path=${encodeURIComponent(item.id)}`);
    const probe = d.probe || {}; if(probe.ok&&!probe.probeTransient)probeCache.set(item.id, probe); return probe;
  }

  function renderProbe(probe) {
    state.currentProbe = probe;
    if (!probe?.ok) { el.diagnostics.textContent = probe?.error || '媒体信息读取失败'; return; }
    const bits = [probe.container, probe.videoCodec, probe.audioCodec && probe.audioCodec !== 'none' ? probe.audioCodec : '', probe.width&&probe.height?`${probe.width}×${probe.height}`:'', probe.fps?`${Number(probe.fps).toFixed(2)} fps`:''].filter(Boolean);
    el.diagnostics.textContent = `${bits.join(' · ')} · ${probe.reason||''}`;
    el.compatBtn.classList.toggle('recommended', probe.strategy !== 'native');
    if (probe.duration && !Number.isFinite(el.video.duration)) updateTimeline(0, probe.duration);
  }

  function playerDuration() {
    if (Number.isFinite(el.video.duration) && el.video.duration > 0) return el.video.duration;
    const d = Number(state.currentProbe?.duration); return Number.isFinite(d) && d > 0 ? d : 0;
  }
  function paintTimeline(current, duration) {
    const value = duration > 0 ? Math.round(Math.max(0, Math.min(1, current / duration)) * 1000) : 0;
    const label = formatTime(current);
    if (el.currentTime.textContent !== label) el.currentTime.textContent = label;
    if (Number(el.seekBar.value) !== value) el.seekBar.value = String(value);
    el.seekBar.setAttribute('aria-valuetext', label + ' / ' + formatTime(duration));
  }

  function updateTimeline(current = el.video.currentTime || 0, duration = playerDuration()) {
    const label = formatTime(duration);
    if (el.durationTime.textContent !== label) el.durationTime.textContent = label;
    el.seekBar.disabled = !(duration > 0 && el.video.readyState >= 1 && el.video.getAttribute('src'));
    // This is the only timeline owner. Playback events must not overwrite an
    // active drag or a target that the decoder has not yet reached.
    if (timeline.dragging) return;
    paintTimeline(timeline.pending?.target ?? current, duration);
  }

  function clearPendingSeek() {
    if (timeline.timer) clearTimeout(timeline.timer);
    timeline.timer = null;
    timeline.pending = null;
    el.seekBar.removeAttribute('aria-busy');
  }

  function releaseScrubPointer() {
    const pointerId = timeline.pointerId;
    timeline.dragging = false;
    timeline.pointerId = null;
    el.seekBar.classList.remove('is-scrubbing');
    if (pointerId != null) {
      try { if (el.seekBar.hasPointerCapture(pointerId)) el.seekBar.releasePointerCapture(pointerId); } catch {}
    }
  }

  function resetTimeline() {
    releaseScrubPointer();
    clearPendingSeek();
    timeline.failedTarget = null;
  }

  function cancelScrub() {
    if (!timeline.dragging) return;
    releaseScrubPointer();
    updateTimeline();
  }

  function recommendSeekCompat(reason, target) {
    timeline.failedTarget = target;
    el.compatBtn.classList.add('recommended');
    showNotice('当前文件定位不稳定', reason + '。可以点击“兼容播放”修复索引，或使用系统播放器。');
    el.playerNotice.dataset.kind = 'seek';
  }

  function finishPendingSeek() {
    const pending = timeline.pending;
    if (!pending || pending.session !== playbackSession || pending.source !== sourceGeneration) return;
    const tolerance = Math.max(0.35, Math.min(2, playerDuration() * 0.001));
    if (el.video.seeking || el.video.readyState < 2 || Math.abs(el.video.currentTime - pending.target) > tolerance) return;
    clearPendingSeek();
    timeline.failedTarget = null;
    if (el.playerNotice.dataset.kind === 'seek') hideNotice();
    updateTimeline();
    persistProgress(true);
  }

  function seekTo(target) {
    const duration = playerDuration();
    if (!(duration > 0) || el.video.readyState < 1 || !el.video.getAttribute('src')) {
      updateTimeline();
      return;
    }
    target = Math.max(0, Math.min(duration, Number(target) || 0));
    if (timeline.pending && Math.abs(timeline.pending.target - target) < 0.01) return;
    clearPendingSeek();
    timeline.failedTarget = null;
    if (!el.video.seeking && Math.abs(el.video.currentTime - target) < 0.025) {
      updateTimeline();
      return;
    }
    const pending = {target, session:playbackSession, source:sourceGeneration};
    timeline.pending = pending;
    el.seekBar.setAttribute('aria-busy', 'true');
    updateTimeline();
    // Install the monitor before assigning currentTime. A newer seek or source
    // invalidates the old monitor; no delayed callback can seek the next video.
    timeline.timer = setTimeout(() => {
      if (timeline.pending !== pending) return;
      finishPendingSeek();
      if (timeline.pending !== pending) return;
      clearPendingSeek();
      updateTimeline();
      if (el.viewer.open) recommendSeekCompat('浏览器在 8 秒内没有完成定位', target);
    }, 8000);
    try {
      el.video.currentTime = target;
      requestAnimationFrame(finishPendingSeek);
    } catch {
      clearPendingSeek();
      updateTimeline();
      recommendSeekCompat('浏览器拒绝定位到这个时间点', target);
    }
  }

  function previewScrub(clientX) {
    const rect = el.seekBar.getBoundingClientRect();
    // Keep the native range keyboard/accessibility semantics, but own pointer
    // dragging so release outside the track and pointer cancellation are safe.
    const inset = Math.min(8, rect.width / 2);
    const fraction = Math.max(0, Math.min(1, (clientX - rect.left - inset) / Math.max(1, rect.width - inset * 2)));
    timeline.preview = playerDuration() * fraction;
    paintTimeline(timeline.preview, playerDuration());
  }

  function finishScrub(event) {
    if (!timeline.dragging || event.pointerId !== timeline.pointerId) return;
    previewScrub(event.clientX);
    const target = timeline.preview;
    releaseScrubPointer();
    seekTo(target);
  }

  el.seekBar.title = '拖动定位；方向键前后 5 秒，PageUp / PageDown 前后 30 秒';
  el.seekBar.addEventListener('pointerdown', event => {
    if (el.seekBar.disabled || event.button !== 0 || event.isPrimary === false) return;
    event.preventDefault();
    clearPendingSeek();
    timeline.failedTarget = null;
    timeline.dragging = true;
    timeline.pointerId = event.pointerId;
    el.seekBar.classList.add('is-scrubbing');
    el.seekBar.focus({preventScroll:true});
    try { el.seekBar.setPointerCapture(event.pointerId); } catch {}
    previewScrub(event.clientX);
  });
  window.addEventListener('pointermove', event => {
    if (!timeline.dragging || event.pointerId !== timeline.pointerId) return;
    event.preventDefault();
    previewScrub(event.clientX);
  }, {passive:false});
  window.addEventListener('pointerup', finishScrub);
  window.addEventListener('pointercancel', event => {
    if (event.pointerId === timeline.pointerId) cancelScrub();
  });
  el.seekBar.addEventListener('lostpointercapture', cancelScrub);
  window.addEventListener('blur', cancelScrub);
  document.addEventListener('visibilitychange', () => { if (document.hidden) cancelScrub(); });
  el.seekBar.addEventListener('keydown', event => {
    const offsets = {ArrowLeft:-5, ArrowDown:-5, ArrowRight:5, ArrowUp:5, PageDown:-30, PageUp:30};
    if (!Object.hasOwn(offsets, event.key) && event.key !== 'Home' && event.key !== 'End') return;
    event.preventDefault();
    if (el.seekBar.disabled) return;
    const current = timeline.pending?.target ?? el.video.currentTime ?? 0;
    cancelScrub();
    seekTo(event.key === 'Home' ? 0 : event.key === 'End' ? playerDuration() : current + offsets[event.key]);
  });
  // Assistive technologies can change a native range without pointer events.
  const commitRangeValue = () => {
    if (!timeline.dragging) seekTo(playerDuration() * Number(el.seekBar.value) / 1000);
  };
  el.seekBar.addEventListener('input', commitRangeValue);
  el.seekBar.addEventListener('change', commitRangeValue);
  el.video.addEventListener('seeked', finishPendingSeek);
  el.video.addEventListener('canplay', finishPendingSeek);
  el.video.addEventListener('emptied', resetTimeline);
  el.viewer.addEventListener('close', resetTimeline);

  function setMode(mode, label) {
    state.playbackMode = mode; el.playMode.textContent = label; el.playMode.classList.toggle('compat', mode === 'compat');
  }
  function resetVideoSource() {
    sourceGeneration++;
    resetTimeline();
    if(sourceMetaListener){el.video.removeEventListener('loadedmetadata',sourceMetaListener);sourceMetaListener=null;}
    el.video.pause();el.video.removeAttribute('src');el.video.load();
    updateTimeline(0,state.currentProbe?.duration||0);el.playBtn.textContent='▶';
  }
  function loadVideoSource(url, mode='native', compatLabel='原生') {
    if(!state.current)return;
    const restore=state.restoreTime ?? state.progress[state.current.id]?.time ?? 0;
    resetVideoSource();setMode(mode,compatLabel);
    const generation=sourceGeneration, session=playbackSession;
    sourceMetaListener=()=>{
      sourceMetaListener=null;
      if(session!==playbackSession||generation!==sourceGeneration)return;
      const duration=playerDuration();
      if(restore>0&&(!duration||restore<duration-2)){try{el.video.currentTime=restore;}catch{}}
      updateTimeline(el.video.currentTime,duration);
      el.video.play().catch(()=>{});
    };
    el.video.addEventListener('loadedmetadata',sourceMetaListener,{once:true});
    el.video.src=url;el.video.load();
  }

  function cancelCompatRequest(path){
    if(!path)return;
    api('/api/compat/cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path}),keepalive:true}).catch(()=>{});
  }
  function resetCompatController(){
    compatGeneration++;compatPending=false;
    clearTimeout(state.compatPoll);state.compatPoll=null;
    state.compatJob=null;
  }
  function preferredCompatMode(probe){
    // Native decode failure may require full conversion even if the container
    // itself was compatible (e.g. H.264 10-bit). Try remux once first.
    return probe?.compatMode||'transcode';
  }
  async function startCompatibility(modeOverride='',{manual=false,force=false}={}){
    if(!state.current||compatPending)return;
    const item=state.current, session=playbackSession, generation=++compatGeneration;
    const active=()=>session===playbackSession&&generation===compatGeneration&&state.current?.id===item.id;
    compatPending=true;el.compatBtn.disabled=true;
    clearTimeout(state.compatPoll);state.compatPoll=null;
    const mode=modeOverride||preferredCompatMode(state.currentProbe);
    if(manual&&!force&&(state.compatJob?.blocked||state.currentProbe?.autoCompatBlocked&&mode==='transcode')){
      force=window.confirm('这个视频需要较耗时的兼容处理，可能占用 CPU 和磁盘。确认继续？原视频不会修改。');
      if(!force){compatPending=false;el.compatBtn.disabled=false;return;}
    }
    persistProgress(true);
    state.restoreTime=timeline.pending?.target ?? timeline.failedTarget ?? (el.video.readyState>=1 ? el.video.currentTime : state.progress[item.id]?.time ?? state.restoreTime ?? 0);
    resetTimeline();
    el.video.pause();
    showNotice(mode==='remux'?'正在准备兼容封装':'正在准备兼容播放',mode==='remux'?'保留视频编码，优先封装为 MP4（音频必要时转换）。':'正在生成本地 H.264/AAC 兼容文件，原文件不会修改。',0);
    const finish=()=>{if(!active())return;compatPending=false;clearTimeout(state.compatPoll);state.compatPoll=null;el.compatBtn.disabled=false;};
    const handle=job=>{
      if(!active())return;
      state.compatJob=job;
      if(job.status==='ready'){
        finish();hideNotice();
        loadVideoSource(job.url,'compat',job.mode==='remux'?'兼容封装':'兼容转码');return;
      }
      if(job.status==='error'){
        finish();
        if(job.blocked){el.compatBtn.classList.add('recommended');showNotice('自动兼容处理已暂停',(job.error||'文件较大')+' 可点击“兼容播放”确认手动处理。');}
        else showNotice('兼容播放失败',job.error||'FFmpeg 无法生成兼容版本');
        return;
      }
      showNotice(job.mode==='remux'?'正在准备兼容封装':'正在转为兼容格式',Number(job.progress||0).toFixed(1)+'% · '+(job.mode==='remux'?'优先保留视频编码':'H.264/AAC 临时转换'),job.progress);
      state.compatPoll=setTimeout(poll,700);
    };
    async function poll(){
      if(!active())return;
      try{
        const d=await api('/api/compat/status?id='+encodeURIComponent(state.compatJob.id));
        if(active())handle(d.job);
      }catch(e){if(active()){finish();showNotice('兼容播放失败',e.message);}}
    }
    try{
      const d=await api('/api/compat/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:item.id,mode,force})});
      if(!active()){
        // Do not cancel a newer session of the same item.
        if(state.current?.id!==item.id)cancelCompatRequest(item.id);
        return;
      }
      handle(d.job);
    }catch(e){if(active()){finish();showNotice('兼容播放失败',e.message);}}
  }

  async function fallbackNative(reason){
    if(!state.current||compatPending)return;
    if(state.playbackMode==='compat'){
      if(state.compatJob?.mode==='remux'){await startCompatibility('transcode');return;}
      showNotice('兼容视频无法播放','请手动尝试完整转码或系统播放器。');
      el.compatBtn.classList.add('recommended');return;
    }
    if(nativeFallback)return;
    nativeFallback=true;
    const item=state.current,session=playbackSession,source=sourceGeneration,generation=compatGeneration;
    let probe=state.currentProbe;
    try{if(!probe?.ok)probe=await (probePromise||getProbe(item));}catch{}
    if(session!==playbackSession||source!==sourceGeneration||generation!==compatGeneration||state.current?.id!==item.id||compatPending)return;
    if(probe?.ok){renderProbe(probe);await startCompatibility(preferredCompatMode(probe));}
    else{
      showNotice('媒体信息暂不可用',reason+'；请点击“兼容播放”重试，或使用系统播放器。');
      el.compatBtn.classList.add('recommended');
    }
  }

  async function openViewer(item) {
    clearHoverPreview(true);
    const previous=state.current?.id;
    if(previous)persistProgress(true);
    if(previous&&previous!==item.id)cancelCompatRequest(previous);
    playbackSession++;const session=playbackSession;
    resetCompatController();
    const openingGeneration=compatGeneration;
    const openingActive=()=>session===playbackSession&&openingGeneration===compatGeneration;
    state.current=null;state.currentProbe=null;resetVideoSource();
    state.current=item;state.hasPlayedCurrent=false;lastProgressWrite=0;nativeFallback=false;probePromise=null;state.restoreTime=state.progress[item.id]?.time||0;
    el.viewerTitle.textContent=item.name;el.viewerPath.textContent=item.path;el.manageTags.value=(item.tags||[]).join(', ');el.renameInput.value=item.stem||item.name.replace(/\.[^.]+$/,'');el.moveInput.value=item.folder||'';el.managePanel.classList.add('hidden');renderViewerTags(item);updateViewerFav();
    el.diagnostics.textContent='正在读取媒体信息…';el.compatBtn.disabled=false;el.compatBtn.classList.remove('recommended');setMode('native','原生');
    el.video.poster=item.thumb||'';
    showNotice('正在分析媒体','检查容器、编码和浏览器兼容性…');
    if(!el.viewer.open)el.viewer.showModal();
    const unsafe=UNSAFE_NATIVE_EXTS.has(String(item.ext||'').toLowerCase());
    // A completed, source-validated compatibility cache needs no new probe.
    // On a miss or a short lookup timeout, use the normal diagnostic path.
    if (unsafe) {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 1500);
      try {
        const cached = await api('/api/compat/cached?path=' + encodeURIComponent(item.id), {signal:controller.signal});
        if (!openingActive()) return;
        if (cached.job?.status === 'ready') {
          state.compatJob = cached.job;
          el.diagnostics.textContent = '已复用本地兼容缓存';
          hideNotice();
          loadVideoSource(cached.job.url, 'compat', cached.job.mode === 'remux' ? '兼容封装' : '兼容转码');
          return;
        }
      } catch {}
      finally { clearTimeout(timer); }
      if (!openingActive()) return;
    }
    // Native-compatible formats are not held hostage by a slow diagnostic.
    // Once a valid first frame is playing, do not switch simply because a probe
    // reports a warning. A real decode error triggers the one fallback owner.
    probePromise=getProbe(item);
    if(!unsafe)loadVideoSource(item.url,'native','原生');
    try{
      let probe=await probePromise;
      if(!openingActive())return;
      if(unsafe&&probe?.probeTransient){
        await new Promise(resolve=>setTimeout(resolve,300));
        if(!openingActive())return;
        probePromise=getProbe(item);probe=await probePromise;
        if(!openingActive())return;
      }
      renderProbe(probe);
      if(compatPending||nativeFallback)return;
      if(unsafe){
        if(probe?.ok)await startCompatibility(preferredCompatMode(probe));
        else{showNotice('媒体信息暂不可用',probe?.error||'请点击“兼容播放”重试');el.compatBtn.classList.add('recommended');}
      } else if(!el.video.error&&!state.compatJob){
        hideNotice();
      }
    }catch(e){
      if(!openingActive())return;
      el.diagnostics.textContent='诊断失败：'+e.message;
      if(unsafe&&!compatPending){showNotice('媒体信息暂不可用','请点击“兼容播放”重试，或使用系统播放器。');el.compatBtn.classList.add('recommended');}
      else if(!compatPending&&!state.compatJob&&!el.video.error)hideNotice();
    }
  }

  function persistProgress(force=false){
    // Probes and empty/blocked sources must never erase a previous position.
    if(timeline.pending||!state.current||!el.video.currentSrc||el.video.readyState<1||!Number.isFinite(el.video.duration)||el.video.duration<=0)return;
    const id=state.current.id, duration=el.video.duration, now=Date.now(), time=el.video.currentTime||0;
    if(!force&&now-lastProgressWrite<10000)return;
    const old=state.progress[id];
    if(time===0&&old?.time>0&&!state.hasPlayedCurrent)return;
    if(old&&Math.abs(old.time-time)<0.2&&old.duration===duration)return;
    lastProgressWrite=now;
    const value={time,duration,at:now};
    state.progress[id]=value;state.clientIds=[];
    queueUserState(async()=>{const result=await postUserState({action:'progress',path:id,value});if((state.progress[id]?.at||0)<=value.at&&result.progress)state.progress[id]=result.progress;}).catch(e=>toast('观看进度保存失败：'+e.message));
  }
  function closeViewer(){persistProgress(true);const path=state.current?.id;playbackSession++;resetCompatController();state.current=null;state.currentProbe=null;state.restoreTime=0;probePromise=null;resetVideoSource();hideNotice();if(el.viewer.open)el.viewer.close();if(path)cancelCompatRequest(path);}

  function openSingleImage(item){state.pack={title:item.name,images:[item]};state.packIndex=0;renderReader();el.reader.showModal();}
  async function openPack(folder){const d=await api(`/api/smart/pack?folder=${encodeURIComponent(folder)}`);state.pack=d;state.packIndex=0;renderReader();el.reader.showModal();}
  function renderReader(){if(!state.pack?.images?.length)return;const i=state.pack.images[state.packIndex];el.readerImage.src=i.url;el.readerTitle.textContent=state.pack.title||i.name;el.readerCounter.textContent=`${state.packIndex+1} / ${state.pack.images.length}`;const next=state.pack.images[state.packIndex+1];if(next){const pre=new Image();pre.src=next.url;}}
  function stepReader(d){if(!state.pack?.images?.length)return;state.packIndex=(state.packIndex+d+state.pack.images.length)%state.pack.images.length;renderReader();}

  function openTagDialog(item){state.tagTarget=item;el.tagDialogName.textContent=item.name;el.tagDialogInput.value=(item.tags||[]).join(', ');el.tagDialog.showModal();setTimeout(()=>el.tagDialogInput.focus(),20);}
  async function saveTagQuick(){const item=state.tagTarget;if(!item)return;const tags=el.tagDialogInput.value.split(/[,，]/).map(x=>x.trim()).filter(Boolean);try{await manage({action:'set_tags',paths:[item.id],tags,mode:'replace'});item.tags=tags;updateTagStrip(item);if(state.current?.id===item.id){state.current.tags=tags;renderViewerTags(state.current);el.manageTags.value=tags.join(', ');}el.tagDialog.close();toast('标签已保存');}catch(e){toast(e.message);}}
  async function rescan(){el.rescan.disabled=true;el.rescan.textContent='扫描中…';try{await api('/api/smart/rescan');probeCache.clear();await refreshUserState();await loadHome();toast('索引已刷新');}catch(e){toast(e.message);}finally{el.rescan.disabled=false;el.rescan.textContent='重新扫描';}}
  async function migrateClient(oldId,newId){probeCache.delete(oldId);state.clientIds=[];await api('/api/smart/rescan');await refreshUserState();}

  el.favorite.onclick=()=>{if(state.current)toggleFavorite(state.current.id);};
  el.manage.onclick=()=>el.managePanel.classList.toggle('hidden');
  el.saveTags.onclick=async()=>{if(!state.current)return;const tags=el.manageTags.value.split(/[,，]/).map(x=>x.trim()).filter(Boolean);try{await manage({action:'set_tags',paths:[state.current.id],tags,mode:'replace'});state.current.tags=tags;const listed=state.items.find(x=>x.id===state.current.id);if(listed){listed.tags=tags;updateTagStrip(listed);}renderViewerTags(state.current);toast('标签已保存');}catch(e){toast(e.message);}};
  el.renameBtn.onclick=async()=>{if(!state.current)return;const old=state.current.id;try{persistProgress(true);await userStateQueue;const d=await manage({action:'rename',path:old,stem:el.renameInput.value.trim()}),m=d.moved?.[0];if(m){await migrateClient(old,m.new);closeViewer();toast('已改名');state.route==='folder'?openFolder(state.folder):loadHome();}}catch(e){toast(e.message);}};
  el.moveBtn.onclick=async()=>{if(!state.current)return;const old=state.current.id;try{persistProgress(true);await userStateQueue;const d=await manage({action:'move',paths:[old],folder:el.moveInput.value.trim(),create:true}),m=d.moved?.[0];if(m){await migrateClient(old,m.new);closeViewer();toast('已移动');state.route==='folder'?openFolder(state.folder):loadHome();}}catch(e){toast(e.message);}};

  el.playBtn.onclick=()=>{if(!el.video.src)return;if(el.video.paused)el.video.play().catch(()=>{});else el.video.pause();};
  el.video.addEventListener('play',()=>{el.playBtn.textContent='❚❚';hideNotice();});
  el.video.addEventListener('playing',()=>{state.hasPlayedCurrent=true;});
  el.video.addEventListener('pause',()=>{el.playBtn.textContent='▶';persistProgress(true);});
  el.video.addEventListener('timeupdate',()=>{finishPendingSeek();updateTimeline();persistProgress(false);});
  el.video.addEventListener('durationchange',()=>updateTimeline());
  el.video.addEventListener('loadedmetadata',()=>updateTimeline());
  el.video.addEventListener('error',()=>{
    if(!state.current||!el.video.getAttribute('src')||compatPending)return;
    fallbackNative('浏览器解码失败');
  });
  el.video.addEventListener('loadeddata',()=>{
    if(state.current&&!compatPending&&el.video.currentSrc&&!el.video.videoWidth)fallbackNative('视频轨道没有正常显示');
  });

  el.volumeBar.oninput=()=>{el.video.volume=Number(el.volumeBar.value);el.video.muted=el.video.volume===0;el.muteBtn.textContent=el.video.muted?'🔇':'🔊';};
  el.muteBtn.onclick=()=>{el.video.muted=!el.video.muted;el.muteBtn.textContent=el.video.muted?'🔇':'🔊';};
  el.speedSelect.onchange=()=>{el.video.playbackRate=Number(el.speedSelect.value)||1;};
  el.compatBtn.onclick=async()=>{
    if(!state.current||compatPending)return;
    const session=playbackSession,item=state.current,source=sourceGeneration,generation=compatGeneration;
    const active=()=>session===playbackSession&&source===sourceGeneration&&generation===compatGeneration&&state.current?.id===item.id;
    let probe=state.currentProbe;
    if(!probe?.ok){
      el.compatBtn.disabled=true;
      try{probe=await getProbe(item);if(!active())return;renderProbe(probe);}
      catch(e){if(active())el.diagnostics.textContent='诊断失败：'+e.message;}
      finally{if(session===playbackSession&&!compatPending)el.compatBtn.disabled=false;}
    }
    // A cached/opening source may have become ready while this click awaited
    // diagnostics. Do not reinterpret an old click as "transcode this remux".
    if(!active())return;
    const mode=(state.playbackMode==='compat'&&state.compatJob?.mode==='remux')||state.compatJob?.blocked&&state.compatJob?.mode==='transcode'?'transcode':preferredCompatMode(probe);
    const forceUnknown=!probe?.ok;
    if(forceUnknown&&!window.confirm('无法可靠识别媒体信息。是否手动尝试转换？'))return;
    startCompatibility(mode,{manual:true,force:forceUnknown});
  };
  el.systemPlayerBtn.onclick=async()=>{if(!state.current)return;try{await api('/api/compat/open-system',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:state.current.id})});toast('已交给系统播放器');}catch(e){toast(e.message);}};
  el.fullscreenBtn.onclick=()=>{const target=el.shell;if(document.fullscreenElement)document.exitFullscreen();else target.requestFullscreen?.();};

  el.closeViewer.onclick=closeViewer;el.viewer.addEventListener('cancel',e=>{e.preventDefault();closeViewer();});
  el.closeReader.onclick=()=>el.reader.close();el.readerPrev.onclick=()=>stepReader(-1);el.readerNext.onclick=()=>stepReader(1);el.reader.addEventListener('cancel',e=>{e.preventDefault();el.reader.close();});
  el.closeTagDialog.onclick=el.cancelTagDialog.onclick=()=>el.tagDialog.close();el.saveTagDialog.onclick=saveTagQuick;el.tagDialogInput.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();saveTagQuick();}});
  el.prevPage.onclick=()=>changePage(-1);el.nextPage.onclick=()=>changePage(1);el.rescan.onclick=rescan;el.brand.onclick=()=>loadHome().catch(e=>toast(e.message));el.clearSearch.onclick=()=>{el.search.value='';loadHome().catch(e=>toast(e.message));};
  el.search.addEventListener('input',()=>{clearTimeout(searchTimer);searchTimer=setTimeout(()=>searchNow(el.search.value),240);});
  $$('.main-nav button').forEach(b=>b.onclick=()=>{const r=b.dataset.route;state.clientIds=[];if(r==='home')loadHome();else if(r==='root'){state.folder='';loadList('folder',{offset:0});}else if(r==='favorite'||r==='continue')loadClientSubset(r,{offset:0});else loadList(r,{offset:0});});
  document.addEventListener('keydown', event => {
    if (event.defaultPrevented || event.ctrlKey || event.altKey || event.metaKey) return;
    if (el.viewer.open && event.key === 'Escape') {
      if (!document.fullscreenElement) { event.preventDefault(); closeViewer(); }
      return;
    }
    // Let focused controls keep native keyboard activation (Space on rotation,
    // compatibility and fullscreen buttons; arrows on select/range inputs).
    if (event.target.closest?.('input,textarea,select,button,a,[contenteditable]:not([contenteditable="false"])')) return;
    if (el.reader.open) {
      if (event.key === 'ArrowLeft') { event.preventDefault(); stepReader(-1); }
      if (event.key === 'ArrowRight') { event.preventDefault(); stepReader(1); }
    }
    if (!el.viewer.open) return;
    if (event.key === ' ') { event.preventDefault(); if (!event.repeat) el.playBtn.click(); }
    if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
      event.preventDefault();
      seekTo((timeline.pending?.target ?? el.video.currentTime ?? 0) + (event.key === 'ArrowRight' ? 5 : -5));
    }
    if (event.key === 'e' || event.key === 'E') el.managePanel.classList.toggle('hidden');
  });
  window.addEventListener('beforeunload',()=>{persistProgress(true);clearThumbWork();clearInterval(state.compatPoll);});

  refreshUserState().catch(e=>toast('用户记录读取失败：'+e.message)).finally(()=>{if(!state.requestToken)loadHome().catch(e=>{el.meta.textContent='索引加载失败';toast(e.message);});});
})();
