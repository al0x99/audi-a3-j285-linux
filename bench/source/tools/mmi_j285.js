// A deliberately narrow player for the local J285 SW 0088 ESEL scenes.
// The viewer supplies simulated signal values to the original numeric bindings.
// No script, executable or arbitrary shader can be selected by the client.
import {expression} from './mmi_esel.js';

const align = size => (size + 3) & ~3;
const white = [1, 1, 1, 1];

export function scene(data) {
  const view = new DataView(data);
  const bytes = (at, size) => new Uint8Array(data, at, size);
  const u32 = at => view.getUint32(at, true);
  const id = at => view.getUint16(at, true);
  const float = at => view.getFloat32(at, true);
  const decoder = new TextDecoder();
  const string = (at, length) => decoder.decode(bytes(at, length - 1));
  const names = new Map(), offsets = new Map();
  let links;
  if (string(0, 5) !== 'ESEL' || u32(20) !== data.byteLength) throw Error('Invalid ESEL file');
  for (let i = 0, pos = u32(16); i < u32(12); i++) {
    const kind = u32(pos), end = pos + u32(pos + 4), count = u32(pos + 24);
    let at = pos + 28;
    if (kind === 0x40) links = pos + 24;
    if ([0x20000, 8, 0x10, 0x200, 0x400, 0x10000, 0x400000].includes(kind)) {
      for (let j = 0; j < count; j++) {
        const length = u32(at + 4);
        if (kind === 0x20000) {
          names.set(u32(at), string(at + 8, length));
          at += align(length + 8);
        } else {
          offsets.set(id(at), at);
          at += align(length);
        }
      }
      if (at !== end) throw Error('Malformed ESEL section');
    }
    pos = align(end);
  }
  function offset(key) {
    if (!offsets.has(key)) throw Error('Missing ESEL object ' + key);
    return offsets.get(key);
  }
  function texture(key) {
    const start = offset(key);
    return {channels: u32(start + 20) - 1, width: u32(start + 32), height: u32(start + 36),
      pixels: bytes(start + 44, u32(start + 40))};
  }
  function mesh(key) {
    // ESEL rectangle nodes use an implicit unit quad with bottom-up UVs.
    if (key === 0) return {
      vertices: new Float32Array([0,0,0,0,1, 1,0,0,1,1, 1,1,0,1,0, 0,1,0,0,0]),
      indices: new Uint8Array([0,1,2,0,2,3]), count: 6, indexSize: 1,
      attributes: new Map([[1, {size: 3, offset: 0, stride: 20}], [33, {size: 2, offset: 12, stride: 20}]])
    };
    const start = offset(key), size = u32(start + 28), index = start + 32 + size;
    const length = u32(index + 8), layout = index + 12 + align(length);
    const attributes = new Map();
    for (let i = 0, at = layout + 4; i < u32(layout); i++, at += 16) {
      attributes.set(u32(at), {size: u32(at + 4) - 25, offset: u32(at + 8), stride: u32(at + 12)});
    }
    return {attributes, vertices: bytes(start + 32, size), indices: bytes(index + 12, length),
      count: u32(index), indexSize: u32(index + 4) - 1};
  }
  function shaders(key) {
    const start = offset(key), length = u32(start + 20), frag = start + 24 + align(length);
    return [string(start + 24, length), string(frag + 8, u32(frag + 4))];
  }
  function parameters(start) {
    const params = Object.create(null);
    let at = start + 4;
    for (let i = 0; i < u32(start); i++) {
      const field = u32(at), name = names.get(field >>> 6), type = field & 63;
      if (type === 1) params[name] = float(at + 4);
      if (type === 2 || type === 15) params[name] = view.getInt32(at + 4, true);
      if (type === 14) params[name] = id(at + 4);
      const length = type >= 6 && type <= 8 ? type - 4 : 1;
      if (length > 1) params[name] = Array.from({length}, (_, n) => float(at + 4 + 4 * n));
      at += 12 + length * 4;
    }
    return params;
  }
  function placement(key) {
    const p = offset(key), type = u32(p + 12);
    const base = type === 20 ? p + 56 : type === 18 ? p + 20 + 4 * u32(p + 16) : p + 16;
    return {x: float(base + 32), y: float(base + 36), sx: float(base + 4), sy: float(base + 8),
      w: type === 20 ? float(p + 16) : 1, h: type === 20 ? float(p + 20) : 1};
  }
  function node(key) {
    const start = offset(key), n = u32(start + 16);
    const rect = u32(start + 12) === 20;
    const meshes = rect ? [0] : Array.from({length: n}, (_, i) => id(start + 20 + i * 4));
    const material = id(start + (rect ? 104 : 68 + n * 4)), mat = offset(material);
    const program = id(mat + 12) || material;
    const shader = offset(program), frag = shader + 24 + align(u32(shader + 20));
    const binary = frag + 8 + align(u32(frag + 4)) + 32;
    const params = parameters(binary + 4 + align(u32(binary)));
    if (program !== material) Object.assign(params, parameters(mat + 16));
    if (rect) Object.assign(params, parameters(start + 112));
    return {meshes, program, material, instance: rect ? id(start + 108) : 0, params, ...placement(key)};
  }
  function curve(start) {
    const data = offset(id(start + 32));
    const points = Array.from({length: u32(data + 12)}, (_, i) => {
      const p = data + 16 + 40 * i;
      return {x: float(p + 8), y: float(p + 4), before: float(p + 20), after: float(p + 32)};
    });
    // Both needle shadows use time/value curves with horizontal tangents.
    return values => {
      const right = points.findIndex(p => p.x >= values.input);
      if (right < 1) {
        values.output = points.at(right).y;
        return;
      }
      const a = points[right - 1], b = points[right];
      let low = 0, high = 1;
      for (let i = 0; i < 18; i++) {
        const t = (low + high) / 2, v = 1 - t;
        const x = a.x*v*v*v + 3*a.after*v*v*t + 3*b.before*v*t*t + b.x*t*t*t;
        if (x < values.input) low = t;
        else high = t;
      }
      values.output = a.y + (b.y - a.y) * low * low * (3 - 2 * low);
    };
  }
  function controls(order) {
    const incoming = new Map(), state = Object.create(null);
    const programs = [...new Set(order)].map(key => {
      if (u32(offset(key) + 12) === 37) {
        state[key] = {input: 0};
        return [key, curve(offset(key))];
      }
      const start = offset(key) + 20, size = u32(start - 4), src = start + align(size);
      const defaults = parameters(src + 4 + align(u32(src)));
      state[key] = defaults;
      return [key, expression(bytes(start, size))];
    });
    const run = new Map(programs);
    for (let i = 0, at = links + 4; i < u32(links); i++, at += 16) {
      const from = id(at + 4), to = id(at + 12);
      if (!run.has(from)) continue;
      if (!incoming.has(to)) incoming.set(to, []);
      incoming.get(to).push([from, names.get(u32(at) >>> 6), names.get(u32(at + 8) >>> 6)]);
      state[to] ??= Object.create(null);
    }
    function transfer(key) {
      for (const [from, input, output] of incoming.get(key) || []) {
        if (state[from][input] !== undefined) state[key][output] = state[from][input];
      }
    }
    return inputs => {
      for (const key of order) {
        transfer(key);
        run.get(key)(Object.assign(state[key], inputs[key]));
      }
      for (const key of incoming.keys()) if (!run.has(key)) transfer(key);
      return state;
    };
  }
  return {node, placement, texture, mesh, shaders, controls};
}

