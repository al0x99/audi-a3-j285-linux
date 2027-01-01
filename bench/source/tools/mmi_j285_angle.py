"""Offscreen execution of captured GLES commands using an installed ANGLE pair."""
from collections import defaultdict
import ctypes as C
from pathlib import Path
import struct
import zlib

U, I, F, P, S = C.c_uint, C.c_int, C.c_float, C.c_void_p, C.c_char_p
WIDTH, HEIGHT = 1920, 720
DEFAULT_LIBS = Path("/Applications/GitHub Desktop.app/Contents/Frameworks/"
                    "Electron Framework.framework/Versions/A/Libraries")


def signature(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype = result
    fn.argtypes = args
    return fn


def integers(*values):
    return (I * len(values))(*values)


class Angle:
    def __init__(self, path=DEFAULT_LIBS):
        self.gl = gl = C.CDLL(str(path/"libGLESv2.dylib"))
        self.egl = egl = C.CDLL(str(path/"libEGL.dylib"))
        signature(egl, "eglGetError", U)
        get = signature(egl, "eglGetProcAddress", P, S)
        proc = get(b"eglGetPlatformDisplayEXT")
        if not proc:
            raise RuntimeError("Missing eglGetPlatformDisplayEXT")
        platform = C.CFUNCTYPE(P, U, P, P)(proc)
        self.display = display = platform(0x3202, None, integers(0x3203, 0x3489, 0x3038))
        def check(value, step):
            if not value:
                raise RuntimeError(f"{step} failed, EGL error {egl.eglGetError():#x}")
            return value
        check(display, "ANGLE Metal")
        major, minor = I(), I()
        check(signature(egl, "eglInitialize", U, P, P, P)(
            display, C.byref(major), C.byref(minor)), "eglInitialize")
        check(signature(egl, "eglBindAPI", U, U)(0x30a0), "eglBindAPI")
        config, count = P(), I()
        attrs = integers(0x3033, 1, 0x3040, 0x40, 0x3024, 8, 0x3023, 8,
                         0x3022, 8, 0x3021, 8, 0x3025, 24, 0x3026, 8, 0x3038)
        check(signature(egl, "eglChooseConfig", U, P, P, P, I, P)(
            display, attrs, C.byref(config), 1, C.byref(count)) and count.value == 1, "eglChooseConfig")
        self.ctx = check(signature(egl, "eglCreateContext", P, P, P, P, P)(
            display, config, None, integers(0x3098, 3, 0x3038)), "eglCreateContext")
        self.surface = check(signature(egl, "eglCreatePbufferSurface", P, P, P, P)(
            display, config, integers(0x3057, WIDTH, 0x3056, HEIGHT, 0x3038)), "eglCreatePbufferSurface")
        check(signature(egl, "eglMakeCurrent", U, P, P, P, P)(
            display, self.surface, self.surface, self.ctx), "eglMakeCurrent")
        self.renderer = signature(gl, "glGetString", S, U)(0x1f01).decode()
        self.version = gl.glGetString(0x1f02).decode()
        self.egl_version = f"{major.value}.{minor.value}"
        signature(gl, "glGetError", U)
        signature(gl, "glReadPixels", None, I, I, I, I, U, U, P)

    def verify(self, step):
        error = self.gl.glGetError()
        if error:
            raise RuntimeError(f"GLES error {error:#x} after {step}")

    def pixels(self):
        buf = C.create_string_buffer(WIDTH*HEIGHT*4)
        self.gl.glReadPixels(0, 0, WIDTH, HEIGHT, 0x1908, 0x1401, buf)
        self.verify("glReadPixels")
        return buf.raw

    def close(self):
        self.egl.eglMakeCurrent(self.display, None, None, None)
        signature(self.egl, "eglDestroySurface", U, P, P)(self.display, self.surface)
        signature(self.egl, "eglDestroyContext", U, P, P)(self.display, self.ctx)
        signature(self.egl, "eglTerminate", U, P)(self.display)


def png(pixels, *, top_down=False):
    """Encode the RGB channels of a 1920x720 GL or scanout buffer."""
    if len(pixels) != WIDTH*HEIGHT*4:
        raise ValueError("Wrong plane size")
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag+data))
    buf = bytearray(WIDTH*HEIGHT*3)
    buf[::3], buf[1::3], buf[2::3] = pixels[0::4], pixels[1::4], pixels[2::4]
    stride = WIDTH*3
    rows = range(HEIGHT) if top_down else reversed(range(HEIGHT))
    raw = b"".join(b"\0" + buf[y*stride:(y+1)*stride] for y in rows)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", WIDTH,HEIGHT,8,2,0,0,0))
            + chunk(b"IDAT", zlib.compress(raw, 4)) + chunk(b"IEND", b""))


