// Numeric ESEL expressions from the hash-pinned display scenes. This is the
// small register instruction subset used by their Lua 5.1 single-precision
// chunks, with no global environment, writable code, objects, imports or I/O.
// Instruction layout: https://www.lua.org/source/5.1/lopcodes.h.html
const f32 = Math.fround;
const mix = (a, b, t) => f32(a + (b - a) * t);

function invoke(name, values, args) {
  const [x, y, z] = args;
  switch (name) {
    case 'inFloat': case 'inInt': case 'inFloat3': case 'inFloat4':
      if (!Object.hasOwn(values, x)) throw Error('Missing ESEL input ' + x);
      return values[x];
    case 'outFloat': case 'outFloat2': case 'outFloat3': case 'outFloat4': case 'outInt': case 'outBool':
      values[x] = args.length === 2 ? Number(y) : args.slice(1);
      return;
    case 'clamp': return Math.max(y, Math.min(z, x));
    case 'lerp': return args.length === 3 ? mix(x, y, z) :
      args.slice(0, 4).map((a, i) => mix(a, args[i + 4], args[8]));
    case 'min': return Math.min(x, y);
    case 'max': return Math.max(x, y);
    case 'floor': return Math.floor(x);
    case 'ceil': return Math.ceil(x);
    case 'abs': return Math.abs(x);
    case 'sin': return f32(Math.sin(x));
    default: throw Error('Unknown ESEL operation ' + name);
  }
}

export function expression(chunk) {
  const view = new DataView(chunk.buffer, chunk.byteOffset, chunk.byteLength);
  const u32 = at => view.getUint32(at, true);
  if (u32(0) !== 0x61754c1b || u32(4) !== 0x04010051 || u32(8) !== 0x00040408) {
    throw Error('Unsupported ESEL expression');
  }
  const header = 20 + u32(12), size = u32(header + 12);
  if (size > 1024 || header + 20 + size * 4 > chunk.length) throw Error('Invalid ESEL expression');
  const code = Array.from({length: size}, (_, n) => {
    const op = u32(header + 16 + n * 4);
    return {op: op & 63, a: (op >>> 6) & 255, b: op >>> 23, c: (op >>> 14) & 511, bx: op >>> 14};
  });
  const table = header + 16 + size * 4;
  const constants = [], decoder = new TextDecoder();
  let at = table + 4;
  for (let i = 0; i < u32(table); i++) {
    const type = view.getUint8(at++);
    if (type === 3) {
      constants.push(view.getFloat32(at, true));
      at += 4;
    } else if (type === 4) {
      const length = u32(at);
      at += 8;
      constants.push(decoder.decode(chunk.subarray(at, at + length - 1)));
      at += length;
    } else throw Error('Invalid ESEL constant');
  }
  return function execute(values) {
    const registers = new Array(chunk[header + 11]);
    const read = index => index >= 256 ? constants[index - 256] : registers[index];
    for (let pc = 0; pc < size;) {
      const {op, a, b, c, bx} = code[pc++];
      switch (op) {
        case 0: registers[a] = registers[b]; break;
        // GETGLOBAL operates exclusively on symbolic ESEL port and operator names.
        case 1: case 5: registers[a] = constants[bx]; break;
        case 2: registers[a] = Boolean(b); if (c) pc++; break;
        case 12: registers[a] = f32(read(b) + read(c)); break;
        case 13: registers[a] = f32(read(b) - read(c)); break;
        case 14: registers[a] = f32(read(b) * read(c)); break;
        case 15: registers[a] = f32(read(b) / read(c)); break;
        case 18: registers[a] = -registers[b]; break;
        case 22:
          // All the display expressions are acyclic.
          if (bx < 131071) throw Error('Unexpected backwards jump');
          pc += bx - 131071;
          break;
        case 23: if ((read(b) === read(c)) !== Boolean(a)) pc++; break;
        case 24: if ((read(b) < read(c)) !== Boolean(a)) pc++; break;
        case 25: if ((read(b) <= read(c)) !== Boolean(a)) pc++; break;
        case 28: {
          const result = invoke(registers[a], values, registers.slice(a + 1, a + b));
          if (c === 2) registers[a] = result;
          else if (c > 2) for (let i = 0; i < c - 1; i++) registers[a + i] = result[i];
          break;
        }
        case 30: return values;
        default: throw Error('Unknown ESEL opcode ' + op);
      }
    }
    throw Error('Missing ESEL return');
  };
}