function renderer(gl, source) {
  const programs = new Map(), meshes = new Map(), textures = new Map(), draws = new Map();
  gl.enable(gl.BLEND);
  gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
  gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1);
  function program(id) {
    if (programs.has(id)) return programs.get(id);
    const handle = gl.createProgram();
    const [vertex, fragment] = source.shaders(id);
    for (const [type, code] of [[gl.VERTEX_SHADER, vertex], [gl.FRAGMENT_SHADER, fragment]]) {
      const shader = gl.createShader(type);
      gl.shaderSource(shader, code);
      gl.compileShader(shader);
      if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) throw Error(id + ' ' + gl.getShaderInfoLog(shader));
      gl.attachShader(handle, shader);
      gl.deleteShader(shader);
    }
    gl.linkProgram(handle);
    if (!gl.getProgramParameter(handle, gl.LINK_STATUS)) throw Error(id + ' ' + gl.getProgramInfoLog(handle));
    const uniforms = [];
    for (let i = 0; i < gl.getProgramParameter(handle, gl.ACTIVE_UNIFORMS); i++) {
      const {name, type} = gl.getActiveUniform(handle, i);
      uniforms.push({name, type, location: gl.getUniformLocation(handle, name)});
    }
    const result = {handle, uniforms};
    programs.set(id, result);
    return result;
  }
  function texture(id) {
    if (textures.has(id)) return textures.get(id);
    const t = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, t);
    const {channels, width, height, pixels} = source.texture(id);
    const internal = [0, gl.R8, gl.RG8, gl.RGB8, gl.RGBA8][channels];
    const format = [0, gl.RED, gl.RG, gl.RGB, gl.RGBA][channels];
    gl.texImage2D(gl.TEXTURE_2D, 0, internal, width, height, 0, format, gl.UNSIGNED_BYTE, pixels);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    for (const p of [gl.TEXTURE_WRAP_S, gl.TEXTURE_WRAP_T]) gl.texParameteri(gl.TEXTURE_2D, p, gl.CLAMP_TO_EDGE);
    textures.set(id, t);
    return t;
  }
  function mesh(id) {
    if (!meshes.has(id)) {
      const m = source.mesh(id);
      m.buffer = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, m.buffer);
      gl.bufferData(gl.ARRAY_BUFFER, m.vertices, gl.STATIC_DRAW);
      meshes.set(id, m);
    }
    return meshes.get(id);
  }
  function batch(id) {
    if (draws.has(id)) return draws.get(id);
    const obj = source.node(id), {handle, uniforms} = program(obj.program);
    const vao = gl.createVertexArray();
    gl.bindVertexArray(vao);
    const geometry = obj.meshes.map(mesh);
    for (let i = 0; i < gl.getProgramParameter(handle, gl.ACTIVE_ATTRIBUTES); i++) {
      const {name} = gl.getActiveAttrib(handle, i);
      const parts = /^a(?:Mesh(\d))?(Position|Normal|Color|UVSet)(\d)?$/.exec(name);
      if (!parts) throw Error('Unknown attribute ' + name);
      const m = geometry[Number(parts[1] || 0)];
      const key = {Position: 1, Normal: 5, Color: 17, UVSet: 33}[parts[2]] + 4 * Number(parts[3] || 0);
      const attr = m.attributes.get(key);
      if (!attr) continue; // Optional channels retain the GL constant (0,0,0,1).
      const loc = gl.getAttribLocation(handle, name);
      gl.bindBuffer(gl.ARRAY_BUFFER, m.buffer);
      gl.enableVertexAttribArray(loc);
      gl.vertexAttribPointer(loc, attr.size, gl.FLOAT, false, attr.stride, attr.offset);
    }
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, gl.createBuffer());
    const {indices, indexSize, count} = geometry[0];
    gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, indices, gl.STATIC_DRAW);
    const draw = (matrix, state, extra) => {
      const node = state[id];
      if (node?.visibility === 0 || node?.opacity === 0) return;
      const params = {uOpacity: node?.opacity, uModulateColor: node?.modulatecolor,
        ...state[obj.material], ...state[obj.instance], ...extra};
      gl.useProgram(handle);
      gl.bindVertexArray(vao);
      let sampler = 0;
      for (const {name, type, location} of uniforms) {
        const value = params[name] ?? obj.params[name];
        if (type === gl.FLOAT_MAT4) gl.uniformMatrix4fv(location, false, matrix);
        else if (type === gl.FLOAT_MAT3) gl.uniformMatrix3fv(location, false, [1,0,0, 0,1,0, 0,0,1]);
        else if (type === gl.SAMPLER_2D) {
          const unit = sampler++;
          gl.activeTexture(gl.TEXTURE0 + unit);
          gl.bindTexture(gl.TEXTURE_2D, value ? texture(value) : null);
          gl.uniform1i(location, unit);
        } else if (type === gl.FLOAT_VEC4) gl.uniform4fv(location, value ?? white);
        else if (type === gl.FLOAT_VEC3) gl.uniform3fv(location, value ?? [1,1,1]);
        else if (type === gl.FLOAT_VEC2) gl.uniform2fv(location, value ?? [0,0]);
        else if (type === gl.FLOAT) gl.uniform1f(location, value ?? (name === 'uOpacity' ? 1 : 0));
        else throw Error('Unknown uniform ' + name);
      }
      // Body-panel atlases store straight alpha, including color in transparent
      // texels. The remaining widgets already output premultiplied color.
      if (obj.params.blendmode === 2) {
        gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA, gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
      }
      gl.drawElements(gl.TRIANGLES, count, indexSize === 1 ? gl.UNSIGNED_BYTE : gl.UNSIGNED_SHORT, 0);
      if (obj.params.blendmode === 2) gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
    };
    draws.set(id, draw);
    return draw;
  }
  return (id, matrix, state, extra) => batch(id)(matrix, state, extra);
}

