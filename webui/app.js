(() => {
  "use strict";

  function preventAppZoom(){
    const stop = e => e.preventDefault();
    window.addEventListener('gesturestart', stop, {passive:false});
    window.addEventListener('gesturechange', stop, {passive:false});
    window.addEventListener('gestureend', stop, {passive:false});
    window.addEventListener('wheel', e=>{
      if(e.ctrlKey || e.metaKey) e.preventDefault();
    }, {passive:false});
    window.addEventListener('keydown', e=>{
      if(!(e.ctrlKey || e.metaKey)) return;
      if(['+','-','=','0'].includes(e.key)) e.preventDefault();
    });
  }
  preventAppZoom();

  const DEVICE_DEFINITION_CONTRACT = window.JOYTYPE_DEVICE_DEFINITION_CONTRACT;
  if(!DEVICE_DEFINITION_CONTRACT || !Array.isArray(DEVICE_DEFINITION_CONTRACT.definitions)){
    throw new Error('JoyType Device Definition contract is unavailable');
  }
  const DEVICE_DEFINITIONS_BY_FAMILY = Object.fromEntries(
    DEVICE_DEFINITION_CONTRACT.definitions.map(definition=>[definition.family.family_id,definition])
  );
  const joyConLDefinition = DEVICE_DEFINITIONS_BY_FAMILY['nintendo.joycon.left'];
  const joyConRDefinition = DEVICE_DEFINITIONS_BY_FAMILY['nintendo.joycon.right'];
  const iineMiniDefinition = DEVICE_DEFINITIONS_BY_FAMILY['iine.gamebrick.mini'];
  if(!joyConLDefinition || !joyConRDefinition || !iineMiniDefinition){
    throw new Error('Required Device Definition is unavailable');
  }
  const DEFAULT_DEVICE_LAYOUT_ID = joyConLDefinition.family.layout_id;
  // `num` is the display badge, `view` the home view, `fixed` means the
  // presentation target is not key-rebindable (the stick is mouse-driven).
  const DEVICE_LAYOUTS = {
    [joyConLDefinition.family.layout_id]: joyConLDefinition.presentation,
    [joyConRDefinition.family.layout_id]: joyConRDefinition.presentation,
    [iineMiniDefinition.family.layout_id]: iineMiniDefinition.presentation,
  };
  let currentLayoutId = DEFAULT_DEVICE_LAYOUT_ID;
  function layoutFor(id){ return DEVICE_LAYOUTS[id] || DEVICE_LAYOUTS[DEFAULT_DEVICE_LAYOUT_ID]; }
  function currentLayout(){ return layoutFor(currentLayoutId); }
  let buttonMap = currentLayout().buttons;
  let hotspotLayout = currentLayout().hotspots;
  function defaultButtonForLayout(){
    const preferred = currentLayout().defaultButton;
    if(preferred && buttonMap[preferred]) return preferred;
    return Object.keys(buttonMap).find(k=>!buttonMap[k].fixed) || Object.keys(buttonMap)[0] || 'STICK';
  }
  function syncLayoutState(){
    buttonMap = currentLayout().buttons;
    hotspotLayout = currentLayout().hotspots;
    if(!hotspotLayout[view]) view = '3d';
    const selectedButton=buttonMap[selected];
    if(!selectedButton || (selectedButton.view||'3d')!==view){
      selected=firstButtonForView(view)||defaultButtonForLayout();
    }
  }
  function applyLayout(id){
    const next = DEVICE_LAYOUTS[id] ? id : DEFAULT_DEVICE_LAYOUT_ID;
    if(currentLayoutId === next) return false;
    currentLayoutId = next;
    syncLayoutState();
    return true;
  }
  // JoyType is a remapper for driving dictation workflows; keep the primary
  // action taxonomy tight and task-focused.
  const ACTION_TYPES = [
    {id:'dictation',name:'VOICE',icon:'voice'}, {id:'keyboard',name:'KEYS',icon:'keys'},
    {id:'window',name:'WINDOW',icon:'window'},
  ];
  const TRIGGERS = [
    {id:'press',name:'PRESS'}, {id:'double',name:'DOUBLE'}, {id:'hold',name:'HOLD'},
  ];
  const DEFAULT_DOUBLE_MS = 280, DEFAULT_HOLD_MS = 350;
  const PROFILE_DISP = {default:'DEFAULT', vscode:'VS CODE', terminal_cli:'TERMINAL CLI'};
  const disp = n => PROFILE_DISP[n] || n.toUpperCase();
  const esc = v => String(v == null ? '' : v).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const layerLeaf = n => String(n||'').split('::').pop();
  const layerDisplay = n => {
    const d = DETAILS[n] || {};
    const key = d.displayName || layerLeaf(n);
    return PROFILE_DISP[key] || String(key||'').replace(/_/g,' ').toUpperCase();
  };
  const baseOf = n => {
    const d = DETAILS[n] || {};
    return d.base || n || DEFAULT_KEY;
  };
  const isBaseLayer = n => {
    const d = DETAILS[n] || {};
    return !!d.isBase || !d.base;
  };
  const isOverrideLayer = n => {
    const d = DETAILS[n] || {};
    return !!d.isOverride || !!d.base;
  };
  const appScope = d => {
    const ps=(d&&d.match&&d.match.process)||[];
    if(!ps.length) return 'NO APP MATCH';
    return ps.length>2 ? ps.slice(0,2).join(', ').toUpperCase()+' +'+(ps.length-2) : ps.join(', ').toUpperCase();
  };

  // ---- state ----
  let DETAILS = {};          // {profile: {isDefault, match, bindings(raw)}}
  const APPLICATION_FACADE_VERSION = 2;
  let APPLICATION_REVISION = 0;
  let CONFIGURATION_REVISION = 0;
  let DEFAULT_KEY = 'default';
  let order = [];            // profile names, default first
  let collapsedBases = {};   // {baseName: true}
  let editTarget = 'default';
  let selected = defaultButtonForLayout();
  let selectedTrigger = 'press';
  let inspectorTab = 'action';
  let view = '3d', zoom = 1;
  let EDIT = {type:'keyboard', keys:[]};   // in-progress action for `selected`
  let recording = false;
  let recCb = null, hostCaptureActive = false;
  let creating = false;      // false | 'profile' | 'override'
  let VOICE_HK = {hold:[], toggle:[]};  // dictation-IME hotkeys (global)
  let MOUSE_CFG = {};
  let mouseAccelSaved = null;
  let HAPTICS = {click:[], strength:'medium'};
  let CONNECTED_DEVICES = [];
  let AVAILABLE_DEVICES = [];
  // UI-only editing/view choice. Runtime input remains active for every
  // connected device and is never filtered by this value.
  let VIEW_DEVICE_ID = null;
  let DEVICE_PICKER_OPEN = false;
  let DESKTOP_PLATFORM = initialDesktopPlatform();
  let PERMISSIONS = [];
  let HAPTIC_EDIT = {clickEnabled:false, strength:'medium'};
  const STICK_PREVIEW_ACTIVE_INTERVAL_MS = 33;
  const STICK_PREVIEW_IDLE_INTERVAL_MS = 250;
  const STICK_PREVIEW_IDLE_MAGNITUDE = 0.02;
  const STICK_PREVIEW_IDLE_SAMPLE_COUNT = 6;
  let stickPreviewRunning = false, stickPreviewFrame = 0, stickPreviewTimer = 0, stickPreviewLast = 0;
  let stickPreviewIdleSamples = 0, stickPreviewIdle = false;
  let stickPreviewRequestPending = false, stickPreviewRequestSerial = 0;
  let statusPollTimer = 0;
  let lastAppliedStatusSignature = '';
  let APP_VISIBLE = true;
  let NO_DEVICE_WAIT_SKIPPED = false;
  const $ = s => document.querySelector(s), $$ = s => [...document.querySelectorAll(s)];
  function initialDesktopPlatform(){
    const params = new URLSearchParams(location.search);
    return params.get('platform') || (/Mac|iPhone|iPad/.test(navigator.platform) ? 'darwin' : '');
  }
  function applyShellPlatform(){
    const isMac = DESKTOP_PLATFORM === 'darwin';
    document.documentElement.classList.toggle('platform-mac', isMac);
    const app = $('#app');
    if(app) app.classList.toggle('platform-mac', isMac);
  }
  applyShellPlatform();
  const NO_DEVICE_WAIT = {
    particleCount:53,
    trailSpan:0.38,
    durationMs:4000,
    pulseDurationMs:3000,
    lemniscateA:20,
    lemniscateBoost:11,
    breathScaleMin:0.92,
    breathScaleMax:1.08,
  };
  const NO_DEVICE_WAIT_FRAME_INTERVAL_MS = 1000 / 24;
  let noDeviceWaitStartFrame = 0, noDeviceWaitTimer = 0;
  let noDeviceWaitStartedAt = 0, noDeviceWaitNextFrameAt = 0, noDeviceWaitRunning = false;

  function normalizeNoDeviceWaitProgress(progress){
    return ((progress % 1) + 1) % 1;
  }
  function noDeviceWaitDetailScale(time){
    const progress = (time % NO_DEVICE_WAIT.pulseDurationMs) / NO_DEVICE_WAIT.pulseDurationMs;
    return 0.35 + ((Math.sin(progress * Math.PI * 2 + 0.55) + 1) / 2) * 0.65;
  }
  function noDeviceWaitBreathScale(time){
    const progress = (time % NO_DEVICE_WAIT.pulseDurationMs) / NO_DEVICE_WAIT.pulseDurationMs;
    const eased = (Math.sin(progress * Math.PI * 2 - Math.PI / 2) + 1) / 2;
    return NO_DEVICE_WAIT.breathScaleMin + eased * (NO_DEVICE_WAIT.breathScaleMax - NO_DEVICE_WAIT.breathScaleMin);
  }
  function noDeviceWaitPoint(progress, detailScale){
    const t = progress * Math.PI * 2;
    const scale = NO_DEVICE_WAIT.lemniscateA + detailScale * NO_DEVICE_WAIT.lemniscateBoost;
    const denom = 1 + Math.sin(t) ** 2;
    return {
      x: 50 + (scale * Math.cos(t)) / denom,
      y: 50 + (scale * Math.sin(t) * Math.cos(t)) / denom,
    };
  }
  function ensureNoDeviceWaitCanvas(){
    const canvas = $('#noDeviceWaitCanvas');
    if(!canvas) return null;
    const width = 350, height = 234;
    const ratio = Math.max(1, window.devicePixelRatio || 1);
    const pixelWidth = Math.round(width * ratio), pixelHeight = Math.round(height * ratio);
    if(canvas.width !== pixelWidth || canvas.height !== pixelHeight){
      canvas.width = pixelWidth;
      canvas.height = pixelHeight;
    }
    const context = canvas.getContext('2d');
    return context ? {context, width, height, ratio} : null;
  }
  function renderNoDeviceWait(now){
    noDeviceWaitStartFrame = 0;
    if(!noDeviceWaitRunning) return;
    if(!noDeviceWaitNextFrameAt) noDeviceWaitNextFrameAt = now;
    while(noDeviceWaitNextFrameAt <= now + 0.5){
      noDeviceWaitNextFrameAt += NO_DEVICE_WAIT_FRAME_INTERVAL_MS;
    }
    const time = now - noDeviceWaitStartedAt;
    const progress = (time % NO_DEVICE_WAIT.durationMs) / NO_DEVICE_WAIT.durationMs;
    const detailScale = noDeviceWaitDetailScale(time);
    const breathScale = noDeviceWaitBreathScale(time);
    const surface = ensureNoDeviceWaitCanvas();
    if(surface){
      const {context, width, height, ratio} = surface;
      const scale = height / 100;
      const offsetX = (width - height) / 2;
      context.setTransform(ratio, 0, 0, ratio, 0, 0);
      context.clearRect(0, 0, width, height);
      context.save();
      context.translate(offsetX + 50 * scale, 50 * scale);
      context.scale(scale * breathScale, scale * breathScale);
      context.translate(-50, -50);
      context.fillStyle = getComputedStyle(document.documentElement).getPropertyValue('--orange').trim() || '#ff5738';
      for(let index = 0; index < NO_DEVICE_WAIT.particleCount; index += 1){
        const tailOffset = index / Math.max(1, NO_DEVICE_WAIT.particleCount - 1);
        const point = noDeviceWaitPoint(normalizeNoDeviceWaitProgress(progress - tailOffset * NO_DEVICE_WAIT.trailSpan), detailScale);
        const fade = Math.pow(1 - tailOffset, 0.56);
        context.globalAlpha = 0.025 + fade * 0.88;
        context.beginPath();
        context.arc(point.x, point.y, 0.55 + fade * 2.55, 0, Math.PI * 2);
        context.fill();
      }
      context.restore();
    }
    const delay = Math.max(0, noDeviceWaitNextFrameAt - performance.now());
    noDeviceWaitTimer = setTimeout(()=>{
      noDeviceWaitTimer = 0;
      renderNoDeviceWait(performance.now());
    }, delay);
  }
  function setNoDeviceWaitRunning(running){
    const shouldRun=!!running && APP_VISIBLE;
    if(!shouldRun){
      noDeviceWaitRunning = shouldRun;
      if(noDeviceWaitStartFrame) cancelAnimationFrame(noDeviceWaitStartFrame);
      if(noDeviceWaitTimer) clearTimeout(noDeviceWaitTimer);
      noDeviceWaitStartFrame = 0;
      noDeviceWaitTimer = 0;
      noDeviceWaitNextFrameAt = 0;
      return;
    }
    if(shouldRun === noDeviceWaitRunning && (noDeviceWaitStartFrame || noDeviceWaitTimer)) return;
    noDeviceWaitRunning = shouldRun;
    noDeviceWaitStartedAt = performance.now();
    noDeviceWaitNextFrameAt = 0;
    ensureNoDeviceWaitCanvas();
    if(!noDeviceWaitStartFrame) noDeviceWaitStartFrame = requestAnimationFrame(renderNoDeviceWait);
  }

  // ---- scale-to-fit ----
  const DESIGN_W = 1600, DESIGN_H = 900;
  let fitFrame = 0, lastFitW = 0, lastFitH = 0, lastFitTransform = '';
  function fit(){
    const w = document.documentElement.clientWidth, h = document.documentElement.clientHeight;
    if (w<2||h<2) return;
    const scale = Math.min(w/DESIGN_W,h/DESIGN_H);
    const left = Math.round((w-DESIGN_W*scale)/2);
    const top = Math.round((h-DESIGN_H*scale)/2);
    const transform = `translate(${left}px,${top}px) scale(${scale})`;
    if (w===lastFitW && h===lastFitH && transform===lastFitTransform) return;
    lastFitW = w; lastFitH = h;
    lastFitTransform = transform;
    $('#app').style.transform=transform;
  }
  function requestFit(){
    if(fitFrame) return;
    fitFrame = requestAnimationFrame(()=>{ fitFrame = 0; fit(); });
  }
  addEventListener('resize', requestFit); addEventListener('load', requestFit);
  requestFit();

  let toastTimer;
  function toast(msg){ const t=$('#toast'); t.textContent=msg; t.classList.add('show');
    clearTimeout(toastTimer); toastTimer=setTimeout(()=>t.classList.remove('show'),1700); }

  // ---- action <-> label / editor ----
  function isMacDesktop(){ return DESKTOP_PLATFORM === 'darwin'; }
  function keyLabel(k){
    k=String(k); const low=k.toLowerCase();
    if(['cmd','command','meta','super','lcmd','lcommand','rcmd','rcommand'].includes(low)) return 'CMD';
    if(['win','lwin','rwin'].includes(low)) return isMacDesktop() ? 'CMD' : low.toUpperCase();
    if(['fn','function','globe'].includes(low)) return 'FN';
    const a={up:'UP',down:'DOWN',left:'LEFT',right:'RIGHT',esc:'ESC',escape:'ESC',
      ctrl:'CTRL',control:'CTRL',shift:'SHIFT',alt:'ALT',
      enter:'ENTER',return:'ENTER',tab:'TAB',space:'SPACE'}[low];
    return a||k.toUpperCase();
  }
  function keyText(keys, fallback){
    const k=[].concat(keys||[]).filter(Boolean);
    return k.length ? k.map(keyLabel).join(' + ') : fallback;
  }
  function modeIcon(id){
    const icons={
      dictation:'<svg class="mode-glyph" aria-hidden="true" viewBox="0 0 40 40"><rect x="15" y="5" width="10" height="19" rx="5"></rect><path d="M10 19v2c0 6 4 10 10 10s10-4 10-10v-2"></path><path d="M20 31v5"></path><path d="M14 36h12"></path></svg>',
      keyboard:'<svg class="mode-glyph" aria-hidden="true" viewBox="0 0 40 40"><rect x="8" y="11" width="24" height="18" rx="1"></rect><path d="M13 17h14"></path><path d="M13 23h14"></path></svg>',
      window:'<svg class="mode-glyph" aria-hidden="true" viewBox="0 0 40 40"><rect x="8" y="10" width="17" height="14"></rect><rect x="15" y="16" width="17" height="14"></rect></svg>'
    };
    return icons[id]||icons.window;
  }
  function bindPseudoButton(el, fn){
    el.addEventListener('click',fn);
    el.addEventListener('keydown',e=>{ if(e.key==='Enter'||e.key===' '){ e.preventDefault(); fn(e); } });
  }
  function lowerKeys(keys){ return [].concat(keys||[]).map(k=>String(k).toLowerCase()); }
  const SHIFT_KEYS = ['shift','lshift','rshift'];
  const ALT_KEYS = ['alt','lalt','ralt'];
  const CMD_KEYS = ['cmd','command','meta','super','win','lcmd','lcommand','lwin','rcmd','rcommand','rwin'];
  function hasAny(keys, names){ return keys.some(k=>names.includes(k)); }
  function onlyWindowKeys(keys, modifierKeys){
    return keys.every(k=>k==='tab' || SHIFT_KEYS.includes(k) || modifierKeys.includes(k));
  }
  function windowDirectionFromAction(raw){
    if(!raw || !('hotkey' in raw)) return null;
    const keys=lowerKeys(raw.hotkey);
    const hasTab=keys.includes('tab');
    const hasShift=hasAny(keys, SHIFT_KEYS);
    const hasWindowModifier = (
      (hasAny(keys, ALT_KEYS) && onlyWindowKeys(keys, ALT_KEYS)) ||
      (hasAny(keys, CMD_KEYS) && onlyWindowKeys(keys, CMD_KEYS))
    );
    if(!hasTab || !hasWindowModifier) return null;
    if(keys.length===2 && !hasShift) return 'forward';
    if(keys.length===3 && hasShift) return 'reverse';
    return null;
  }
  function windowActionForDirection(direction){
    const modifier = isMacDesktop() ? 'cmd' : 'alt';
    return direction==='reverse'
      ? {hotkey:['shift', modifier, 'tab']}
      : {hotkey:[modifier, 'tab']};
  }
  function normalizeHold(raw){
    if(!raw) return null;
    if(raw.action) return {action:raw.action, after_ms:Number(raw.after_ms||DEFAULT_HOLD_MS), on_release:!!raw.on_release};
    return {action:raw, after_ms:DEFAULT_HOLD_MS, on_release:false};
  }
  function splitBinding(raw){
    const out={press:null,double:null,hold:null,double_ms:DEFAULT_DOUBLE_MS};
    if(!raw) return out;
    if(raw.triggers){
      const t=raw.triggers||{};
      out.press=t.press||null; out.double=t.double||null; out.hold=normalizeHold(t.hold);
      out.double_ms=Number(t.double_ms||DEFAULT_DOUBLE_MS);
      return out;
    }
    out.press=raw;
    return out;
  }
  function actionForTrigger(raw,trig){
    const b=splitBinding(raw);
    if(trig==='hold') return b.hold ? b.hold.action : null;
    return b[trig] || null;
  }
  function isPushToTalkAction(action){ return !!(action && action.voice===true && Object.keys(action).length===1); }
  function triggerHasAction(raw,trig){ return !!actionForTrigger(raw,trig); }
  function bindingToRaw(b){
    const hasDouble=!!b.double, hasHold=!!b.hold;
    const hasCustomDoubleMs=Number(b.double_ms||DEFAULT_DOUBLE_MS)!==DEFAULT_DOUBLE_MS;
    if(!hasDouble && !hasHold && !hasCustomDoubleMs) return b.press || null;
    const t={};
    if(b.press) t.press=b.press;
    if(b.double) t.double=b.double;
    if(hasHold) t.hold={after_ms:Number(b.hold.after_ms||DEFAULT_HOLD_MS), on_release:!!b.hold.on_release, action:b.hold.action};
    if(hasCustomDoubleMs) t.double_ms=Number(b.double_ms);
    return {triggers:t};
  }
  function applyTuneTimingToBinding(next){
    next.double_ms=Number(EDIT.doubleMs||DEFAULT_DOUBLE_MS);
    if(next.hold){
      next.hold={
        after_ms:Number(EDIT.holdMs||DEFAULT_HOLD_MS),
        on_release:!!EDIT.holdOnRelease,
        action:next.hold.action,
      };
    }
  }
  function editForTrigger(raw,trig){
    const parts=splitBinding(raw);
    const ed=actionToEdit(actionForTrigger(raw,trig));
    const h=parts.hold;
    ed.doubleMs=Number(parts.double_ms||DEFAULT_DOUBLE_MS);
    ed.holdMs=h ? Number(h.after_ms||DEFAULT_HOLD_MS) : DEFAULT_HOLD_MS;
    ed.holdOnRelease=h ? !!h.on_release : false;
    return ed;
  }
  function actionTypeLabel(raw){
    if(!raw) return '—';
    if(windowDirectionFromAction(raw)) return 'WINDOW';
    if('key' in raw || 'hotkey' in raw) return 'KEYBOARD';
    if(raw.voice===true || raw.voice_toggle===true) return 'DICTATION';
    return 'UNKNOWN';
  }
  function labelOf(raw){
    if(!raw) return '—';
    if(raw.triggers){
      const b=splitBinding(raw), parts=[];
      if(b.press) parts.push('P '+labelOf(b.press));
      if(b.double) parts.push('D '+labelOf(b.double));
      if(b.hold) parts.push('H '+labelOf(b.hold.action));
      return parts.length ? parts.join(' / ') : '—';
    }
    if('key' in raw) return keyLabel(raw.key);
    const windowDir=windowDirectionFromAction(raw);
    if(windowDir) return windowDir==='reverse' ? 'REVERSE' : 'FORWARD';
    if('hotkey' in raw) return [].concat(raw.hotkey).map(keyLabel).join('+');
    if(raw.voice===true) return 'PUSH TO TALK';
    if(raw.voice_toggle===true) return 'DICTATION';
    return '?';
  }

  function actionToEdit(raw){
    if(!raw) return {type:'keyboard', keys:[]};
    if('key' in raw) return {type:'keyboard', keys:[String(raw.key)]};
    const windowDir=windowDirectionFromAction(raw);
    if(windowDir) return {type:'window', direction:windowDir};
    if('hotkey' in raw) return {type:'keyboard', keys:[].concat(raw.hotkey).map(String)};
    if(raw.voice===true) return {type:'dictation', voice:'hold'};
    if(raw.voice_toggle===true) return {type:'dictation', voice:'toggle'};
    return {type:'keyboard', keys:[]};
  }
  function editToAction(ed){
    if(ed.type==='keyboard'){ const k=ed.keys||[]; if(!k.length) return null; return k.length===1?{key:k[0]}:{hotkey:k}; }
    if(ed.type==='dictation') return ed.voice==='toggle'?{voice_toggle:true}:{voice:true};
    if(ed.type==='window') return windowActionForDirection(ed.direction);
    return null;
  }
  function canonicalAction(raw){
    if(!raw) return null;
    if(raw.triggers){
      const b=splitBinding(raw), t={};
      if(b.press) t.press=canonicalAction(b.press);
      if(b.double) t.double=canonicalAction(b.double);
      if(b.hold) t.hold={after_ms:Number(b.hold.after_ms||DEFAULT_HOLD_MS), on_release:!!b.hold.on_release, action:canonicalAction(b.hold.action)};
      if(b.double_ms && Number(b.double_ms)!==DEFAULT_DOUBLE_MS) t.double_ms=Number(b.double_ms);
      return {triggers:t};
    }
    const windowDir=windowDirectionFromAction(raw);
    if(windowDir) return windowActionForDirection(windowDir);
    if('hotkey' in raw) return {hotkey:[].concat(raw.hotkey).map(String)};
    if('key' in raw) return {key:String(raw.key)};
    return raw;
  }
  function sameBinding(a,b){ return JSON.stringify(canonicalAction(a))===JSON.stringify(canonicalAction(b)); }
  function editLabel(ed){
    if(ed.type==='window') return ed.direction==='reverse' ? 'REVERSE' : 'FORWARD';
    const a=editToAction(ed); return a?labelOf(a):'—';
  }
  function normalizeStrength(v){
    const s=String(v||'medium').toLowerCase();
    if(s==='light' || s==='low') return 'light';
    if(s==='strong' || s==='high') return 'strong';
    return 'medium';
  }
  function normalizeHaptics(raw){
    const cfg=raw||{};
    const click=[...new Set([].concat(cfg.click||[]).map(String).filter(Boolean))];
    return {click, strength:normalizeStrength(cfg.strength)};
  }
  function resetHapticEdit(){
    const cfg=normalizeHaptics(HAPTICS);
    HAPTIC_EDIT={clickEnabled:cfg.click.includes(selected), strength:cfg.strength};
  }
  function hapticDraftConfig(){
    const click=(HAPTICS.click||[]).filter(k=>k!==selected);
    if(HAPTIC_EDIT.clickEnabled) click.push(selected);
    return normalizeHaptics({click, strength:HAPTIC_EDIT.strength});
  }
  function sameClickList(a,b){
    const aa=[...new Set([].concat(a||[]).map(String))].sort();
    const bb=[...new Set([].concat(b||[]).map(String))].sort();
    return JSON.stringify(aa)===JSON.stringify(bb);
  }
  function hapticsDirty(){
    if(!currentDeviceSupportsHaptics()) return false;
    if(buttonMap[selected] && buttonMap[selected].fixed) return false;
    const cur=normalizeHaptics(HAPTICS), next=hapticDraftConfig();
    return !sameClickList(cur.click,next.click) || cur.strength!==next.strength;
  }
  function actionDirty(){
    if(buttonMap[selected] && buttonMap[selected].fixed) return false;
    const composed=composedBindingForEdit(), cur=effectiveRaw(selected);
    return composed!==null && !sameBinding(composed, cur===undefined?null:cur);
  }

  // ---- binding resolution (inheritance) ----
  function ownRaw(profile, btn){ const d=DETAILS[profile]; return d && d.bindings ? d.bindings[btn] : undefined; }
  function effectiveRaw(btn){
    const o = ownRaw(editTarget, btn);
    if(o !== undefined) return o;
    return ownRaw(baseOf(editTarget), btn);
  }
  function isOverride(btn){ return isOverrideLayer(editTarget) && ownRaw(editTarget,btn)!==undefined; }
  function bindStateOf(btn){
    if(buttonMap[btn] && buttonMap[btn].fixed) return 'MOUSE';
    if(isBaseLayer(editTarget)) return 'BASE';
    return isOverride(btn) ? 'OVERRIDE' : 'INHERITED';
  }
  function bindingFor(btn){ if(buttonMap[btn] && buttonMap[btn].fixed) return 'MOUSE'; return labelOf(effectiveRaw(btn)); }
  function buttonZone(d){
    const raw=(d && d.group ? d.group : '').split(' · ')[0];
    return raw==='LEFT' ? 'D-PAD' : raw;
  }

  // ---- render: header / status ----
  function renderHeaderProfile(){
    const ph=$('#profileHeader'); if(ph) ph.textContent = '';
    const eh=$('#editingHint');
    if(eh){
      if(isOverrideLayer(editTarget)) eh.textContent = layerDisplay(baseOf(editTarget))+' · '+layerDisplay(editTarget)+' OVERRIDE';
      else eh.textContent = layerDisplay(editTarget)+' · BASE LAYER';
    }
  }
  function batteryBars(value){
    const raw = Number(value) || 0;
    if(raw <= 0) return 0;
    if(raw <= 4) return Math.max(1, Math.min(5, Math.round(raw * 1.25)));
    return Math.max(0, Math.min(5, Math.ceil(raw/20)));
  }
  function batteryPercent(value){
    const raw=Number(value);
    if(!Number.isFinite(raw) || raw<=4) return null;
    return Math.max(0,Math.min(100,Math.round(raw)));
  }
  function normalizeDevices(s){
    s = s || {};
    const source = Array.isArray(s.devices) ? s.devices : [];
    const out = [];
    source.forEach((d,idx)=>{
      if(!d) return;
      const layoutId = d.layout_id || '';
      out.push({
        id:String(d.id || layoutId || idx),
        physical_id:String(d.physical_id || d.id || layoutId || idx),
        name:String(d.name || d.display_name || layoutFor(layoutId).title || 'Device'),
        layout_id:layoutId,
        battery:Number.isFinite(Number(d.battery)) ? Number(d.battery) : -1,
        charging:!!d.charging,
        controls:Array.isArray(d.controls) ? d.controls.slice() : [],
        lifecycle:String(d.lifecycle || ''),
        health:String(d.health || ''),
      });
    });
    if(out.length) return out;
    if(!s.connected) return [];
    const layoutId = DEVICE_LAYOUTS[s.layout_id] ? s.layout_id : currentLayoutId;
    return [{
      id:String(s.device || layoutId || 'device'),
      physical_id:String(s.device || layoutId || 'device'),
      name:String(s.device || layoutFor(layoutId).title || 'Joy-Con'),
      layout_id:layoutId,
      battery:Number.isFinite(Number(s.battery)) ? Number(s.battery) : -1,
      charging:!!s.charging,
      controls:Array.isArray(s.controls) ? s.controls.slice() : [],
      lifecycle:String(s.lifecycle || ''),
      health:String(s.health || ''),
    }];
  }
  function normalizeAvailableDevices(s){
    s = s || {};
    const source = Array.isArray(s.available_devices)
      ? s.available_devices
      : (Array.isArray(s.devices) ? s.devices : []);
    return source.filter(Boolean).map((d,idx)=>({
      id:String(d.id || idx),
      physical_id:String(d.physical_id || d.id || idx),
      name:String(d.name || d.display_name || 'Input device'),
      adapter:String(d.adapter || d.adapter_name || ''),
      layout_id:String(d.layout_id || ''),
      battery:Number.isFinite(Number(d.battery)) ? Number(d.battery) : -1,
      charging:!!d.charging,
      controls:Array.isArray(d.controls) ? d.controls.slice() : [],
      capabilities:Array.isArray(d.capabilities) ? d.capabilities.slice() : [],
      lifecycle:String(d.lifecycle || ''),
      health:String(d.health || ''),
    }));
  }
  function setDevicePickerOpen(open){
    DEVICE_PICKER_OPEN=!!open;
    const button=$('#devicePickerButton'), menu=$('#devicePickerMenu');
    if(DEVICE_PICKER_OPEN && (!button || button.hidden)) DEVICE_PICKER_OPEN=false;
    if(button) button.setAttribute('aria-expanded', DEVICE_PICKER_OPEN?'true':'false');
    if(menu) menu.hidden=!DEVICE_PICKER_OPEN;
  }
  function devicePickerMode(choiceCount, connectedCount, selectedAvailable){
    if(choiceCount < 1) return 'hidden';
    if(choiceCount > 1 || connectedCount < 1 || !selectedAvailable) return 'multiple';
    return 'single';
  }
  function deviceChoices(){
    const source=AVAILABLE_DEVICES.length ? AVAILABLE_DEVICES : CONNECTED_DEVICES;
    const choices=source.map(device=>{
      const runtime=CONNECTED_DEVICES.find(active=>
        active.id===device.id
        || (!!device.physical_id && active.physical_id===device.physical_id)
      );
      const connected=!!runtime;
      const health=String((runtime && runtime.health) || device.health || '');
      const lifecycle=String((runtime && runtime.lifecycle) || device.lifecycle || '');
      if(!runtime || runtime.battery<0) return {...device,health,lifecycle,connected};
      return {...device,battery:runtime.battery,charging:runtime.charging,health,lifecycle,connected};
    });
    return choices;
  }
  function currentDeviceChoice(){
    const choices=deviceChoices();
    const active=CONNECTED_DEVICES[0] || null;
    const selected=VIEW_DEVICE_ID
      ? choices.find(d=>d.id===VIEW_DEVICE_ID) || null
      : null;
    const activeChoice=active
      ? choices.find(d=>d.id===active.id)
        || choices.find(d=>d.physical_id===active.physical_id)
        || active
      : null;
    return selected || activeChoice || choices[0] || null;
  }
  function renderWorkspaceDeviceTitle(){
    const current=currentDeviceChoice();
    const value=current ? current.name : currentLayout().title;
    const title=$('#deviceTitle');
    const pickerLabel=$('#devicePickerLabel');
    if(title) title.textContent=value;
    if(pickerLabel) pickerLabel.textContent=value;
  }
  function renderDevicePicker(){
    const menu=$('#devicePickerMenu');
    const button=$('#devicePickerButton');
    const title=$('#deviceTitle');
    const status=$('#deviceStatus');
    const workspaceBattery=$('#workspaceDeviceBattery');
    const choices=deviceChoices();
    const current=currentDeviceChoice();
    const selectedAvailable=!VIEW_DEVICE_ID
      || choices.some(d=>d.id===VIEW_DEVICE_ID);
    const pickerMode=devicePickerMode(choices.length, CONNECTED_DEVICES.length, selectedAvailable);
    if(status) status.dataset.pickerMode=pickerMode;
    if(workspaceBattery){
      const showBattery=!!current && current.battery>=0;
      workspaceBattery.hidden=!showBattery;
      workspaceBattery.innerHTML=showBattery
        ? deviceBatteryHtml(current.battery,current.charging)
        : '';
    }
    renderWorkspaceDeviceTitle();
    if(title) title.hidden=pickerMode!=='single';
    if(button) button.hidden=pickerMode!=='multiple';
    if(pickerMode!=='multiple') setDevicePickerOpen(false);
    if(!menu) return;
    menu.innerHTML=choices.map(device=>{
      const isSelected=!!current && device.id===current.id;
      const adapter=(device.adapter||device.layout_id||'INPUT DEVICE').replace(/[-_]/g,' ').toUpperCase();
      const battery=device.battery>=0 ? deviceBatteryHtml(device.battery,device.charging) : '';
      const connection=device.health==='unresponsive'
        ? 'UNRESPONSIVE · CONFIRMING'
        : device.health==='offline'
          ? 'OFFLINE'
          : device.connected ? 'CONNECTED' : 'AVAILABLE';
      return `<button type="button" class="device-option${isSelected?' selected':''}${device.connected?' connected':''}" role="option" aria-selected="${isSelected?'true':'false'}" data-device-id="${esc(device.id)}"><span class="device-option-indicator" aria-hidden="true"></span><span class="device-option-copy"><span class="device-option-name">${esc(device.name)}</span><span class="device-option-meta">${esc(adapter)} · ${connection}</span></span>${battery}</button>`;
    }).join('');
  }
  function chooseDevice(deviceId){
    const choice=deviceChoices().find(device=>device.id===deviceId);
    if(!choice) return;
    VIEW_DEVICE_ID=deviceId;
    const layoutChanged=DEVICE_LAYOUTS[choice.layout_id]
      ? applyLayout(choice.layout_id)
      : false;
    setDevicePickerOpen(false);
    if(layoutChanged && DETAILS[editTarget]){
      EDIT = editForTrigger(effectiveRaw(selected), selectedTrigger);
      resetHapticEdit();
      renderAll();
    } else if(layoutChanged){
      renderView();
    }
    renderDevicePicker();
    setDeviceStatus(currentDeviceStatusMode(true));
  }
  function chooseDeviceFromPointerEvent(e){
    if(typeof e.button==='number' && e.button!==0) return false;
    const option=e.target.closest('.device-option');
    if(!option) return false;
    e.preventDefault();
    e.stopPropagation();
    chooseDevice(option.dataset.deviceId);
    return true;
  }
  function hasConnectedDevice(){
    return CONNECTED_DEVICES.length > 0;
  }
  function currentDeviceHealth(){
    const current=currentDeviceChoice();
    return String((current && current.health) || '');
  }
  function currentDeviceStatusMode(running){
    const current=currentDeviceChoice();
    const health=currentDeviceHealth();
    if(health==='unresponsive' || health==='offline') return health;
    if(current && current.connected) return 'connected';
    return running ? 'searching' : 'offline';
  }
  function acknowledgeSourceHealth(s,presentationRevision){
    if(!window.bridge || typeof bridge.acknowledgeHealthDisplay!=='function') return;
    const sources=Array.isArray(s.sources) ? s.sources : [];
    const devices=Array.isArray(s.devices) ? s.devices : [];
    bridge.acknowledgeHealthDisplay(JSON.stringify({
      presentation_revision:presentationRevision,
      sources,
      devices,
    }));
  }
  function currentDeviceSupportsHaptics(){
    const active=CONNECTED_DEVICES.find(d=>d.layout_id===currentLayoutId) || CONNECTED_DEVICES[0];
    if(!active) return false;
    const catalog=AVAILABLE_DEVICES.find(d=>d.id===active.id);
    return !!catalog && catalog.capabilities.includes('haptic.click');
  }
  function normalizePermissions(raw){
    if(!Array.isArray(raw)) return [];
    return raw.filter(Boolean).map(p=>({
      id:String(p.id || ''),
      label:String(p.label || ''),
      granted:p.granted === true,
      required:p.required === true,
      detail:String(p.detail || ''),
    }));
  }
  function permissionById(id){
    return PERMISSIONS.find(p=>p.id===id) || null;
  }
  function macAccessibilityMissing(){
    const perm = permissionById('accessibility');
    return isMacDesktop() && !!perm && perm.required && !perm.granted;
  }
  function macAccessibilityBlocked(){
    return hasConnectedDevice() && macAccessibilityMissing();
  }
  function pullDeviceStatus(){
    if(!window.bridge || !bridge.getStatus) return;
    bridge.getStatus(s=>applyStatus(JSON.parse(s)));
  }
  function setStatusPolling(active){
    active=!!active && APP_VISIBLE;
    if(!active){
      if(statusPollTimer) clearInterval(statusPollTimer);
      statusPollTimer = 0;
      return;
    }
    if(statusPollTimer || !window.bridge || !bridge.getStatus) return;
    statusPollTimer = setInterval(pullDeviceStatus, 3000);
  }
  function deviceSurfaceState(connected, waitDismissed){
    if(connected) return 'connected';
    return waitDismissed ? 'scanning' : 'loading';
  }
  function renderDeviceAvailability(){
    const waiting = !hasConnectedDevice();
    const surface = deviceSurfaceState(!waiting, NO_DEVICE_WAIT_SKIPPED);
    const showWait = surface === 'loading';
    const app = $('#app');
    app.dataset.deviceSurface = surface;
    const inspector=$('.inspector');
    if(inspector) inspector.setAttribute('aria-hidden', surface === 'connected' ? 'false' : 'true');
    renderPermissionBlocker();
    setNoDeviceWaitRunning(showWait);
    setStatusPolling(macAccessibilityMissing());
  }
  function skipNoDeviceWait(){
    NO_DEVICE_WAIT_SKIPPED = true;
    renderDeviceAvailability();
    requestFit();
  }
  function renderPermissionBlocker(){
    const blocked = macAccessibilityBlocked();
    const missing = macAccessibilityMissing();
    const app = $('#app');
    const blocker = $('#permissionBlocker');
    const noDevicePermission = $('#noDevicePermission');
    if(app) app.classList.toggle('permission-blocked', blocked);
    if(blocker){
      blocker.hidden = !blocked;
      blocker.setAttribute('aria-hidden', blocked ? 'false' : 'true');
    }
    if(noDevicePermission){
      const showNoDevicePermission = missing && !hasConnectedDevice();
      noDevicePermission.hidden = !showNoDevicePermission;
      noDevicePermission.setAttribute('aria-hidden', showNoDevicePermission ? 'false' : 'true');
    }
  }
  function deviceBatteryHtml(value,charging){
    const level=batteryBars(value);
    const percent=batteryPercent(value);
    const label=percent===null ? `battery level ${level} of 5` : `battery ${percent} percent`;
    return `<span class="device-battery-readout" aria-label="${charging?'Charging, ':''}${label}"><span class="battery-meter device-battery level-${level}${charging?' charging':''}" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i></span></span>`;
  }
  function setDeviceStatus(mode){
    const status=$('#deviceStatus');
    if(status){
      const label = mode==='connected'
        ? (macAccessibilityBlocked() ? 'Input device connected; macOS Accessibility permission required' : 'Input device connected')
        : mode==='unresponsive' ? 'Input device unresponsive; confirming connection'
        : mode==='searching' ? 'Searching for input devices' : 'Input device offline';
      status.setAttribute('aria-label',label);
      status.dataset.health=mode;
    }
  }
  // Transport state stays stable while health adds a confirming intermediate.
  function applyStatus(s){
    s = s || {};
    const nextDesktopPlatform=String(s.desktop_platform || '');
    const nextPermissions=normalizePermissions(s.permissions);
    const nextConnectedDevices=normalizeDevices(s);
    const nextAvailableDevices=normalizeAvailableDevices(s);
    const sourceHealthPresentation=(Array.isArray(s.sources) ? s.sources : []).map(source=>({
      id:String(source.id || ''),
      generation:Number(source.generation)||0,
      lifecycle:String(source.lifecycle || ''),
      health:String(source.health || ''),
    }));
    const deviceHealthPresentation=(Array.isArray(s.devices) ? s.devices : []).map(device=>({
      id:String(device.id || ''),
      generation:Number(device.generation)||0,
      lifecycle:String(device.lifecycle || ''),
      health:String(device.health || ''),
    }));
    const healthPresentation={
      sources:sourceHealthPresentation,
      devices:deviceHealthPresentation,
    };
    const healthPresentationSignature=JSON.stringify(healthPresentation);
    const statusSignature=JSON.stringify({
      connected:!!s.connected,
      running:!!s.running,
      profile:String(s.profile || ''),
      error:String(s.error || ''),
      layout_id:String(s.layout_id || ''),
      desktop_platform:nextDesktopPlatform,
      desktop_capabilities:Array.isArray(s.desktop_capabilities) ? s.desktop_capabilities : [],
      permissions:nextPermissions,
      connected_devices:nextConnectedDevices,
      available_devices:nextAvailableDevices,
      health:healthPresentation,
    });
    if(statusSignature===lastAppliedStatusSignature) return;
    DESKTOP_PLATFORM = nextDesktopPlatform;
    applyShellPlatform();
    PERMISSIONS = nextPermissions;
    CONNECTED_DEVICES = nextConnectedDevices;
    AVAILABLE_DEVICES = nextAvailableDevices;
    const devicePresentationSignature=JSON.stringify({
      connected:CONNECTED_DEVICES,
      available:AVAILABLE_DEVICES,
    });
    const devicePresentationChanged=
      devicePresentationSignature!==applyStatus.devicePresentationSignature;
    const healthPresentationChanged=
      healthPresentationSignature!==applyStatus.healthPresentationSignature;
    const choices=deviceChoices();
    if(VIEW_DEVICE_ID && choices.length && !choices.some(device=>device.id===VIEW_DEVICE_ID)){
      VIEW_DEVICE_ID=null;
    }
    if(!VIEW_DEVICE_ID){
      const active=CONNECTED_DEVICES[0] || choices[0] || null;
      if(active) VIEW_DEVICE_ID=active.id;
    }
    renderDeviceAvailability();
    const viewDevice=currentDeviceChoice();
    let nextLayoutId = viewDevice && DEVICE_LAYOUTS[viewDevice.layout_id]
      ? viewDevice.layout_id
      : (DEVICE_LAYOUTS[s.layout_id] ? s.layout_id : null);
    const layoutChanged = nextLayoutId ? applyLayout(nextLayoutId) : false;
    if(devicePresentationChanged) renderDevicePicker();
    setDeviceStatus(currentDeviceStatusMode(!!s.running));
    if(healthPresentationChanged){
      applyStatus.healthPresentationRevision=
        (applyStatus.healthPresentationRevision || 0) + 1;
    }
    if(healthPresentationChanged || devicePresentationChanged){
      acknowledgeSourceHealth(s,applyStatus.healthPresentationRevision || 0);
    }
    if(layoutChanged && DETAILS[editTarget]){
      EDIT = editForTrigger(effectiveRaw(selected), selectedTrigger);
      resetHapticEdit();
      renderAll();
    } else if(layoutChanged){
      renderView();
    }
    applyStatus.devicePresentationSignature=devicePresentationSignature;
    applyStatus.healthPresentationSignature=healthPresentationSignature;
    lastAppliedStatusSignature=statusSignature;
  }

  // ---- render: profile list + match editor ----
  function renderProfiles(){
    const list=$('#profileList'); list.innerHTML='';
    const bases = order.filter(n=>DETAILS[n] && isBaseLayer(n));
    const seen = new Set();
    const draw=(n,idx,kind)=>{
      const d=DETAILS[n]||{bindings:{}};
      const ocount = Object.keys(d.bindings||{}).length;
      const isBase = kind==='base';
      const sub = isBase ? 'BASE LAYER' : appScope(d);
      const collapsed = isBase && !!collapsedBases[n];
      const tag = isBase ? '<span class="profile-tag base"><b>BASE</b><small>LAYER</small></span>'
                         : `<span class="profile-tag ovr"><b>${ocount}</b><small>OVR</small></span>`;
      const b=document.createElement('button');
      b.className='profile profile-'+kind+(n===editTarget?' active':'')+(n===DEFAULT_KEY?' is-default':'')+(collapsed?' collapsed':'');
      if(isBase) b.setAttribute('aria-expanded', collapsed?'false':'true');
      b.innerHTML=`<span class="profile-no">${idx ? String(idx).padStart(2,'0') : ''}</span>`
        +`<span><span class="profile-name">${esc(layerDisplay(n))}</span><span class="profile-process">${esc(sub)}</span></span>`
        +tag;
      b.addEventListener('click',e=>{
        if(isBase && e.target.closest('.profile-tag')){
          collapsedBases[n]=!collapsedBases[n];
          renderProfiles();
          return;
        }
        creating=false; loadTarget(n); toast('EDITING '+layerDisplay(n));
      });
      list.appendChild(b);
    };
    bases.forEach(base=>{
      if(seen.has(base)) return;
      seen.add(base);
      const baseIndex = bases.indexOf(base) + 1;
      draw(base, baseIndex, 'base');
      if(collapsedBases[base]) return;
      order.filter(n=>baseOf(n)===base && n!==base).forEach(child=>{
        seen.add(child);
        draw(child, '', 'override');
      });
    });
    order.filter(n=>!seen.has(n)).forEach(n=>{
      draw(n, isOverrideLayer(n)?'':bases.length+1, isOverrideLayer(n)?'override':'base');
    });
    $('#profileCount').textContent=String(bases.length).padStart(2,'0');
  }

  function fillProcFromExe(inputId){
    bridge.pickExe(stem=>{ if(!stem) return; const inp=document.getElementById(inputId); if(!inp) return;
      const cur=inp.value.split(',').map(s=>s.trim()).filter(Boolean);
      if(!cur.includes(stem)) cur.push(stem); inp.value=cur.join(', '); });
  }
  function appPickerLabel(){ return isMacDesktop() ? 'BROWSE APP…' : 'BROWSE .EXE…'; }
  function appProcessPlaceholder(){ return isMacDesktop() ? 'e.g. safari' : 'e.g. notepad'; }
  function renderMatchEditor(){
    const box=$('#matchEditor'); if(!box) return;
    const pickerLabel = appPickerLabel();
    const processPlaceholder = appProcessPlaceholder();
    if(creating){
      const isAppOverride = creating==='override';
      const base = baseOf(editTarget);
      box.innerHTML =
        `<div class="me-title">${isAppOverride?'NEW OVERRIDE':'NEW PROFILE'}</div>
         <div class="me-row"><label>NAME</label><input id="npName" placeholder="e.g. notepad" autocomplete="off"></div>
         ${isAppOverride?`<div class="me-row"><label>PROCESS</label><input id="npProc" placeholder="${processPlaceholder}" autocomplete="off"></div><div class="me-browserow"><button class="me-btn ghost" id="npBrowse">${pickerLabel}</button></div>`:''}
         <div class="me-actions"><button class="me-btn" id="npCancel">CANCEL</button><button class="me-btn go" id="npCreate">CREATE</button></div>`;
      if(isAppOverride) $('#npBrowse').addEventListener('click',()=>fillProcFromExe('npProc'));
      $('#npCreate').addEventListener('click',()=>{
        const name=($('#npName').value||'').trim().toLowerCase().replace(/[^a-z0-9_]/g,'_');
        if(!name) return toast('NAME REQUIRED');
        if(isAppOverride){
          const proc=($('#npProc').value||'').split(',').map(s=>s.trim()).filter(Boolean);
          if(!proc.length) return toast('PROCESS REQUIRED');
          profileCall('profile.create-override',{base, name, match:{process:proc, process_icase:true}}, ()=>{ creating=false; editTarget=base+'::'+name; toast('OVERRIDE CREATED'); });
        } else {
          profileCall('profile.create-base',{name}, ()=>{ creating=false; editTarget=name; toast('PROFILE CREATED'); });
        }
      });
      $('#npCancel').addEventListener('click',()=>{ creating=false; renderMatchEditor(); });
      return;
    }
    if(isBaseLayer(editTarget)){
      box.innerHTML =
        `<div class="me-title">BASE PROFILE</div>
         <div class="me-row"><label>NAME</label><input id="bpName" value="${esc(layerDisplay(editTarget))}" autocomplete="off"></div>
         <div class="me-actions"><button class="me-btn go" id="bpSave">SAVE PROFILE</button></div>`;
      $('#bpSave').addEventListener('click',()=>{
        const name=($('#bpName').value||'').trim();
        if(!name) return toast('NAME REQUIRED');
        profileCall('profile.set-display-name',{profile:editTarget, display_name:name}, ()=>toast('PROFILE SAVED'));
      });
      return;
    }
    const d=DETAILS[editTarget]||{}; const m=d.match||{process:[],title_regex:''};
    box.innerHTML =
      `<div class="me-title">APP MATCH · ${layerDisplay(editTarget)}</div>
       <div class="me-row"><label>PROCESS</label><input id="meProc" value="${(m.process||[]).join(', ')}" placeholder="e.g. code" autocomplete="off"></div>
       <div class="me-browserow"><button class="me-btn ghost" id="meBrowse">${pickerLabel}</button></div>
       <div class="me-row"><label>TITLE</label><input id="meTitle" value="${m.title_regex||''}" placeholder="optional regex" autocomplete="off"></div>
       <div class="me-actions"><button class="me-btn danger" id="meDelete">DELETE</button><button class="me-btn go" id="meSave">SAVE MATCH</button></div>`;
    $('#meBrowse').addEventListener('click',()=>fillProcFromExe('meProc'));
    $('#meSave').addEventListener('click',()=>{
      const proc=($('#meProc').value||'').split(',').map(s=>s.trim()).filter(Boolean);
      const title=($('#meTitle').value||'').trim();
      if(!proc.length && !title) return toast('MATCH REQUIRED');
      const match={process:proc, process_icase:true}; if(title) match.title_regex=title;
      profileCall('profile.set-match',{profile:editTarget, match}, ()=>toast('MATCH SAVED'));
    });
    $('#meDelete').addEventListener('click',()=>{
      const t=editTarget;
      profileCall('profile.delete',{name:t}, ()=>{ editTarget=DEFAULT_KEY; toast('PROFILE DELETED'); });
    });
  }

  // ---- render: model / hotspots ----
  function renderView(){
    const activeImages=currentLayout().images;
    const viewIds=Object.keys(activeImages);
    const viewControl=$('.view-control');
    if(viewControl && viewControl.dataset.layout!==currentLayoutId){
      viewControl.innerHTML='';
      viewIds.forEach(viewId=>{
        const button=document.createElement('button');
        button.className='view-btn';
        button.dataset.view=viewId;
        const image=document.createElement('img');
        image.className='view-thumb';
        image.alt='';
        button.appendChild(image);
        button.addEventListener('click',()=>selectView(viewId));
        viewControl.appendChild(button);
      });
      viewControl.dataset.layout=currentLayoutId;
    }
    if(viewControl) viewControl.hidden=viewIds.length<=1;
    $$('.view-btn').forEach(b=>{
      const supported=!!activeImages[b.dataset.view];
      b.hidden=!supported;
      b.classList.toggle('active',supported && b.dataset.view===view);
      if(supported) b.setAttribute('aria-label',currentLayout().viewLabels?.[b.dataset.view] || `${b.dataset.view.toUpperCase()} view`);
    });
    renderWorkspaceDeviceTitle();
    $$('.view-btn').forEach(b=>{
      const img=b.querySelector('img');
      if(img && activeImages[b.dataset.view]) img.src=activeImages[b.dataset.view];
    });
    $('#modelImage').src=activeImages[view]; $('#modelWrap').className=`view-${view} layout-${currentLayoutId}`;
    $('#modelWrap').style.setProperty('--zoom',zoom);
    renderHotspots();
  }
  function renderHotspots(){
    const root=$('#hotspots'); root.innerHTML='';
    const layout=hotspotLayout[view]||{};
    Object.entries(layout).forEach(([id,pos])=>{ const d=buttonMap[id]; if(!d) return;
      const b=document.createElement('button');
      b.className='hotspot hotspot-'+id.toLowerCase()+(selected===id?' selected':'')+(isOverride(id)?' ovr':'');
      b.style.left=`calc(${pos[0]}% - 18px)`; b.style.top=`calc(${pos[1]}% - 18px)`;
      b.textContent=d.num;
      b.setAttribute('aria-label',d.name);
      b.addEventListener('click',e=>{ e.stopPropagation(); selectButton(id); });
      root.appendChild(b);
    });
  }

  // ---- render: inspector (the editor) ----
  function renderCallout(){
    const d=buttonMap[selected];
    const ov=$('#overrideState'); if(ov) ov.textContent = bindStateOf(selected)+' · '+d.name;
  }
  function assignmentDisplayRaw(){
    if(buttonMap[selected] && buttonMap[selected].fixed) return null;
    const raw = effectiveRaw(selected);
    const composed = composedBindingForEdit();
    if(composed && !sameBinding(composed, raw===undefined?null:raw)) return composed;
    return raw;
  }
  function renderAssignmentRows(){
    const row=$('#assignmentRows'); if(!row) return;
    row.innerHTML='';
    const raw=assignmentDisplayRaw();
    const pttExclusive=isPushToTalkAction(raw);
    TRIGGERS.forEach(t=>{
      const action=actionForTrigger(raw,t.id);
      const locked=pttExclusive && t.id!=='press';
      const b=document.createElement('button');
      b.type='button';
      b.className='assignment-row'+(selectedTrigger===t.id?' active':'')+(action?' bound':'')+(locked?' locked':'');
      b.disabled=locked;
      b.innerHTML='<span class="asg-dot"></span><span class="asg-trigger">'+t.name+'</span>';
      b.addEventListener('click',()=>{
        if(locked) return;
        const pending=composedBindingForEdit();
        selectedTrigger=t.id;
        EDIT=editForTrigger(pending||effectiveRaw(selected), selectedTrigger);
        abandonRec();
        renderInspector();
      });
      row.appendChild(b);
    });
  }
  function mouseAccelValue(raw){
    const value=Number(raw||1);
    return Number.isFinite(value) && value > 0 ? value : 1;
  }
  function setMouseAccelSlider(slider,value,readout,sliderMin,sliderMax){
    const fill=Math.max(0, Math.min(100, ((value-sliderMin)/(sliderMax-sliderMin))*100));
    slider.style.setProperty('--mouse-pct', fill+'%');
    if(readout) readout.textContent=value.toFixed(1)+'x';
  }
  function previewMouseAcceleration(slider){
    const value=mouseAccelValue(slider.value);
    MOUSE_CFG.acceleration=value;
    setMouseAccelSlider(
      slider,
      value,
      $('#mouseAccelValue'),
      Number(slider.min||0.2),
      Number(slider.max||3.0),
    );
    updateActionButtons();
  }
  function commitMouseAcceleration(slider){
    const value=mouseAccelValue(slider.value);
    MOUSE_CFG.acceleration=value;
    if(mouseAccelSaved !== null && Math.abs(value-mouseAccelSaved) < 0.001) return;
    const finish=()=>{
      mouseAccelSaved=value;
      updateActionButtons();
    };
    executeApplicationCommand('settings.set-mouse-acceleration',{value},finish);
  }
  function renderMouseEditor(){
    const box=$('#valueEditor'); if(!box) return;
    const accel=mouseAccelValue(MOUSE_CFG.acceleration);
    const accelText=accel.toFixed(1)+'x';
    const sliderMin=0.2, sliderMax=3.0;
    const sliderPct=Math.max(0, Math.min(100, ((accel-sliderMin)/(sliderMax-sliderMin))*100));
    setOutput('MOUSE');
    box.innerHTML='<div class="stick-panel">'
      +'<div class="stick-axis" aria-hidden="true"><i class="axis-x"></i><i class="axis-y"></i><i class="axis-ring"></i><i class="axis-dot" id="axisDot"></i><span class="axis-label axis-label-x">X</span><span class="axis-label axis-label-y">Y</span></div>'
      +'<div class="stick-tune"><div class="mouse-readout"><span>SENSITIVITY</span><strong id="mouseAccelValue">'+accelText+'</strong></div>'
      +'<input class="mouse-slider" id="mouseAccel" type="range" min="'+sliderMin+'" max="'+sliderMax+'" step="0.1" value="'+accel+'" style="--mouse-pct:'+sliderPct+'%">'
      +'<div class="mouse-scale"><span>PRECISE</span><span>QUICK</span></div></div>'
      +'</div>';
    const slider=$('#mouseAccel');
    if(slider) slider.addEventListener('input',()=>{
      previewMouseAcceleration(slider);
    });
    if(slider) slider.addEventListener('change',()=>commitMouseAcceleration(slider));
    if(slider) slider.addEventListener('pointerup',()=>commitMouseAcceleration(slider));
    applyStickPreview({left:{x:0,y:0,magnitude:0}});
  }
  function applyStickPreview(snapshot){
    const dot=$('#axisDot'); if(!dot) return;
    const stickKey=currentLayout().stickSide || (
      currentLayoutId===joyConRDefinition.family.layout_id ? 'right' : 'left'
    );
    const stick=(snapshot&&snapshot[stickKey])||{x:0,y:0,magnitude:0};
    const clamp=v=>Math.max(-1, Math.min(1, Number(v)||0));
    const x=clamp(stick.x), y=clamp(stick.y);
    dot.style.left=(50 + x * 42)+'%';
    dot.style.top=(50 - y * 42)+'%';
    dot.style.setProperty('--stick-mag', Math.max(0, Math.min(1, Number(stick.magnitude)||0)));
  }
  function pollStickPreview(ts){
    stickPreviewFrame=0;
    stickPreviewTimer=0;
    if(!stickPreviewRunning) return;
    const scheduleNext=()=>{
      if(!stickPreviewRunning) return;
      if(stickPreviewIdle){
        stickPreviewTimer=setTimeout(
          ()=>pollStickPreview(performance.now()),
          STICK_PREVIEW_IDLE_INTERVAL_MS,
        );
      } else {
        stickPreviewFrame=requestAnimationFrame(pollStickPreview);
      }
    };
    const sampleInterval=stickPreviewIdle
      ? STICK_PREVIEW_IDLE_INTERVAL_MS
      : STICK_PREVIEW_ACTIVE_INTERVAL_MS;
    if((!stickPreviewLast || ts-stickPreviewLast>=sampleInterval) && !stickPreviewRequestPending){
      stickPreviewLast=ts;
      if(bridge.getStickState){
        stickPreviewRequestPending=true;
        const requestSerial=++stickPreviewRequestSerial;
        bridge.getStickState(j=>{
          if(requestSerial!==stickPreviewRequestSerial) return;
          stickPreviewRequestPending=false;
          if(!stickPreviewRunning) return;
          let snapshot={};
          try{ snapshot=JSON.parse(j); applyStickPreview(snapshot); }catch(e){ scheduleNext(); return; }
          const magnitude=Math.max(
            Number(snapshot.left&&snapshot.left.magnitude)||0,
            Number(snapshot.right&&snapshot.right.magnitude)||0,
          );
          if(magnitude<=STICK_PREVIEW_IDLE_MAGNITUDE){
            stickPreviewIdleSamples+=1;
            stickPreviewIdle=stickPreviewIdleSamples>=STICK_PREVIEW_IDLE_SAMPLE_COUNT;
          } else {
            stickPreviewIdleSamples=0;
            stickPreviewIdle=false;
          }
          scheduleNext();
        });
        return;
      }
    }
    scheduleNext();
  }
  function startStickPreview(){
    if(!APP_VISIBLE) return;
    if(!stickPreviewRunning){
      stickPreviewIdleSamples=0;
      stickPreviewIdle=false;
    }
    stickPreviewRunning=true;
    if(!stickPreviewFrame && !stickPreviewTimer) stickPreviewFrame=requestAnimationFrame(pollStickPreview);
  }
  function stopStickPreview(){
    stickPreviewRunning=false;
    stickPreviewLast=0;
    stickPreviewIdleSamples=0;
    stickPreviewIdle=false;
    stickPreviewRequestPending=false;
    stickPreviewRequestSerial+=1;
    if(stickPreviewFrame){ cancelAnimationFrame(stickPreviewFrame); stickPreviewFrame=0; }
    if(stickPreviewTimer){ clearTimeout(stickPreviewTimer); stickPreviewTimer=0; }
  }
  function setAppVisible(visible){
    APP_VISIBLE=!!visible;
    if(!APP_VISIBLE){
      setNoDeviceWaitRunning(false);
      setStatusPolling(false);
      stopStickPreview();
      setDevicePickerOpen(false);
      return;
    }
    renderDeviceAvailability();
    pullDeviceStatus();
    requestFit();
    if(buttonMap[selected] && buttonMap[selected].fixed) startStickPreview();
  }
  window.setJoyTypeVisible = setAppVisible;
  document.addEventListener('visibilitychange',()=>setAppVisible(document.visibilityState!=='hidden'));
  function renderInspector(){
    const d=buttonMap[selected]; if(!d) return;
    const inspector=document.querySelector('.inspector');
    if(inspector) inspector.classList.toggle('stick-inspector', !!d.fixed);
    const stateSection=$('#stateSection');
    const tuneLayout=inspectorTab==='tune' && !d.fixed;
    if(stateSection) stateSection.classList.toggle('tune-state', tuneLayout);
    if(inspector) inspector.classList.toggle('tune-inspector', tuneLayout);
    const selectedTitle=document.querySelector('#selectedSection .section-title span');
    if(selectedTitle) selectedTitle.textContent=d.fixed?'STICK':'BUTTON';
    $('#inspectNo').textContent=d.num;
    $('#inspectName').textContent=d.name;
    $('#inspectGroup').textContent=buttonZone(d);
    const bs=bindStateOf(selected); const bsEl=$('#bindState'); bsEl.textContent=bs;
    bsEl.className='selected-word state-'+bs.toLowerCase();

    if(d.fixed){
      hideInspectorTabs();
      hideStateTunePanel();
      $('#actionGrid').innerHTML='';
      $('#assignmentSection').style.display='none';
      $('#modeSection').style.display='none';
      $('#behaviorSection').style.display='none';
      $('#actionsSection').style.display='';
      $('#commandSection').style.display='';
      $('#commandSection').className='inspector-section command-section command-mode-mouse';
      $('#valueLabel').textContent='POINTER CONTROL';
      renderMouseEditor();
      startStickPreview();
      updateActionButtons();
      return;
    }
    stopStickPreview();
    renderInspectorTabs();
    if(isPushToTalkAction(effectiveRaw(selected))) selectedTrigger='press';
    $('#actionsSection').style.display='';
    setOutput(editLabel(EDIT));

    if(inspectorTab==='tune') renderTuneEditor();
    else renderActionEditor();
    updateActionButtons();
  }

  function renderInspectorTabs(){
    const inspector=document.querySelector('.inspector'); if(!inspector) return;
    let tabs=$('#inspectorTabs');
    if(!tabs){
      tabs=document.createElement('div');
      tabs.id='inspectorTabs';
      tabs.className='inspector-tabs';
      inspector.insertBefore(tabs,$('#commandSection'));
    }
    tabs.style.display='';
    tabs.innerHTML='';
    [['action','ACTION'],['tune','TUNE']].forEach(([id,label])=>{
      const b=document.createElement('button');
      b.type='button';
      b.className='inspector-tab'+(inspectorTab===id?' active':'');
      b.textContent=label;
      b.addEventListener('click',()=>{
        if(inspectorTab===id) return;
        inspectorTab=id;
        abandonRec();
        renderInspector();
      });
      tabs.appendChild(b);
    });
  }
  function hideInspectorTabs(){
    const tabs=$('#inspectorTabs');
    if(tabs) tabs.style.display='none';
  }
  function stateTunePanel(){
    const stateSection=$('#stateSection'); if(!stateSection) return null;
    let panel=$('#stateTunePanel');
    if(!panel){
      panel=document.createElement('div');
      panel.id='stateTunePanel';
      panel.className='state-block state-tune-panel';
      stateSection.appendChild(panel);
    }
    return panel;
  }
  function hideStateTunePanel(){
    const panel=$('#stateTunePanel');
    if(panel) panel.style.display='none';
  }
  function setSectionTitle(id,label){
    const el=document.querySelector(id+' .section-title span');
    if(el) el.textContent=label;
  }
  function renderActionEditor(){
    hideStateTunePanel();
    setSectionTitle('#assignmentSection','TRIGGERS');
    setSectionTitle('#modeSection','MODE');
    $('#assignmentSection').style.display='';
    $('#modeSection').style.display='';
    $('#behaviorSection').style.display='none';
    $('#commandSection').style.display='';
    const behaviorBox=$('#behaviorEditor'); if(behaviorBox) behaviorBox.innerHTML='';
    const grid=$('#actionGrid'); grid.innerHTML='';
    ACTION_TYPES.forEach(t=>{ const b=document.createElement('button');
      b.className='type-key'+(EDIT.type===t.id?' active':'');
      b.innerHTML='<span class="mode-icon">'+modeIcon(t.id)+'</span><span class="mode-name">'+t.name+'</span>';
      b.addEventListener('click',()=>{ setType(t.id); }); grid.appendChild(b);
    });
    renderAssignmentRows();
    renderValueEditor();
  }

  function renderTuneEditor(){
    abandonRec();
    setSectionTitle('#assignmentSection','TRIGGERS');
    setSectionTitle('#modeSection','MODE');
    $('#assignmentSection').style.display='none';
    $('#modeSection').style.display='none';
    $('#behaviorSection').style.display='none';
    $('#commandSection').style.display='none';
    $('#assignmentRows').innerHTML='';
    $('#actionGrid').innerHTML='';
    const behaviorBox=$('#behaviorEditor'); if(behaviorBox) behaviorBox.innerHTML='';
    setOutput('TUNE');
    const panel=stateTunePanel(); if(!panel) return;
    panel.style.display='';
    const strength=normalizeStrength(HAPTIC_EDIT.strength);
    const hapticSupported=currentDeviceSupportsHaptics();
    const hapticGroup=hapticSupported
      ? '<div class="tune-group tune-haptic-group"><div class="tune-group-title">HAPTIC</div>'
        +'<div class="tune-group-body tune-haptic-body">'
        +'<button class="tune-row tune-feedback haptic-click" id="hapticClick" type="button">'
        +'<span class="tune-label">FEEDBACK</span><span class="tune-segment-switch"><span class="tune-option'+(HAPTIC_EDIT.clickEnabled?'':' active')+'">OFF</span><span class="tune-option'+(HAPTIC_EDIT.clickEnabled?' active':'')+'">ON</span></span></button>'
        +'<div class="tune-row tune-strength"><span class="tune-label">LEVEL</span><div class="strength-strip" id="hapticStrength"></div></div></div></div>'
      : '';
    panel.innerHTML='<div class="tune-panel tune-parameter-panel">'
      +hapticGroup
      +'<div class="tune-group tune-gesture-group"><div class="tune-group-title">GESTURE</div><div class="tune-group-body tune-gesture-body"><div class="tune-timing-editor" id="tuneTimingEditor"></div></div></div>'
      +'</div>';
    if(hapticSupported){
      $('#hapticClick').addEventListener('click',()=>{
        HAPTIC_EDIT.clickEnabled=!HAPTIC_EDIT.clickEnabled;
        renderTuneEditor();
        updateActionButtons();
      });
    }
    const strip=$('#hapticStrength');
    if(strip) [['light','LIGHT'],['medium','MED'],['strong','STRONG']].forEach(([id,label])=>{
      const b=document.createElement('button');
      b.type='button';
      b.className='strength-key'+(strength===id?' active':'');
      b.textContent=label;
      b.addEventListener('click',()=>{
        HAPTIC_EDIT.strength=id;
        renderTuneEditor();
        updateActionButtons();
      });
      strip.appendChild(b);
    });
    renderBehaviorEditor('#tuneTimingEditor');
  }

  function chip(label, active, on){ const b=document.createElement('button');
    b.className='val-chip'+(active?' active':''); b.textContent=label; b.addEventListener('click',on); return b; }
  function commandStage(kind){
    const stage=document.createElement('div');
    stage.className='command-stage '+kind+'-stage';
    return stage;
  }
  function renderValueEditor(){
    const box=$('#valueEditor'), prompt=$('#commandPrompt');
    box.innerHTML='';
    const t=EDIT.type;
    const commandSection=$('#commandSection');
    if(commandSection) commandSection.className='inspector-section command-section command-mode-'+t+' command-action-only';
    const behaviorSection=$('#behaviorSection');
    if(behaviorSection) behaviorSection.style.display='none';
    $('#valueLabel').textContent='COMMAND';
    setOutput(recording ? 'WAITING' : editLabel(EDIT));
    if(prompt) prompt.textContent=recording?'PRESS KEY':' >_'.trim();

    if(t==='keyboard'){
      renderKeyboardEditor(box);
    } else if(t==='dictation'){
      renderDictationEditor(box);
    } else if(t==='window'){
      renderWindowEditor(box);
    }
  }
  function renderKeyboardEditor(box){
    const stage=commandStage('keyboard');
    const panel=document.createElement('div'); panel.className='command-options action-stack keyboard-command-panel';
    const copy=document.createElement('span'); copy.className='action-card-copy';
    copy.innerHTML='<strong>'+(recording?'WAITING':keyText(EDIT.keys,'NO KEYS'))+'</strong>'
      +'<em>'+(recording?'PRESS KEYS / CLICK REC TO CANCEL':'CUSTOM KEYS')+'</em>';
    const rec=document.createElement('button'); rec.type='button'; rec.className='action-record-btn'+(recording?' recording':''); rec.id='recBtn';
    rec.innerHTML='<span>'+(recording?'REC':'REC')+'</span>';
    rec.addEventListener('click',()=>{ if(recording) cancelRec(); else startRec(keys=>{EDIT.keys=keys;renderValueEditor();preview();}); });
    panel.appendChild(copy); panel.appendChild(rec);
    stage.appendChild(panel); box.appendChild(stage);
  }
  function renderDictationEditor(box){
    const stage=commandStage('dictation');
    const list=document.createElement('div'); list.className='dictation-command-list command-options action-card-list';
    [['hold','PUSH TO TALK'],['toggle','TOGGLE']].forEach(([m,lbl])=>{
      const keys=VOICE_HK[m]||[];
      const shortcutNote=isMacDesktop()
        ? (m==='toggle' ? 'TYPELESS DEFAULT' : 'CUSTOM SHORTCUT')
        : '';
      const row=document.createElement('div'); row.className='dictation-command action-card'+(((EDIT.voice||'hold')===m)?' active':' muted');
      row.tabIndex=0; row.setAttribute('role','button');
      row.innerHTML='<span class="action-card-copy"><strong>'+lbl+'</strong><em>'+keyText(keys,'NO HOTKEY')+(shortcutNote?' · '+shortcutNote:'')+'</em></span>';
      const isRecording=recording && (EDIT.voice||'hold')===m;
      const set=document.createElement('button'); set.type='button'; set.className='action-record-btn'+(isRecording?' recording':''); set.textContent='REC';
      set.addEventListener('click',e=>{ e.stopPropagation(); if(isRecording){ cancelRec(); return; } EDIT.voice=m; startRec(ks=>{
        executeApplicationCommand('settings.set-voice-hotkey',{mode:m,keys:ks},()=>{
          renderValueEditor(); preview(); toast(lbl+' HOTKEY SET');
        });
      }); });
      bindPseudoButton(row,()=>{ EDIT.voice=m; if(m==='hold') selectedTrigger='press'; renderInspector(); preview(); });
      row.appendChild(set); list.appendChild(row);
    });
    stage.appendChild(list); box.appendChild(stage);
  }
  function renderWindowEditor(box){
    const stage=commandStage('window');
    const list=document.createElement('div'); list.className='window-command-list command-options action-card-list';
    [['forward','WINDOW FORWARD'],['reverse','WINDOW REVERSE']].forEach(([dir,lbl])=>{
      const row=document.createElement('button');
      row.className='window-command action-card'+(((EDIT.direction||'forward')===dir)?' active':' muted');
      row.innerHTML='<span class="action-card-copy"><strong>'+lbl+'</strong></span>';
      row.addEventListener('click',()=>{ EDIT.direction=dir; renderValueEditor(); preview(); });
      list.appendChild(row);
    });
    stage.appendChild(list); box.appendChild(stage);
  }
  function renderBehaviorEditor(target){
    const box=target ? (typeof target==='string' ? $(target) : target) : $('#behaviorEditor'); if(!box) return;
    const summary=$('#behaviorSummaryValue');
    if(EDIT.doubleMs == null) EDIT.doubleMs = DEFAULT_DOUBLE_MS;
    if(EDIT.holdMs == null) EDIT.holdMs = DEFAULT_HOLD_MS;
    const holdTimingEnabled=true;
    const holdDisabled='';
    const holdClass='';
    if(summary) summary.textContent = 'GESTURE';
    box.innerHTML='';
    box.innerHTML='<div class="gesture-timing">'
      +'<label class="gesture-cell gesture-double"><span>2x TAP</span><input class="timing-input" id="doubleMs" type="number" min="80" max="900" step="10" value="'+Number(EDIT.doubleMs||DEFAULT_DOUBLE_MS)+'"><b class="unit">MS</b></label>'
      +'<label class="gesture-cell gesture-hold'+holdClass+'"><span>HOLD</span><input class="timing-input hold-input" id="holdMs" type="number" min="100" max="2000" step="50" value="'+Number(EDIT.holdMs||DEFAULT_HOLD_MS)+'"'+holdDisabled+'><b class="unit">MS</b></label>'
      +'<div class="gesture-cell gesture-release'+holdClass+'"><span>HOLD FIRE</span><button class="timing-switch'+(EDIT.holdOnRelease?' on-release':'')+'" id="holdRelease" type="button" aria-label="Hold fire timing"'+holdDisabled+'>'
      +'<span class="timing-option at-threshold">NOW</span><span class="timing-option on-release-option">RELEASE</span></button></div>'
      +'</div>';
    $('#doubleMs').addEventListener('input',()=>{ EDIT.doubleMs=Number($('#doubleMs').value||DEFAULT_DOUBLE_MS); preview(); });
    $('#holdMs').addEventListener('input',()=>{ EDIT.holdMs=Number($('#holdMs').value||DEFAULT_HOLD_MS); preview(); });
    $('#holdRelease').addEventListener('click',()=>{ EDIT.holdOnRelease=!EDIT.holdOnRelease; renderBehaviorEditor(target); preview(); });
  }
  function setOutput(val){
    const cv=$('#commandValue'); if(cv) cv.textContent=val || '-';
  }
  function preview(){ setOutput(editLabel(EDIT)); renderAssignmentRows(); updateActionButtons(); }
  function composedBindingForEdit(){
    const action=editToAction(EDIT);
    if(isPushToTalkAction(action)) return {voice:true};
    if(EDIT.type==='dictation' && EDIT.voice==='hold') return {voice:true};
    const next=splitBinding(effectiveRaw(selected));
    applyTuneTimingToBinding(next);
    if(!action) return bindingToRaw(next);
    if(selectedTrigger==='hold'){
      next.hold={after_ms:Number(EDIT.holdMs||DEFAULT_HOLD_MS), on_release:!!EDIT.holdOnRelease, action};
    } else {
      next[selectedTrigger]=action;
    }
    return bindingToRaw(next);
  }
  // CLEAR semantics + APPLY lights only when the edit differs from what's applied
  function updateActionButtons(){
    const d=buttonMap[selected]; if(!d) return;
    const clr=$('#clearButton'), ap=$('#applyButton'), rv=$('#revertButton');
    if(rv) rv.disabled=false;
    if(d.fixed){
      const atDefault=Math.abs(Number(MOUSE_CFG.acceleration||1)-1) < 0.001;
      clr.textContent='RESET';
      clr.disabled=atDefault;
      clr.setAttribute('aria-label','Restore pointer acceleration to 1.0x');
      if(rv){ rv.disabled=true; rv.setAttribute('aria-label','Pointer changes are applied live'); }
      ap.disabled=true;
      ap.textContent='SAVED';
      ap.className='action-btn apply saved';
      ap.style.removeProperty('background-color');
      ap.style.removeProperty('border-color');
      ap.style.removeProperty('color');
      return;
    }
    if(rv) rv.setAttribute('aria-label','Revert unsaved edits');
    if(inspectorTab==='tune'){
      clr.textContent='RESET';
      clr.disabled=false;
      clr.setAttribute('aria-label','Restore haptic click and gesture timing defaults');
    } else if(isBaseLayer(editTarget)){ clr.textContent='UNBIND'; clr.disabled = ownRaw(editTarget,selected)===undefined; clr.setAttribute('aria-label','Remove this base binding (button does nothing)'); }
    else if(isOverride(selected)){ clr.textContent='RESET'; clr.disabled=false; clr.setAttribute('aria-label','Remove this override; inherit from base'); }
    else { clr.textContent='RESET'; clr.disabled=true; clr.setAttribute('aria-label','Inherited from base - nothing to reset'); }
    const dirty = actionDirty() || hapticsDirty();
    ap.disabled=!dirty;
    ap.textContent=dirty?'APPLY':'SAVED';
    ap.classList.toggle('saved',!dirty);
    ap.classList.toggle('dirty',dirty);
    ap.style.removeProperty('background-color');
    ap.style.removeProperty('border-color');
    ap.style.removeProperty('color');
  }
  function startRec(cb){
    recCb=cb; recording=true; hostCaptureActive=false;
    renderValueEditor(); toast('PRESS A KEY / CHORD · CLICK REC TO CANCEL');
    if(!window.bridge || !bridge.startHostKeyCapture){
      recording=false; recCb=null; renderValueEditor();
      toast('KEY CAPTURE REQUIRES THE JOYTYPE HOST');
      return;
    }
    bridge.startHostKeyCapture(res=>{
      let r={}; try{ r=JSON.parse(res||'{}'); }catch(e){}
      if(!recording){
        if(r.ok && bridge.cancelHostKeyCapture) bridge.cancelHostKeyCapture(()=>{});
        return;
      }
      if(r.ok && r.active){
        hostCaptureActive=true;
        if(r.platform==='darwin' && r.fn_globe==='best_effort'){
          toast('FN/GLOBE MAY BE UNAVAILABLE ON THIS KEYBOARD');
        }
        return;
      }
      recording=false; recCb=null; hostCaptureActive=false; renderValueEditor();
      toast((r&&r.message)||'KEY CAPTURE IS UNAVAILABLE');
    });
  }
  function cancelRec(){
    if(!recording && !hostCaptureActive) return;
    recording=false; recCb=null; hostCaptureActive=false;
    if(window.bridge && bridge.cancelHostKeyCapture) bridge.cancelHostKeyCapture(()=>{});
    renderValueEditor(); toast('CAPTURE CANCELLED');
  }
  function abandonRec(){
    if(!recording && !hostCaptureActive) return;
    recording=false; recCb=null; hostCaptureActive=false;
    if(window.bridge && bridge.cancelHostKeyCapture) bridge.cancelHostKeyCapture(()=>{});
  }
  function setType(id){
    const timing={doubleMs:Number(EDIT.doubleMs||DEFAULT_DOUBLE_MS), holdMs:Number(EDIT.holdMs||DEFAULT_HOLD_MS), holdOnRelease:!!EDIT.holdOnRelease};
    EDIT={type:id};
    if(id==='keyboard') EDIT.keys=[];
    if(id==='dictation'){ EDIT.voice='hold'; selectedTrigger='press'; }
    if(id==='window') EDIT.direction='forward';
    Object.assign(EDIT,timing);
    abandonRec();
    renderInspector();
  }

  function selectButton(btn){ const d=buttonMap[btn]; if(!d) return;
    selected=btn; abandonRec();
    if(!hotspotLayout[view] || !hotspotLayout[view][btn]){ if(!d.fixed){ view=d.view||'3d'; } }
    EDIT = editForTrigger(effectiveRaw(btn), selectedTrigger);
    resetHapticEdit();
    renderView(); renderCallout(); renderInspector();
  }

  function firstButtonForView(targetView){
    const entries=Object.entries(buttonMap)
      .filter(([,button])=>(button.view||'3d')===targetView)
      .sort(([,left],[,right])=>Number(left.num)-Number(right.num));
    return entries.length ? entries[0][0] : null;
  }
  function selectView(targetView){
    if(!currentLayout().images[targetView]) return;
    view=targetView; zoom=1;
    const firstButton=firstButtonForView(view);
    if(firstButton) selectButton(firstButton);
    else renderView();
    toast('VIEW · '+view.toUpperCase());
  }

  function renderAll(){ renderHeaderProfile(); renderProfiles(); renderMatchEditor(); renderView(); renderCallout(); renderInspector(); }

  // ---- data loading ----
  function loadTarget(name){ editTarget=name; selected=selected||defaultButtonForLayout();
    if(!buttonMap[selected]) selected=defaultButtonForLayout();
    EDIT = editForTrigger(effectiveRaw(selected), selectedTrigger);
    resetHapticEdit();
    renderAll(); }

  function applyApplicationSnapshot(snapshot){
    const candidateRevision=Number(snapshot&&snapshot.revision)||0;
    if(candidateRevision < APPLICATION_REVISION) return false;
    const profile=(snapshot&&snapshot.profile)||{};
    const documents=Array.isArray(profile.documents)?profile.documents:[];
    APPLICATION_REVISION=candidateRevision;
    CONFIGURATION_REVISION=Number(snapshot&&snapshot.configuration_revision)||0;
    DETAILS={};
    documents.forEach(document=>{ if(document&&document.name) DETAILS[document.name]=document; });
    const names=documents.map(document=>document.name);
    DEFAULT_KEY=profile.default || names.find(name=>DETAILS[name]&&DETAILS[name].isDefault) || 'default';
    order=[DEFAULT_KEY, ...names.filter(name=>name!==DEFAULT_KEY)];
    if(!DETAILS[editTarget]) editTarget=DEFAULT_KEY;
    const settings=(snapshot&&snapshot.settings)||{};
    const voice=settings.voice||{};
    VOICE_HK={hold:[].concat(voice.hold||[]),toggle:[].concat(voice.toggle||[])};
    MOUSE_CFG={...(settings.mouse||{})};
    mouseAccelSaved=mouseAccelValue(MOUSE_CFG.acceleration);
    HAPTICS=normalizeHaptics(settings.haptics||{});
    return true;
  }
  function applyPushedApplicationSnapshot(snapshot){
    const previousConfigurationRevision=CONFIGURATION_REVISION;
    if(!applyApplicationSnapshot(snapshot)) return false;
    if(CONFIGURATION_REVISION!==previousConfigurationRevision) loadTarget(editTarget);
    return true;
  }
  function refresh(cb){
    bridge.getApplicationSnapshot(j=>{
      let envelope={}; try{ envelope=JSON.parse(j); }catch(e){}
      applyApplicationSnapshot(envelope.snapshot||{});
      if(cb) cb();
    });
  }
  function executeApplicationCommand(type, payload, onOk){
    if(!bridge.executeApplicationCommand){ toast('ERROR: ApplicationFacade unavailable'); return; }
    const command={contract_version:APPLICATION_FACADE_VERSION,type,expected_configuration_revision:CONFIGURATION_REVISION,...payload};
    bridge.executeApplicationCommand(JSON.stringify(command),res=>{
      let result={}; try{ result=JSON.parse(res); }catch(e){}
      if(result.snapshot) applyApplicationSnapshot(result.snapshot);
      if(!result.ok){
        const error=result.error||{};
        toast('ERROR: '+(error.message||'failed'));
        loadTarget(editTarget);
        return;
      }
      if(onOk) onOk(result);
    });
  }
  function profileCall(type, payload, onOk){
    executeApplicationCommand(type,payload,r=>{
      if(onOk) onOk(r);
      loadTarget(editTarget);
    });
  }

  // ---- apply / clear / revert ----
  function applyEdit(){
    if(buttonMap[selected] && buttonMap[selected].fixed) return;
    const saveAction=actionDirty();
    const saveHaptics=hapticsDirty();
    if(!saveAction && !saveHaptics) return toast('NOTHING TO APPLY');
    const binding=composedBindingForEdit();
    const finish=()=>{ toast('APPLIED · '+layerDisplay(editTarget)); loadTarget(editTarget); };
    if(saveAction && saveHaptics && binding){
      const next=hapticDraftConfig();
      executeApplicationCommand('configuration.apply-edit',{
        profile:editTarget,control:selected,action:binding,
        click:next.click,strength:next.strength,
      },finish);
      return;
    }
    const saveHapticDraft=()=>{
      if(!saveHaptics) return finish();
      const next=hapticDraftConfig();
      executeApplicationCommand('settings.set-haptics',{click:next.click,strength:next.strength},finish);
    };
    if(saveAction && binding) executeApplicationCommand('profile.set-binding',{profile:editTarget,control:selected,action:binding}, saveHapticDraft);
    else saveHapticDraft();
  }
  function clearEdit(){
    if(buttonMap[selected] && buttonMap[selected].fixed){
      MOUSE_CFG.acceleration=1.0;
      const finish=()=>{
        mouseAccelSaved=1.0; renderMouseEditor(); updateActionButtons(); toast('POINTER RESET'); };
      executeApplicationCommand('settings.set-mouse-acceleration',{value:1.0},finish);
      return;
    }
    if(inspectorTab==='tune'){
      HAPTIC_EDIT.clickEnabled=false;
      HAPTIC_EDIT.strength='medium';
      EDIT.doubleMs=DEFAULT_DOUBLE_MS;
      EDIT.holdMs=DEFAULT_HOLD_MS;
      EDIT.holdOnRelease=false;
      renderTuneEditor();
      updateActionButtons();
      toast('TUNE RESET');
      return;
    }
    if(isBaseLayer(editTarget)){
      if(ownRaw(editTarget,selected)===undefined) return;       // nothing bound
      profileCall('profile.clear-binding',{profile:editTarget,control:selected}, ()=>toast('UNBOUND'));
    } else if(isOverride(selected)){
      profileCall('profile.clear-binding',{profile:editTarget,control:selected}, ()=>toast('RESET TO BASE'));
    }
  }
  function revertEdit(){
    if(buttonMap[selected] && buttonMap[selected].fixed) return;
    EDIT=editForTrigger(effectiveRaw(selected), selectedTrigger); resetHapticEdit(); abandonRec(); renderInspector(); toast('REVERTED');
  }

  // ---- key capture ----
  function finishRec(keys){
    if(!recording) return;
    recording=false; hostCaptureActive=false;
    const cb=recCb; recCb=null;
    toast('CAPTURED · '+keys.map(keyLabel).join('+'));
    if(cb) cb(keys);
  }
  function handleHostKeyCapture(payload){
    if(!recording) return;
    let event={}; try{ event=JSON.parse(payload||'{}'); }catch(e){}
    if(event.kind==='completed'){
      const keys=Array.isArray(event.tokens) ? event.tokens.map(String) : [];
      if(keys.length) finishRec(keys);
      return;
    }
    if(event.kind==='unsupported'){
      toast(event.message||'THIS KEY IS NOT AVAILABLE FOR CAPTURE');
      return;
    }
    if(event.kind==='cancelled'){
      recording=false; recCb=null; hostCaptureActive=false; renderValueEditor();
      toast(event.reason==='focus_lost'
        ? 'CAPTURE CANCELLED · WINDOW LOST FOCUS'
        : 'CAPTURE CANCELLED');
    }
  }
  // ---- static wiring ----
  document.addEventListener('keydown',e=>{
    if(e.target && /^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName)) return;
    if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='s'){ e.preventDefault(); applyEdit(); return; }
  });
  $('#applyButton').addEventListener('click',applyEdit);
  $('#clearButton').addEventListener('click',clearEdit);
  $('#revertButton').addEventListener('click',revertEdit);
  $('#newProfile').addEventListener('click',()=>{ creating='profile'; renderMatchEditor(); });
  $('#newOverride').addEventListener('click',()=>{ creating='override'; renderMatchEditor(); });
  const devicePickerButton=$('#devicePickerButton');
  const devicePickerMenu=$('#devicePickerMenu');
  if(devicePickerButton) devicePickerButton.addEventListener('click',e=>{
    e.stopPropagation();
    setDevicePickerOpen(!DEVICE_PICKER_OPEN);
  });
  if(devicePickerMenu){
    // Commit before a live status render can replace the option between the
    // pointer-down and click events. Keep click for keyboard activation.
    devicePickerMenu.addEventListener('pointerdown',chooseDeviceFromPointerEvent);
    devicePickerMenu.addEventListener('click',chooseDeviceFromPointerEvent);
  }
  const skipDeviceWait=$('#skipDeviceWait');
  if(skipDeviceWait) skipDeviceWait.addEventListener('click',e=>{
    e.stopPropagation();
    skipNoDeviceWait();
  });
  document.addEventListener('click',()=>setDevicePickerOpen(false));
  document.addEventListener('keydown',e=>{
    if(e.key==='Escape' && DEVICE_PICKER_OPEN) setDevicePickerOpen(false);
  });
  // frameless window controls + drag
  const wc=(sel,fn)=>{ const el=$(sel); if(el) el.addEventListener('click',e=>{ e.stopPropagation(); if(window.bridge)fn(); }); };
  wc('.wc-min',()=>bridge.minimizeWindow&&bridge.minimizeWindow());
  wc('.wc-close',()=>bridge.closeWindow&&bridge.closeWindow());
  const windowDragTargets = ['.header', '.no-device-screen'];
  const dragBlockSelector = 'button,input,select,textarea,a,[role="button"],[data-no-window-drag]';
  let windowDragActive = false;
  let windowDragFrame = 0;
  function scheduleWindowDragUpdate(){
    if(windowDragFrame) return;
    windowDragFrame = requestAnimationFrame(()=>{
      windowDragFrame = 0;
      if(windowDragActive && window.bridge && bridge.updateWindowDrag) bridge.updateWindowDrag();
    });
  }
  function endWindowDrag(){
    if(!windowDragActive) return;
    windowDragActive = false;
    if(window.bridge && bridge.endWindowDrag) bridge.endWindowDrag();
  }
  window.addEventListener('mousemove',()=>{ if(windowDragActive) scheduleWindowDragUpdate(); });
  window.addEventListener('mouseup',endWindowDrag);
  window.addEventListener('blur',endWindowDrag);
  windowDragTargets.forEach(sel=>{
    const el=$(sel);
    if(!el) return;
    el.addEventListener('mousedown',e=>{
      if(e.button!==0 || e.target.closest(dragBlockSelector)) return;
      e.preventDefault();
      windowDragActive = true;
      if(window.bridge && bridge.dragWindow) bridge.dragWindow();
      scheduleWindowDragUpdate();
    });
  });

  // ---- boot ----
  function applyAppVersion(){
    const el = $('#appVersion');
    if(!el || !bridge.getAppVersion) return;
    bridge.getAppVersion(v=>{ if(v) el.textContent = String(v); });
  }

  function boot(){
    applyAppVersion();
    bridge.getStatus(s=>applyStatus(JSON.parse(s)));
    if(bridge.statusChanged&&bridge.statusChanged.connect) bridge.statusChanged.connect(s=>applyStatus(JSON.parse(s)));
    if(bridge.applicationSnapshotChanged&&bridge.applicationSnapshotChanged.connect) bridge.applicationSnapshotChanged.connect(s=>{ const envelope=JSON.parse(s); applyPushedApplicationSnapshot(envelope.snapshot||{}); });
    if(bridge.hostKeyCaptureEvent&&bridge.hostKeyCaptureEvent.connect) bridge.hostKeyCaptureEvent.connect(handleHostKeyCapture);
    refresh(()=>{ editTarget=DEFAULT_KEY; loadTarget(DEFAULT_KEY); });
  }
  if(typeof qt!=='undefined' && qt.webChannelTransport){
    new QWebChannel(qt.webChannelTransport, ch=>{ window.bridge=ch.objects.bridge; boot(); });
  } else {
    throw new Error('JoyType desktop Host is unavailable');
  }
})();
