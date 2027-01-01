// Capture the original P3853 layout in Chromium. The J285 owns its own gauges and A1.
// Video is independent of the V2 reader, so a failed image never stalls annotations.
const WIDTH = 1920, HEIGHT = 720;
const ANNOTATION = WIDTH * 2 * 3;
const URLS = /url\(\s*(?:"([^"]+)"|'([^']+)'|([^()]*))\s*\)/g;

async function sha256(data) {
  const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', data));
  return Array.from(digest, n => n.toString(16).padStart(2, '0')).join('');
}

function resources(signal) {
  const cache = new Map();
  async function uri(ref) {
    if (ref.startsWith('#') || ref.startsWith('data:image/')) return ref;
    const url = new URL(ref, location.origin);
    if (url.origin !== location.origin || !/^\/(fonts|icons|decorators|graphics|images|assets)\//.test(url.pathname)
        || url.pathname.includes('/pcsim_only/')) throw Error('Unsupported FPK resource');
    if (cache.has(url.href)) return cache.get(url.href);
    const response = await fetch(url, {mode:'same-origin', redirect:'error', signal});
    if (!response.ok) throw Error('Missing FPK resource');
    const blob = await response.blob();
    if (!blob.size || blob.size > 4 * 1024 * 1024) throw Error('Invalid FPK resource size');
    const encoded = await new Promise((resolve, reject) => {
      const file = new FileReader();
      file.onload = () => resolve(file.result);
      file.onerror = () => reject(file.error);
      file.readAsDataURL(blob);
    });
    if (cache.size >= 48) cache.delete(cache.keys().next().value);
    cache.set(url.href, encoded);
    return encoded;
  }
  async function inline(css) {
    const values = new Map();
    for (const [token, a, b, c] of css.matchAll(URLS)) {
      if (!values.has(token)) values.set(token, 'url("' + await uri(a || b || c) + '")');
    }
    return css.replace(URLS, token => values.get(token));
  }
  return {uri, inline};
}

function capture(doc, source) {
  let root = source.cloneNode(true);
  // DOM clones lack scroll offsets and the current value of CSS animations.
  const nodes = source.querySelectorAll('*'), copy = root.querySelectorAll('*');
  const animated = new Map();
  for (const animation of source.getAnimations({subtree:true})) {
    const effect = animation.effect;
    if (!effect?.target || effect.pseudoElement || animation.playState === 'idle') continue;
    const keys = new Set(effect.getKeyframes().flatMap(k => Object.keys(k)));
    if (!animated.has(effect.target)) animated.set(effect.target, new Set());
    for (const k of keys) animated.get(effect.target).add(k);
  }
  for (let i=0; i<nodes.length; i++) {
    const el = nodes[i], item = copy[i];
    if (el.scrollLeft || el.scrollTop) {
      for (const child of item.children) child.style.translate = -el.scrollLeft + 'px ' + -el.scrollTop + 'px';
    }
    if (!animated.has(el)) continue;
    const style = doc.defaultView.getComputedStyle(el);
    for (const key of animated.get(el)) {
      if (!['offset','computedOffset','easing','composite'].includes(key) && key in style) {
        item.style[key] = style[key];
      }
    }
    item.style.animation = item.style.transition = 'none';
  }
  // Keep the Audi app, popups and masks. The two annotation canvases travel separately.
  for (const el of root.querySelectorAll('script,style,link,iframe,object,embed,mib3-annotation-renderer,.fpk-tubes,.native-screen__indicator,[hidden]')) el.remove();
  for (let parent = source.parentElement; parent; parent = parent.parentElement) {
    const wrapper = parent.cloneNode(false);
    wrapper.append(root);
    root = wrapper;
  }
  return root;
}