// The scene uses a 1920 x 720 top-left origin. Its z channel carries extra
// vertex data in some materials and must not clip the 2-D display.
function transform(x, y, angle = 0, sx = 1, sy = 1) {
  const c = Math.cos(angle), s = Math.sin(angle);
  return [c * sx / 960, -s * sx / 360, 0, 0, -s * sy / 960, -c * sy / 360, 0, 0,
    0, 0, 0, 0, x / 960 - 1, 1 - y / 360, 0, 1];
}

async function load(path) {
  const result = await fetch(path, {headers: {'X-MMI-Scene': 'AU651'}});
  if (!result.ok) throw Error('AU651 scene unavailable');
  return scene(await result.arrayBuffer());
}

// Input adapter for the Classic AU651 layout. The angular scale comes from
// the numbered graduations on speed mesh 96 and RPM meshes 88/92.
export function signals(source, digital) {
  // The graph passes some inputs through other expressions and feeds back
  // the needle position into the ring. Settle the two dependencies in-frame.
  const tubes = source.controls([459, 457, 458, 457, 455, 461, 452, 454, 460, 452, 454, 460, 456, 462, 463]);
  const digits = digital.controls([212, 214]);
  return (large, speed, rpm, gear, diesel, maxSpeed = 300, sweep = 1, mode = 0) => {
    const GB = large ? 0 : 1;
    const split = maxSpeed === 280 ? 120 : 100;
    const degrees = Math.min(speed, split) * 1.25 + Math.max(0, speed - split) * 0.625;
    const panel = tubes({459: {
      t_morph: GB, t_scale_id: maxSpeed === 280 ? 2 : 1, t_hybrid: 0, t_vehicleType: diesel ? 0 : 1,
      t_activeTubes: Math.fround(sweep),
      t_Engine_States: 2, t_speed_digital: speed, t_show_2nd_speedo: 0,
      t_ACC_visible: 0, t_ACC_set: 0, t_ACC_ring_active: 0, t_pacc_active: 0,
      t_LIM_visible: 0, t_LIM_active: 0, t_LIM_set: 0, t_LIM_proportionalSpeed: 1,
      t_GRA_visible: 0, t_GRA_active: 0, t_GRA_set: 0, t_needle_trail_rpm: 0,
      t_proportionalSpeed: Math.fround((55 + degrees) / 360),
      t_proportionalRPM: Math.fround((55 + 250 * rpm / (diesel ? 6000 : 8000)) / 360)
    }});
    const numbers = digits({
      212: {dsp_Speed: speed},
      214: {gear_SBW_state: 0, GB, gearMode: mode || (gear ? 14 : 11), current_gear: gear}
    });
    return {panel, numbers};
  };
}