def words(data):
    return struct.unpack(f"<{len(data)//4}I", data)


class Renderer:
    """Map original object IDs and uniform locations onto the host GLES context."""
    SIMPLE = {
        "glActiveTexture": "u", "glPixelStorei": "ui", "glTexParameteri": "uui",
        "glTexStorage2D": "uiuii", "glBlendFunc": "uu", "glEnable": "u", "glDisable": "u",
        "glDepthFunc": "u", "glDepthMask": "b", "glColorMask": "bbbb", "glClear": "u",
        "glDisableVertexAttribArray": "u", "glEnableVertexAttribArray": "u",
        "glViewport": "iiii", "glScissor": "iiii", "glStencilOp": "uuu",
        "glStencilFunc": "uiu", "glCullFace": "u", "glReadBuffer": "u", "glGenerateMipmap": "u",
        "glDrawArrays": "uii", "glFlush": "", "glFinish": "",
    }
    OBSERVE = {"glGetIntegerv", "glGetFloatv", "glGetActiveUniform", "glGetActiveAttrib",
               "glGetProgramiv", "glGetError"}
    KINDS = ("Buffers", "Textures", "Framebuffers", "VertexArrays", "Renderbuffers")

    def __init__(self, angle, sources):
        self.angle = angle
        gl = self.gl = angle.gl
        self.objects = {kind: {0:0} for kind in self.KINDS}
        self.programs, self.uniforms, self.mapping = {0:0}, {}, {}
        self.sources = defaultdict(set)
        self.attributes = defaultdict(dict)
        self.inactive = []
        self.program = self.vao = self.vbo = self.draws = self.linked = 0
        self.ebo = defaultdict(int)
        self.alignment = 4
        for _, _, vs, fs, blob in sources:
            self.sources[blob].add((vs, fs))
        specs = {
            "glCreateProgram": "u", "glCreateShader": "uu", "glShaderSource": "vuipp",
            "glCompileShader": "vu", "glGetShaderiv": "vuup", "glGetProgramiv": "vuup",
            "glGetShaderInfoLog": "vuipp", "glGetProgramInfoLog": "vuipp",
            "glAttachShader": "vuu", "glDeleteShader": "vu", "glUseProgram": "vu",
            "glBindAttribLocation": "vuus", "glLinkProgram": "vu",
            "glGetUniformLocation": "ius", "glGetAttribLocation": "ius",
            "glBindTexture": "vuu", "glBindBuffer": "vuu", "glBindVertexArray": "vu",
            "glBindFramebuffer": "vuu", "glBindRenderbuffer": "vuu", "glDrawBuffers": "vip",
            "glFramebufferTexture2D": "vuuuui", "glCheckFramebufferStatus": "uu",
            "glBufferData": "vuzpu", "glBufferSubData": "vuzzp",
            "glVertexAttribPointer": "vuiubip", "glDrawElements": "vuiup",
            "glTexSubImage2D": "vuiiiiiuup", "glCompressedTexSubImage2D": "vuiiiiuiip",
            "glClearColor": "vffff", "glUniform1f": "vif", "glUniform1i": "vii",
        }
        for kind in self.KINDS:
            specs["glGen"+kind] = specs["glDelete"+kind] = "vip"
        for k in range(1,5):
            for t in ("fv","iv"):
                specs[f"glUniform{k}{t}"] = "viip"
            if k >= 2:
                specs[f"glUniformMatrix{k}fv"] = "viibp"
        specs.update({n: "v"+t for n,t in self.SIMPLE.items()})
        types = {"p":P, "v":None, "u":U, "i":I, "s":S, "f":F, "b":C.c_ubyte, "z":C.c_ssize_t}
        for name, fmt in specs.items():
            signature(gl, name, *(types[ch] for ch in fmt))
        temp = U()
        gl.glGenBuffers(1, C.byref(temp))
        self.temporary = temp.value
        angle.verify("set up")

    def inspect(self, calls):
        for c in calls:
            if c.name == "glGetAttribLocation" and c.value is not None and c.value < 16:
                self.attributes[c.args[0]][c.data] = c.value

    def link(self, guest, blob):
        gl = self.gl
        choices = self.sources.get(blob)
        if not choices or len(choices) != 1:
            raise ValueError(f"Unmatched or ambiguous program {guest}")
        vs, fs = next(iter(choices))
        program = self.programs[guest]
        def checked(obj, what, typ):
            status = I()
            getattr(gl, f"glGet{typ}iv")(obj, what, C.byref(status))
            if status.value != 1:
                log = C.create_string_buffer(8192)
                getattr(gl, f"glGet{typ}InfoLog")(obj, len(log), None, log)
                raise RuntimeError(f"Failed {typ} in {guest}: {log.value.decode(errors='replace')}")
        for stage, source in ((0x8b31, vs),(0x8b30, fs)):
            shader = gl.glCreateShader(stage)
            text = S(source)
            gl.glShaderSource(shader, 1, C.byref(text), None)
            gl.glCompileShader(shader)
            checked(shader, 0x8b81, "Shader")
            gl.glAttachShader(program, shader)
            gl.glDeleteShader(shader)
        for name, index in self.attributes[guest].items():
            gl.glBindAttribLocation(program, index, name)
        gl.glLinkProgram(program)
        checked(program, 0x8b82, "Program")
        self.linked += 1

    def upload(self, c):
        a, data = c.args, c.data
        w, h, fmt, typ = a[4:8]
        channels = {0x1903:1, 0x8227:2, 0x1907:3, 0x1908:4, 0x80e1:4}[fmt]
        row = w * channels
        step = (row+self.alignment-1) & -self.alignment
        if typ != 0x1401 or h < 1 or len(data) != (h-1)*step + row:
            raise ValueError(f"Texture bytes or format mismatch on {c.index}")
        self.gl.glTexSubImage2D(*a[:8], data)

    def uniform(self, c):
        a, name = c.args, c.name
        key = I(a[0]).value
        if key == -1:
            return
        loc = self.uniforms[self.program,key]
        if name == "glUniform1i":
            self.gl.glUniform1i(loc, a[1])
        elif name == "glUniform1f":
            if c.data != struct.pack("<I", c.xmm[0]):
                raise ValueError("Inconsistent x86 floating point argument")
            self.gl.glUniform1f(loc, struct.unpack("<f", c.data)[0])
        else:
            matrix = name.startswith("glUniformMatrix")
            dim = int(name[15 if matrix else 9])
            if not (1 <= dim <= 4 and name.endswith(("iv","fv"))) or len(c.data) != (
                    4*a[1]*dim*(dim if matrix else 1)):
                raise ValueError("Invalid uniform payload")
            if matrix:
                getattr(self.gl, name)(loc, a[1], a[2], c.data)
            else:
                getattr(self.gl, name)(loc, a[1], c.data)

    def execute(self, c):
        gl, name, a, data = self.gl, c.name, c.args, c.data
        if data is None or c.value is None or c.output is None:
            raise ValueError(f"Incomplete call {c.index} {name}")
        if name in self.OBSERVE:
            return
        if name in self.SIMPLE:
            getattr(gl, name)(*a[:len(self.SIMPLE[name])])
            if name == "glDrawArrays":
                self.draws += 1
            if name == "glPixelStorei" and a[0] == 0xcf5:
                if a[1] not in (1,2,4,8):
                    raise ValueError("Invalid pixel alignment")
                self.alignment = a[1]
        elif name == "glCreateProgram":
            self.programs[c.value] = gl.glCreateProgram()
        elif name == "glProgramBinary":
            self.link(a[0], data)
        elif name == "glGetUniformLocation":
            if not data.endswith(b"\0"):
                raise ValueError(f"Incomplete uniform name at {c.index}")
            loc = gl.glGetUniformLocation(self.programs[a[0]], data)
            self.uniforms[a[0], I(c.value).value] = loc
            if loc < 0 <= I(c.value).value:
                # GLES ignores writes to -1. Record every host-only optimization.
                self.inactive.append((a[0], data[:-1].decode()))
            elif I(c.value).value < 0 <= loc:
                raise ValueError(f"Host-only active uniform {a[0]} {data!r}")
        elif name == "glGetAttribLocation":
            if gl.glGetAttribLocation(self.programs[a[0]], data) != I(c.value).value:
                raise ValueError(f"Attribute location mismatch {a[0]} {data!r}")
        elif name == "glUseProgram":
            self.program = a[0]
            gl.glUseProgram(self.programs[self.program])
        elif name.startswith("glUniform"):
            self.uniform(c)
        elif name.startswith("glGen") and name[5:] in self.objects:
            if len(c.output) != 4*a[0] or a[0] > 65536:
                raise ValueError("Invalid object output")
            ids = (U*a[0])()
            getattr(gl, name)(a[0], ids)
            self.objects[name[5:]].update(zip(words(c.output), ids, strict=True))
        elif name.startswith("glDelete") and name[8:] in self.objects:
            if len(data) != 4*a[0] or a[0] > 65536:
                raise ValueError("Invalid object input")
            ids = self.objects[name[8:]]
            getattr(gl, name)(a[0], (U*a[0])(*(ids.pop(i) for i in words(data))))
        elif name == "glBindVertexArray":
            self.vao = a[0]
            gl.glBindVertexArray(self.objects["VertexArrays"][a[0]])
        elif name in ("glBindBuffer", "glBindTexture", "glBindFramebuffer", "glBindRenderbuffer"):
            if name == "glBindBuffer":
                if a[0] == 0x8892:
                    self.vbo = a[1]
                elif a[0] == 0x8893:
                    self.ebo[self.vao] = a[1]
                else:
                    raise ValueError("Unsupported buffer type")
            getattr(gl, name)(a[0], self.objects[name[6:]+"s"][a[1]])
        elif name == "glTexSubImage2D":
            self.upload(c)
        elif name == "glFramebufferTexture2D":
            gl.glFramebufferTexture2D(*a[:3], self.objects["Textures"][a[3]], a[4])
        elif name == "glDrawBuffers":
            if len(data) != a[0]*4:
                raise ValueError("Truncated draw buffer list")
            gl.glDrawBuffers(a[0], data)
        elif name == "glCheckFramebufferStatus":
            if gl.glCheckFramebufferStatus(a[0]) != c.value or c.value != 0x8cd5:
                raise ValueError("Framebuffer completeness mismatch")
        elif name == "glBufferData":
            if (a[2] and len(data) != a[1]) or a[1] > 64 << 20:
                raise ValueError("Invalid buffer upload")
            gl.glBufferData(*a[:2], data or None, a[3])
        elif name == "glMapBufferRange":
            if a[3] & 2 == 0 or not c.value:
                raise ValueError("Unexpected map result or flags")
            self.mapping[a[0]] = a[1:3]
        elif name == "glUnmapBuffer":
            offset, length = self.mapping.pop(a[0])
            if len(data) != length or not c.value:
                raise ValueError("Missing or invalid mapped buffer")
            gl.glBufferSubData(a[0], offset, length, data)
        elif name == "glClearColor":
            if data != struct.pack("<4I", *c.xmm):
                raise ValueError("Clear color differs from XMM registers")
            gl.glClearColor(*struct.unpack("<4f",data))
        elif name == "glVertexAttribPointer":
            if not self.vbo or a[5] > 64 << 20:
                raise ValueError("Vertex data is not in the captured buffer")
            gl.glVertexAttribPointer(*a[:6])
        elif name == "glDrawElements":
            if not self.ebo[self.vao]:
                if len(data) != a[1] * {0x1401:1,0x1403:2,0x1405:4}[a[2]]:
                    raise ValueError("Invalid client index data")
                gl.glBindBuffer(0x8893, self.temporary)
                gl.glBufferData(0x8893, len(data), data, 0x88e0)
                gl.glDrawElements(*a[:3], None)
                gl.glBindBuffer(0x8893, 0)
            else:
                if a[3] > 64 << 20:
                    raise ValueError("Invalid element offset")
                gl.glDrawElements(*a[:4])
            self.draws += 1
        else:
            raise ValueError(f"Unsupported operation {name}")
        self.angle.verify(f"{c.index} {name}")