function styles(doc, root) {
  const css = new Set();
  const family = name => name.replace(/['"]/g, '');
  const loaded = new Set([...doc.fonts].filter(font => font.status === 'loaded').map(font => family(font.family)));
  for (const sheet of doc.styleSheets) {
    for (const rule of sheet.cssRules) {
      if (rule.type === CSSRule.FONT_FACE_RULE && !loaded.has(family(rule.style.fontFamily))) continue;
      if (rule.type === CSSRule.STYLE_RULE && rule.cssText.includes('url(')) {
        const match = rule.selectorText.replace(/::?(after|before)/g, '');
        if (!root.matches(match) && !root.querySelector(match)) continue;
      }
      css.add(rule.cssText);
    }
  }
  return [...css].join('\n');
}

async function draw(doc, root, files, ctx) {
  const css = await files.inline(styles(doc, root));
  for (const img of root.querySelectorAll('img[src]')) {
    img.src = await files.uri(img.getAttribute('src'));
    img.removeAttribute('srcset');
  }
  for (const el of root.querySelectorAll('[style*="url("]')) {
    el.setAttribute('style', await files.inline(el.getAttribute('style')));
  }
  const head = document.createElement('head'), sheet = document.createElement('style');
  sheet.textContent = css;
  head.append(sheet);
  root.prepend(head);
  const xhtml = new XMLSerializer().serializeToString(root);
  const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="1920" height="720">' +
    '<foreignObject width="1920" height="784">' + xhtml + '</foreignObject></svg>';
  const image = new Image();
  try {
    image.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
    await image.decode();
    ctx.clearRect(0, 0, WIDTH, HEIGHT);
    ctx.drawImage(image, 0, 0);
  } finally {
    image.removeAttribute('src');
  }
  const bytes = ctx.getImageData(0, 0, WIDTH, HEIGHT).data;
  let lit = 0;
  for (let i=0; i<bytes.length; i+=4) {
    const red = bytes[i];
    bytes[i] = bytes[i+2];
    bytes[i+2] = red;
    bytes[i+3] = 0;
    lit |= red | bytes[i] | bytes[i+1];
  }
  return lit ? bytes : null;
}

// Decoding the image and hashing it both yield to the live Audi UI. Recheck
// the two control surfaces just before submission, even on a heartbeat.
function matches(doc, band) {
  let offset = 0;
  for (const name of ['fpk-annotations', 'displaymanagement-annotations']) {
    const canvas = doc.querySelector('mib3-annotation-renderer.' + name + ' canvas');
    if (canvas?.width !== WIDTH || canvas.height !== 2) return false;
    const data = canvas.getContext('2d').getImageData(0, 0, WIDTH, 2).data;
    for (let i=0; i<data.length; i+=4) {
      if (band[offset++] !== data[i] || band[offset++] !== data[i+1] || band[offset++] !== data[i+2]) return false;
    }
  }
  return offset === band.length;
}

export function browserVideo(instance, signal) {
  const canvas = document.createElement('canvas');
  canvas.width = WIDTH;
  canvas.height = HEIGHT;
  const ctx = canvas.getContext('2d', {alpha:false, willReadFrequently:true});
  const files = resources(signal);
  let busy = false, previous = '', digest, sent = 0, logged = false;
  let nextSample = 0, sampledVersion = '';
  async function sample(doc, band) {
    const source = doc.querySelector('au3-fpk');
    const id = source?.querySelector('au3-fpk-screen')?.id || '';
    const screen = /^Screen:\s*([A-Z0-9_*-]{1,80})$/.exec(id)?.[1];
    const visible = screen && screen !== 'KOMBI_NATIVE';
    if (!visible && !digest) return;
    const now = performance.now();
    const version = band[3] + ':' + screen + ':';
    if (version === sampledVersion && now < nextSample) return;
    sampledVersion = version;
    // The guest samples the control band at 10 Hz. A static list or a
    // loading animation should not trigger ten full SVG decodes per second.
    nextSample = now + (screen?.endsWith('_INIT') ? 700 : 225);
    const root = visible ? capture(doc, source) : null;
    const key = root ? version + doc.fonts.status + ':' + root.outerHTML : '';
    if (key === previous && now - sent < 800) return;
    const annotation = await sha256(band.subarray(0, ANNOTATION));
    const data = key && key !== previous ? await draw(doc, root, files, ctx) : null;
    const next = data ? await sha256(data) : key && key === previous ? digest : null;
    if (signal.aborted || source !== doc.querySelector('au3-fpk') ||
        (source?.querySelector('au3-fpk-screen')?.id || '') !== id || !matches(doc, band)) return;
    const headers = {'X-MMI-Control':'fpk', 'Content-Type':'application/octet-stream',
      'X-J285-Instance':instance, 'X-FPK-Annotation':annotation};
    if (next) {
      headers['X-FPK-Video'] = next;
      headers['X-FPK-Screen'] = screen;
    }
    const result = await fetch('/x86/video', {method:'POST', headers, signal,
      body:data || new Uint8Array()});
    if (!result.ok) {
      previous = '';
      digest = undefined;
      if (result.status !== 409) throw Error('Video HTTP ' + result.status);
      return;
    }
    previous = next ? key : '';
    digest = next;
    sent = performance.now();
    logged = false;
  }
  return (doc, band) => {
    if (busy || signal.aborted) return;
    busy = true;
    sample(doc, band).catch(error => {
      if (!signal.aborted && !logged) console.warn('BrowserFpk video unavailable', error.message);
      logged = true;
      previous = '';
    }).finally(() => { busy = false; });
  };
}