function readout(draw, state, x, y, left, GB) {
  // Center the digital strips in the PC shell. The small speed display
  // samples the compact atlas, retaining the original DSP digit spacing.
  const sx = left || !GB ? 1 : 48 / 66, sy = left || !GB ? 1 : 48 / 68;
  const offset = left ? 0 : state[154]['translation[0]'];
  for (const id of left ? [98, 100] : [148, 150, 152]) {
    const part = state[id], h = sy * part['scale[1]'];
    const rect = transform(x + (offset + part['translation[0]']) * sx, y - h / 2, 0, sx * part['scale[0]'], h);
    draw(id, rect, state, {GB});
  }
}

function needle(draw, state, x, y, left) {
  const angle = state[left ? 398 : 305].rotation_roll;
  const c = Math.cos(angle), s = Math.sin(angle);
  for (const id of left ? [394, 396] : [301, 303]) {
    const n = state[id], dx = n['translation[0]'] || 0, dy = n['translation[1]'];
    const model = transform(x + c * dx - s * dy, y + c * dy + s * dx, angle, n['scale[0]'], n['scale[1]']);
    draw(id, model, state);
  }
}

// The PC build delegates KOMBI_NATIVE to the missing instrument cluster.
// Render its independent 0088 widgets only in that otherwise empty screen.
const parts = [
  ['leftDoor', 'Porta ant. sinistra'], ['rightDoor', 'Porta ant. destra'],
  ['rear_leftDoor', 'Porta post. sinistra'], ['rear_rightDoor', 'Porta post. destra'],
  ['hood', 'Cofano'], ['hatch', 'Bagagliaio']
];
const panels = {sportback: [52], sedan: [47], board: [872,878], status: [483,489], tabs: [107], logo: [31]};

function widget(gl, source, order) {
  const draw = renderer(gl, source);
  const local = new Map();
  function put(id, state, x = 0, y = 0, scale = 1, extra) {
    if (!local.has(id)) local.set(id, source.placement(id));
    const obj = local.get(id), props = state[id];
    const px = props?.['translation[0]'] ?? obj.x, py = props?.['translation[1]'] ?? obj.y;
    const sx = props?.['scale[0]'] ?? obj.sx, sy = props?.['scale[1]'] ?? obj.sy;
    draw(id, transform(x + scale * px, y + scale * py, 0,
      obj.w * scale * sx, obj.h * scale * sy), state, extra);
  }
  return {draw, put, run: source.controls(order), place: source.placement};
}

function drawTabs({put, run}, context) {
  const active = {BC:1, Audio:4, Phone:5, Navi:7}[context];
  const input = {date:0, welcome:1, tabFill:1, text_fade:1, emptyBar:0, r_active:0,
    m_navmap_active: Number(context === 'Navi')};
  [160,0,0,164,188,0,176,0].forEach((width, i) => {
    const key = 'tab' + (i + 1);
    input[key + '_length'] = width;
    input[key + '_active'] = Number(i + 1 === active);
    input[key + '_line'] = i + 1 === active ? 0 : -1;
  });
  const state = run({107:input});
  put(51, state);
  put(53, state);
  for (let id = 55; id <= 67; id += 2) put(id, state, 616, 69.6);
  for (const id of [69,78,81,87]) {
    const group = state[id + 2];
    if (group.visibility) put(id, state, 616 + group['translation[0]'], 57.6);
  }
}

function drawOil({put, run}, value) {
  // 483 has independent temperature and bar inputs. No bar calibration
  // is present in this scene, so draw just the icon, digits and unit.
  const s = run({483:{oilBar_unit:0, oilBar_digit:value ?? 0, invalid:Number(value == null)}});
  const scale = 1.4, x = 960 - 144 * scale, y = 657 - 30 * scale;
  for (const id of [411,415]) put(id, s, x, y, scale);
  if (s[424].visibility) {
    const base = x + (173 + s[424]['translation[0]']) * scale;
    for (const id of [418,420,422]) put(id, s, base, y + 21 * scale, scale);
  } else put(425, s, x + 173 * scale, y - 13 * scale, scale);
}

function drawConsumption({put, run}, progress) {
  const s = run({872:{progress:Math.fround(progress), unitID:2, hide_arrow:0}});
  for (const id of [499,501,505,507,509,515,517]) {
    put(id, s, 750, 310, 1.2, id === 515 ? {uModulateColor:[0.513,0.513,0.513,1]} : undefined);
  }
}

function drawCompass({draw, run, place}, course) {
  const state = run({878:{angle: Math.fround(course / 360)}});
  const angle = state[722].rotation_roll;
  const c = Math.cos(angle), s = Math.sin(angle), p = place(720), scale = 1.4;
  // The pointer rotates about the original off-centre pivot of kompass_empty.
  draw(720, transform(1130 + scale * (p.x * c - p.y * s), 657 + scale * (p.y * c + p.x * s),
    angle, p.w * scale, p.h * scale), state);
}

function drawCar({draw, run, place}, page, openings) {
  const sportback = page === 'sportback';
  const values = {co_derivate:sportback ? 22 : 24, co_outline1_vis:1, co_outline2_vis:0, co_loadingPlug:0};
  parts.forEach(([key], i) => { values['co_' + key + 'Time'] = Math.fround(openings[i]); });
  const s = run({[panels[page][0]]:values});
  // Both outlines have bottom-left origins in local vehicle coordinates.
  const centerY = sportback ? 380.5 : 383.5, scale = 1.6;
  for (const id of [9,11,13,15,17,19,21]) {
    const p = place(id);
    draw(id, transform(960 + (p.x - 370) * scale, 364 + (centerY - p.y - p.h) * scale,
      0, scale * p.w * p.sx, scale * p.h), s);
  }
}

function drawLogo({draw, run}, phase) {
  const s = run({31:{logo_sport:0, welcome:Math.min(1, phase * 4),
    logo_blend:Math.min(1, 4 * (1 - phase))}});
  const scale = s[31].logo_scale;
  if (s[17].visibility) draw(13, transform(960,362,0,scale,scale), s);
}

export async function gauges(canvas) {
  const [source, digital] = await Promise.all([load('/j285/scene'), load('/j285/digital')]);
  const gl = canvas.getContext('webgl2', {alpha: true, antialias: true, depth: false});
  if (!gl) throw Error('WebGL 2 unavailable');
  const draw = renderer(gl, source), digitalDraw = renderer(gl, digital);
  const simulate = signals(source, digital);
  const ready = new Map(), pending = new Map();
  function render(large, speed, rpm, gear, diesel = false, maxSpeed = 300, sweep = 1, detail) {
    gl.clear(gl.COLOR_BUFFER_BIT);
    if (detail) {
      if (ready.has('tabs')) drawTabs(ready.get('tabs'), detail.context);
      if (ready.has('status')) drawOil(ready.get('status'), detail.oil);
      if (detail.context === 'Navi' && Number.isFinite(detail.course) && ready.has('board')) {
        drawCompass(ready.get('board'), detail.course);
      }
      const {page} = detail;
      if (page && sweep < 1 && ready.has('logo')) drawLogo(ready.get('logo'), sweep);
      else if (ready.has(page)) {
        if (page === 'board') drawConsumption(ready.get(page), detail.progress);
        else drawCar(ready.get(page), page, detail.openings);
      }
    }
    const {panel, numbers} = simulate(large, speed, rpm, gear, diesel, maxSpeed, sweep, detail?.gearMode);
    const compact = panel[457].out_Morph;
    for (const left of [true, false]) {
      // The PC shell offsets the small dials toward the lower outside corners.
      const x = left ? 375 - 53 * compact : 1545 + 53 * compact;
      const y = 349 + panel[427]['translation[1]'] + 134 * compact;
      const center = transform(x, y);
      if (!left) draw(235, center, panel);
      draw(left ? 316 : 237, center, panel);
      draw(left ? 320 : 239, center, panel);
      if (left) {
        for (const id of [334, 336, 338, 340]) draw(id, center, panel);
        for (const id of [374, 376, 388, 390, 342]) {
          const n = panel[id];
          draw(id, transform(x + n['translation[0]'], y + n['translation[1]']), panel);
        }
      } else {
        const low = panel[459].scale_280_vis;
        const origin = low ? transform(1351, 507) : transform(0, 0);
        const uTex0 = low ? 431 : 436;
        if (panel[259].opacity > 0) draw(low ? 245 : 252, origin, panel, {uTex0});
        draw(low ? 268 : 275, center, panel);
        draw(low ? 270 : 277, center, panel);
        if (panel[300].opacity > 0) {
          draw(low ? 286 : 293, origin, panel, {uTex0, t_inactive_fadeout: 0});
        }
      }
      readout(digitalDraw, numbers, x, y, left, compact);
      needle(draw, panel, x, y, left);
    }
    const error = gl.getError();
    if (error !== gl.NO_ERROR) throw Error('AU651 WebGL error ' + error);
  }
  render.prepare = async (name) => {
    if (ready.has(name)) return;
    if (!pending.has(name)) {
      pending.set(name, load('/j285/' + name)
        .then(s => ready.set(name, widget(gl, s, panels[name])))
        .finally(() => pending.delete(name)));
    }
    await pending.get(name);
  };
  return render;
}

// The ARM guest accepts only the 18 bounded numeric inputs of the display.
// Its output already contains the complete 1920 × 720 ESEL layer.
function armGauges(canvas, report, failed) {
  const ctx = canvas.getContext('2d');
  if (!ctx) throw Error('Display canvas unavailable');
  const permille = value => Math.round(value * 1000);
  let current = '', pending, reading = false, disposed = false;
  const controller = new AbortController();
  async function pump() {
    if (reading || disposed) return;
    reading = true;
    try {
      while (pending && !disposed) {
        const sample = pending;
        pending = null;
        const result = await fetch('/j285/esel.png', {
          method: 'POST', headers: {'Content-Type':'application/octet-stream', 'X-MMI-Control':'esel'},
          body: sample, cache: 'no-store',
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(6000)])
        });
        if (!result.ok || result.headers.get('X-MMI-Renderer') !== 'P3853-ESEL-ARM64') {
          throw Error('ARM display unavailable');
        }
        const blob = await result.blob();
        const image = await createImageBitmap(blob);
        try {
          if (disposed) return;
          if (image.width !== 1920 || image.height !== 720) throw Error('Unexpected display size');
          ctx.globalCompositeOperation = 'copy';
          ctx.drawImage(image, 0, 0);
          report('arm', blob);
        } finally {
          image.close();
        }
      }
    } catch (error) {
      if (!disposed) failed(error);
    } finally {
      reading = false;
    }
  }
  function render(large, speed, rpm, gear, diesel, scale, sweep = 1, detail) {
    const section = {BC:0, Audio:1, Phone:2, Navi:3}[detail.context] ?? 0;
    const page = {sportback:1, sedan:2, board:3}[detail.page] ?? 0;
    const heading = section === 3 && Number.isFinite(detail.course) ?
      Math.round(detail.course * 10) % 3600 : 3600;
    const sample = new Uint16Array([
      speed, rpm, gear | (detail.gearMode << 8), Number(!large), Number(diesel), scale, permille(sweep),
      section, page, detail.oil, heading, permille(detail.progress), ...detail.openings.map(permille)
    ]);
    const key = sample.join();
    if (key === current) return;
    current = key;
    // Keep only the most recent unsent position when a slider moves quickly.
    pending = sample;
    pump();
  }
  render.prepare = () => Promise.resolve();
  render.dispose = () => {
    disposed = true;
    pending = null;
    controller.abort();
  };
  return render;
}

export function instrumentPanel(wheel, requested, hint, stopRoute, graphics, telemetry = false) {
  const layer = document.createElement('div');
  layer.className = 'gauges';
  layer.hidden = true;
  layer.innerHTML = `
    <canvas width="1920" height="720"></canvas>
    <canvas class="arm-scene" width="1920" height="720" hidden></canvas><span class="unit">km/h</span>
    <span class="course" hidden></span>
    <div class="tab-labels"><span>Quadro</span><span>Audio</span><span>Telefono</span><span>Mappa</span></div>
    <div class="vehicle-label" aria-live="polite" hidden><span></span><strong></strong></div>`;
  const canvas = layer.querySelector('canvas');
  const armCanvas = layer.querySelector('.arm-scene');
  const course = layer.querySelector('.course');
  const caption = layer.querySelector('.vehicle-label');
  const tabs = layer.querySelectorAll('.tab-labels span');
  const page = document.createElement('select');
  page.setAttribute('aria-label', 'Pagina del quadro');
  page.title = 'Veicolo di prova o computer di bordo';
  page.className = 'board-page';
  page.hidden = true;
  page.add(new Option('A3 Sportback', 'sportback'));
  page.add(new Option('A3 Sedan', 'sedan'));
  page.add(new Option('Consumi', 'board'));
  wheel.querySelector('footer').insertBefore(page, wheel.querySelector('footer button'));
  const controls = document.createElement('div');
  controls.className = 'bench';
  controls.innerHTML = `
    <button aria-pressed="false" title="Mostra le scene del quadro 8Y0 920 790 nel simulatore PC">Grafica J285</button>
    <small>Quadranti PC statici</small>
    <select hidden aria-label="Motore e fondo scala">
      <option value="petrol300">Benzina 300</option><option value="petrol280">Benzina 280</option>
      <option value="diesel300">Diesel 300</option><option value="diesel280">Diesel 280</option>
    </select>
    <button hidden title="Test delle lancette e ciclo di guida di 60 secondi">Avvia prova</button>
    <select hidden class="gear" aria-label="Cambio simulato" title="Cambio simulato"></select>
    <label hidden><input aria-label="Velocità simulata" type="range" min="0" max="300" value="0"><output></output></label>
    <label hidden><input aria-label="Giri simulati" type="range" min="0" max="8000" step="10" value="820"><output></output></label>`;
  const toggle = controls.querySelector('button'), notice = controls.querySelector('small');
  const [engine, shift] = controls.querySelectorAll('select');
  for (const name of ['Auto', 'P', 'R', 'N', 'D', 'S', 'M1', 'M2', 'M3', 'M4', 'M5', 'M6', 'M7']) {
    shift.add(new Option(name, name));
  }
  const test = controls.querySelector('button:nth-of-type(2)');
  const [speed, rpm] = controls.querySelectorAll('input');
  const [velocity, revs] = controls.querySelectorAll('output');
  let draw, webgl, large, drive, sample, tripSample, active = false, nativePage = false;
  let part = 0, animation, lastFrame, generation = 0, armBoot = 0;
  const targets = parts.map(() => 0);
  const detail = {openings:parts.map(() => 0), oil:82, progress:0.7};
  function prepare() {
    const request = ++generation;
    page.hidden = !(nativePage && active);
    detail.page = null;
    if (nativePage) hint(page.hidden ? '' : page.value === 'board' ?
      '↑ ↓ Scala consumi · OK ripristina' : '↑ ↓ Scegli · OK apri/chiudi');
    if (!active || !draw) return;
    const names = page.hidden ? ['tabs','status'] : ['tabs','status',page.value,'logo'];
    if (detail.context === 'Navi') names.push('board');
    Promise.all(names.map(name => draw.prepare(name))).then(() => {
      if (request !== generation || !active) return;
      if (!page.hidden) detail.page = page.value;
      update();
    }).catch(error => {
      if (request === generation) {
        notice.textContent = 'Dati simulati · scena incompleta';
        console.warn('J285 widget', error);
      }
    });
  }
  page.onchange = () => { prepare(); update(); };
  const diesel = () => engine.value.startsWith('diesel');
  const scale = () => Number(engine.value.slice(-3));
  function followDrive() {
    shift.value = 'Auto';
    shift.disabled = true;
    speed.disabled = false;
    speed.max = scale();
  }
  function stopTest() {
    drive?.close();
    drive = sample = null;
    shift.disabled = !!tripSample;
    test.textContent = 'Avvia prova';
    notice.textContent = 'Dati simulati';
  }
  function show(visible, text) {
    active = visible;
    toggle.setAttribute('aria-pressed', String(active));
    layer.hidden = engine.hidden = shift.hidden = !active;
    for (const label of controls.querySelectorAll('label')) label.hidden = !active;
    test.hidden = !active;
    if (!active) {
      stopTest();
      draw?.dispose?.();
      draw = null;
      graphics?.report('pc');
    }
    notice.textContent = active && tripSample ? 'Percorso simulato' : text;
    prepare();
    const url = new URL(location.href);
    if (active) url.searchParams.set('quadro', 'j285');
    else url.searchParams.delete('quadro');
    if (location.href !== url.href) history.replaceState(null, '', url);
  }
  function failed(error) {
    show(false, 'Scena non disponibile · quadranti PC');
    draw = null;
    console.warn('J285', error);
  }
  function gear() {
    const step = [1, 21, 39, 59, 78, 99, 114].filter(min => speed.valueAsNumber >= min).length;
    switch (shift.value) {
      case 'Auto': return step;
      case 'D': return Math.max(1, step);
      case 'S': return Math.max(1, step - 1);
      case 'P': case 'R': case 'N': return 0;
      default: return Number(shift.value.slice(1));
    }
  }
  function update() {
    if (!active || !draw) return;
    if (telemetry) {
      layer.classList.toggle('no-sample', !tripSample);
      page.disabled = !tripSample;
      if (!tripSample) return;
      detail.oil = tripSample.oil;
    }
    velocity.textContent = speed.value + ' km/h';
    revs.textContent = rpm.value + ' giri/min';
    layer.classList.toggle('large-dials', large);
    detail.course = tripSample?.course;
    course.hidden = detail.context !== 'Navi' || !Number.isFinite(detail.course);
    if (!course.hidden) {
      course.textContent = ['N','NE','E','SE','S','SO','O','NO'][Math.round(detail.course / 45) % 8];
      course.title = 'Direzione di marcia simulata ' + Math.round(detail.course) % 360 + '°';
    }
    const consumption = detail.page === 'board';
    const opening = targets[part] === 1;
    caption.hidden = !detail.page || sample?.sweep < 1;
    if (!caption.hidden) {
      caption.classList.toggle('scale', consumption);
      const name = consumption ? 'Prova scala consumi' : parts[part][1];
      const state = consumption ? Math.round(detail.progress * 100) + '%' :
        (part < 4 ? (opening ? 'Aperta' : 'Chiusa') : (opening ? 'Aperto' : 'Chiuso'));
      if (caption.firstElementChild.textContent !== name) caption.firstElementChild.textContent = name;
      if (caption.lastElementChild.textContent !== state) caption.lastElementChild.textContent = state;
    }
    try {
      detail.gearMode = {A:0, P:11, R:12, N:13, D:14, S:15, M:16}[shift.value[0]];
      if (telemetry && !tripSample.gear) detail.gearMode = 13;
      draw(large, speed.valueAsNumber, tripSample?.rpm ?? rpm.valueAsNumber, sample?.gear ?? tripSample?.gear ?? gear(),
        diesel(), scale(), sample?.sweep, detail);
    }
    catch (error) { failed(error); }
  }
  async function useWebGL() {
    webgl ??= await gauges(canvas);
    draw = webgl;
    armCanvas.hidden = true;
    canvas.hidden = false;
    graphics?.report('webgl');
  }
  function useArm(boot) {
    armBoot = boot;
    if (!armCanvas.getContext('2d')) return false;
    draw?.dispose?.();
    draw = armGauges(armCanvas, (mode, image) => {
      canvas.hidden = true;
      armCanvas.hidden = false;
      graphics.report(mode, image);
    }, fallback);
    graphics.report('loading');
    return true;
  }
  async function fallback(error) {
    draw?.dispose?.();
    draw = null;
    toggle.disabled = true;
    try {
      await useWebGL();
      prepare();
      update();
      console.warn('ESEL guest unavailable, using WebGL', error);
    } catch (problem) { failed(problem); }
    finally { toggle.disabled = false; }
  }
  async function switchScene() {
    if (active) {
      show(false, 'Quadranti PC statici');
    } else {
      toggle.disabled = true;
      notice.textContent = 'Caricamento delle scene…';
      try {
        const state = graphics?.preferArm && await graphics.current().catch(() => null);
        armCanvas.hidden = canvas.hidden = true;
        armBoot = 0;
        if (!state?.ready || !useArm(state.generation ?? 1)) await useWebGL();
        show(true, 'Dati simulati');
        update();
      } catch (error) { failed(error); }
      finally { toggle.disabled = false; }
    }
  }
  toggle.onclick = switchScene;
  engine.onchange = shift.onchange = event => {
    rpm.max = diesel() ? '6000' : '8000';
    speed.max = shift.value === 'R' ? 30 : scale();
    if (drive || tripSample) return update();
    speed.disabled = shift.value === 'P';
    if (speed.disabled || (event.target === shift && shift.value === 'R')) speed.value = 0;
    speed.oninput();
  };
  speed.oninput = () => {
    stopTest();
    const ratio = shift.value === 'R' ? 139 : [0, 139, 86, 59, 43, 34, 27, 21][gear()];
    rpm.value = Math.max(820, speed.valueAsNumber * ratio);
    update();
  };
  rpm.oninput = () => { stopTest(); update(); };
  test.onclick = () => {
    if (tripSample) {
      stopRoute();
      return;
    }
    if (drive) {
      stopTest();
      update();
      return;
    }
    followDrive();
    const stream = drive = new EventSource('/j285/drive');
    test.textContent = 'Ferma prova';
    stream.onmessage = event => {
      if (stream !== drive) return;
      sample = JSON.parse(event.data);
      speed.value = sample.speed;
      rpm.value = sample.rpm;
      detail.oil = sample.oil;
      notice.textContent = sample.sweep < 1 ? 'Test lancette' : 'Dati simulati';
      if (sample.done) stopTest();
      update();
    };
    stream.onerror = () => {
      if (stream !== drive) return;
      stopTest();
      notice.textContent = 'Prova interrotta';
      update();
    };
  };
  function animate(timestamp) {
    // Sample the 31 atlas frames over half a second at any refresh rate.
    const step = Math.max(0, timestamp - lastFrame) / 500;
    lastFrame = timestamp;
    let moving = false;
    for (let i = 0; i < targets.length; i++) {
      const delta = targets[i] - detail.openings[i];
      if (Math.abs(delta) <= step) detail.openings[i] = targets[i];
      else {
        detail.openings[i] += Math.sign(delta) * step;
        moving = true;
      }
    }
    update();
    animation = moving ? requestAnimationFrame(animate) : null;
  }
  window.addEventListener('pagehide', () => {
    if (drive) stopTest();
    cancelAnimationFrame(animation);
    animation = null;
    detail.openings = targets.slice();
  });
  canvas.addEventListener('webglcontextlost', event => {
    event.preventDefault();
    if (draw && draw === webgl) failed('WebGL context lost');
    webgl = null;
  });
  // The telemetry page already owns scenario selection and the simulation clock.
  if (!telemetry) wheel.append(controls);
  return {
    renderer(state) {
      if (!graphics?.preferArm || !active || !draw || toggle.disabled) return;
      if (!state?.ready) {
        if (draw !== webgl) fallback('ESEL stopped');
        return;
      }
      const boot = state.generation ?? 1;
      if (boot !== armBoot && useArm(boot)) {
        prepare();
        update();
      }
    },
    trip(data) {
      if (!data && !tripSample) return;
      if (drive) stopTest();
      if (data && !tripSample) followDrive();
      tripSample = data;
      shift.disabled = speed.disabled = rpm.disabled = !!data;
      test.textContent = data ? 'Ferma giro' : 'Avvia prova';
      if (active) notice.textContent = data ? 'Percorso simulato' : 'Dati simulati';
      speed.value = data?.speed ?? 0;
      rpm.value = data?.rpm ?? 820;
      update();
    },
    press(code) {
      if (!active || !detail.page || !['ArrowUp','ArrowDown','Enter'].includes(code)) return false;
      const step = code === 'ArrowDown' ? 1 : -1;
      if (detail.page === 'board') {
        detail.progress = code === 'Enter' ? 0.7 : Math.min(1, Math.max(0, detail.progress - step / 20));
      } else if (code === 'Enter') {
        targets[part] = 1 - targets[part];
        if (!animation) {
          lastFrame = performance.now();
          animation = requestAnimationFrame(animate);
        }
      } else part = (part + step + parts.length) % parts.length;
      update();
      return true;
    },
    attach(surface, size, context, native) {
      if (layer.parentElement !== surface) surface.append(layer);
      large = size;
      nativePage = native;
      detail.context = context;
      const selected = ['BC','Audio','Phone','Navi'].indexOf(context);
      tabs.forEach((tab, i) => {
        if (i === selected) tab.setAttribute('aria-current', 'page');
        else tab.removeAttribute('aria-current');
      });
      if (requested) {
        requested = false;
        switchScene();
      } else {
        prepare();
        update();
      }
    }
  };
}
