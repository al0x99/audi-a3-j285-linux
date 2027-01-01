/* Run original J285 scene graphs with the P3853 ARM64 runtime. This program
 * is independent of the GHS display plane. No PC graphics enter the guest. */
#include "mmi_esel_arm.h"

/* One EGL pbuffer stands in for the displayable and window. ESEL's external
 * window uses the native backbuffer as a GL framebuffer name while drawing.
 * The current EGL surface has framebuffer 0. */
static void *display, *configGL, *surface, *context;
#define GL_CHECK(x)                                                                                    \
    do {                                                                                               \
        if (!(x)) {                                                                                    \
            info("EGL error %s (%x)", #x, eglGetError());                                              \
            return 0;                                                                                  \
        }                                                                                              \
    } while (0)
static int start_egl(void)
{
    display = eglGetDisplay(0);
    int major, minor, n;
    GL_CHECK(eglInitialize(display, &major, &minor));
    /* Pbuffer, GLES, RGBA8, 24-bit depth, 8-bit stencil. */
    const int attrs[] = {0x3033, 1,      0x3040, 4,      0x3024, 8,      0x3023, 8,     0x3022,
                         8,      0x3021, 8,      0x3025, 24,     0x3026, 8,      0x3038};
    GL_CHECK(eglChooseConfig(display, attrs, &configGL, 1, &n) && n);
    const int rect[] = {0x3057, WIDTH, 0x3056, HEIGHT, 0x3038};
    GL_CHECK((surface = eglCreatePbufferSurface(display, configGL, rect)));
    const int ctx[] = {0x3098, 3, 0x3038};
    GL_CHECK((context = eglCreateContext(display, configGL, 0, ctx)));
    GL_CHECK(eglMakeCurrent(display, surface, surface, context));
    info("EGL %d.%d %s %s", major, minor, glGetString(0x1f02), glGetString(0x1f01));
    return 1;
}
int dint_create_context(void *cfg, void **out, void *share)
{
    if (!out || cfg != configGL || share || !context)
        return -1;
    *out = context;
    return 0;
}
int dint_make_current(void *draw, void *ctx)
{
    if (draw && draw != surface)
        return -1;
    if (ctx && ctx != context)
        return -1;
    return eglMakeCurrent(display, ctx ? draw : 0, ctx ? draw : 0, ctx) ? 0 : -1;
}
extern unsigned eglDestroyContext(void *, void *);
int dint_destroy_context(void *ctx)
{
    if (ctx != context)
        return -1;
    return eglDestroyContext(display, ctx) ? 0 : -1;
}

static void *engine, *manager;
static void *allocate(size_t size)
{
    void *p = calloc(1, size);
    if (!p)
        _exit(2);
    return p;
}

static int setup(void)
{
    if (strcmp(version(), "2.210_0") || !start_egl())
        return 0;
    engine = instance();
    if (!engine)
        return 0;
    void *options = allocate(0x80);
    cfg(options);
    *(unsigned *)options = 2; /* GLES3, including text and offscreen passes. */
    void *platform = allocate(0x30);
    m_platform(platform);
    void *window_params = allocate(0xc0);
    w_params(window_params);
    ((unsigned *)window_params)[1] = 2; /* CExternalWindow */
    void *window = new_window(platform, window_params);
    if (!window)
        return 0;
    w_handle(window, surface);
    w_back(window, configGL);
    w_resize(window, WIDTH, HEIGHT);
    void *context_params = allocate(0x30);
    c_params(context_params);
    ((unsigned *)context_params)[1] = 0; /* CContextGL */
    ((void **)context_params)[3] = window;
    void *gl = new_context(platform, context_params);
    if (!gl)
        return 0;
    w_back(window, 0);
    ((void **)options)[1] = window;
    ((void **)options)[2] = gl;
    if (!init(engine, options))
        return 0;
    manager = ((void **)engine)[0x98 / sizeof(void *)];
    return manager != 0;
}
static Name key(const char *name)
{
    return (Name){name, strlen(name), {0}};
}

typedef struct {
    void *result, *project, *job, *pass;
} Scene;
typedef struct {
    uint8_t synchronous, reserved[27];
    int32_t flags;
    uint64_t unused;
    void *project;
    int16_t version, limit;
} ReaderOptions;
_Static_assert(sizeof(ReaderOptions) == 56 && offsetof(ReaderOptions, project) == 40,
               "Invalid ESEL options layout");

static int load_scene(Scene *scene, const char *path)
{
    scene->project = register_project(manager, path);
    if (!scene->project)
        return 0;
    void *file = fopen(path, "rb");
    if (!file)
        return 0;
    const unsigned limit = 16u << 20;
    unsigned char *data = allocate(limit);
    unsigned len = fread(data, 1, limit, file);
    fclose(file);
    if (len >= limit || len < 24)
        return 0;
    ReaderOptions options = {
        .synchronous = 1, .flags = -1, .project = scene->project, .version = 13, .limit = -1};
    void *reader = allocate(0x110);
    reader_init(reader);
    int status = readscene(reader, engine, data, len, &scene->result, &options);
    reader_destroy(reader);
    free(reader);
    free(data);
    if (status != 1 || !scene->result || ((void **)scene->result)[1] != scene->project)
        return 0;
    Name pass = key("Preview Renderpass"), job = key("RenderJob GL");
    scene->pass = pass_by_name(manager, &pass, scene->project);
    if (!scene->pass) {
        pass = key("sl_onscreen_renderpass");
        scene->pass = pass_by_name(manager, &pass, scene->project);
    }
    scene->job = lookup(manager, &job, scene->project);
    return scene->pass && scene->job;
}

/* Every field is resolved by name and checked against its property container.
 * These are application inputs in guest memory. Asset bytes stay read-only. */
typedef struct {
    void *definition, *container, *data;
} Property;

static Property property(void *obj, const char *label, int pass, unsigned size)
{
    void *def = 0, *ct = 0;
    if (obj && (pass ? get_pass_prop : get_prop)(obj, label, &def, &ct) && def && ct && *(void **)ct) {
        unsigned n = ((unsigned *)ct)[2], pos = field_offset(def);
        if (n >= size && pos <= n - size)
            return (Property){def, ct, *(char **)ct + pos};
    }
    info("Missing property %s", label);
    _exit(4);
}

static void number(void *obj, const char *name, float value)
{
    Property p = property(obj, name, 0, 4);
    *(float *)p.data = value;
    dirty(p.container, p.definition);
}

static void integer(void *obj, const char *name, int value)
{
    Property p = property(obj, name, 0, 4);
    *(int *)p.data = value;
    dirty(p.container, p.definition);
}

static void clear_color(Scene *scene)
{
    Property p = property(scene->pass, "clearcolor", 1, 16);
    memset(p.data, 0, 16);
    dirty(p.container, p.definition);
}

static void *input(Scene *scene, const char *label)
{
    Name name = key(label);
    return expression(manager, &name, scene->project);
}

static Scene car, tubes, digital, sedan, tabs, board, status, logo;
static void *tab, *bar, *compass, *oil, *welcome;
static void *outline[2];
static void *panel, *speedo, *gearbox;

static int use_classic_camera(Scene *scene, Scene *source)
{
    const size_t camera = 0x70 / sizeof(void *);
    if (!((void **)source->pass)[camera] || ((void **)scene->pass)[camera])
        return 0;
    ((void **)scene->pass)[camera] = ((void **)source->pass)[camera];
    ((unsigned char *)scene->pass)[0x90] = 1;
    return 1;
}

static int load_instruments(void)
{
    if (!load_scene(&car, "/A3_Sportback_CarOutline.esel") ||
        !load_scene(&tubes, "/AU651_Tubes.esel") || !load_scene(&digital, "/DigitalDisplays.esel"))
        return 0;
    /* The classic scene ships without a preview camera. Reuse the 1920x720
     * default camera from the companion scene for the life of both passes. */
    if (!use_classic_camera(&tubes, &car))
        return 0;
    clear_color(&tubes);
    clear_color(&digital);
    panel = input(&tubes, "t_interface_EselExpression");
    speedo = input(&digital, "DSP_controls");
    gearbox = input(&digital, "GIA_controls");
    if (!panel || !speedo || !gearbox)
        return 0;
    number(panel, "t_Engine_States", 2);
    number(panel, "t_hybrid", 0);
    number(panel, "t_ACC_set", 0);
    number(panel, "t_ACC_ring_active", 0);
    number(panel, "t_GRA_set", 0);
    number(panel, "t_GRA_active", 0);
    number(panel, "t_pacc_active", 0);
    number(panel, "t_LIM_set", 0);
    number(panel, "t_LIM_active", 0);
    number(panel, "t_LIM_proportionalSpeed", 1);
    number(panel, "t_needle_trail_rpm", 0);
    number(panel, "t_show_2nd_speedo", 0);
    integer(panel, "t_LIM_visible", 0);
    integer(panel, "t_ACC_visible", 0);
    integer(panel, "t_GRA_visible", 0);
    void *global = input(&digital, "global_controls");
    if (!global)
        return 0;
    number(global, "dsp_shadow_opacity", 0);
    number(global, "gear_shadow_opacity", 0);
    number(gearbox, "gear_SBW_state", 0);
    number(gearbox, "showGear", 1);
    number(gearbox, "shiftRec", 0);
    number(gearbox, "startStop_state", 0);
    if (!load_scene(&sedan, "/A3_Limo_CarOutline.esel") || !load_scene(&tabs, "/TabBar.esel") ||
        !load_scene(&status, "/StatusBar.esel") || !load_scene(&board, "/BoardComputer.esel") ||
        !load_scene(&logo, "/Logo.esel"))
        return 0;
    clear_color(&car);
    clear_color(&sedan);
    clear_color(&status);
    clear_color(&tabs);
    clear_color(&board);
    clear_color(&logo);
    tab = input(&tabs, "tabBar_control");
    bar = input(&board, "consumptionBar_phev_bc");
    compass = input(&board, "kompass_control");
    oil = input(&status, "Bar_controls");
    welcome = input(&logo, "Logo_control");
    outline[0] = input(&car, "co_animControls_EselExpression");
    outline[1] = input(&sedan, "co_animControls_EselExpression");
    if (!tab || !bar || !compass || !oil || !welcome || !outline[0] || !outline[1])
        return 0;
    number(tab, "date", 0);
    number(tab, "text_fade", 1);
    number(tab, "welcome", 1);
    number(tab, "tabFill", 1);
    number(tab, "emptyBar", 0);
    number(tab, "r_active", 0);
    const int widths[] = {160, 0, 0, 164, 188, 0, 176};
    for (unsigned i = 0; i < 7; i++) {
        char length[] = "tab1_length";
        length[3] = '1' + i;
        number(tab, length, widths[i]);
    }
    number(oil, "oilBar_unit", 0);
    number(oil, "invalid", 0);
    number(oil, "oilBar_progress", 0);
    integer(bar, "unitID", 2);
    integer(bar, "hide_arrow", 0);
    number(welcome, "logo_sport", 0);
    for (int i = 0; i < 2; i++) {
        number(outline[i], "co_loadingPlug", 0);
        number(outline[i], "co_derivate", i ? 24 : 22);
        integer(outline[i], "co_outline1_vis", 1);
        integer(outline[i], "co_outline2_vis", 0);
    }
    return 1;
}

typedef struct {
    uint16_t speed, rpm;
    uint8_t gear, mode;
    uint16_t compact, diesel, scale, sweep;
    uint16_t section, page, oil, heading, consumption, openings[6];
} Sample;

_Static_assert(sizeof(Sample) == 36, "Invalid sample size");

static int set_instruments(Sample s)
{
    unsigned limit = s.diesel ? 6000 : 8000;
    if (s.diesel > 1 || s.compact > 1 || s.gear > 7 || s.sweep > 1000 ||
        (s.mode && (s.mode < 11 || s.mode > 16 || (s.mode >= 14) != (s.gear != 0))) ||
        (s.scale != 280 && s.scale != 300) || s.speed > s.scale || s.rpm > limit || s.section > 3 ||
        s.page > 3 || s.oil > 180 || s.heading > 3600 || s.consumption > 1000)
        return 0;
    for (int i = 0; i < 6; i++)
        if (s.openings[i] > 1000)
            return 0;
    unsigned split = s.scale == 280 ? 120 : 100;
    float degrees =
        (s.speed < split ? s.speed : split) * 1.25f + (s.speed > split ? s.speed - split : 0) * 0.625f;
    number(panel, "t_morph", s.compact);
    integer(panel, "t_scale_id", s.scale == 280 ? 2 : 1);
    number(panel, "t_vehicleType", s.diesel ? 0 : 1);
    number(panel, "t_activeTubes", s.sweep / 1000.f);
    number(panel, "t_speed_digital", s.speed);
    number(panel, "t_proportionalSpeed", (55.f + degrees) / 360);
    number(panel, "t_proportionalRPM", (55.f + 250.f * s.rpm / limit) / 360);
    number(speedo, "dsp_Speed", s.speed);
    number(speedo, "GB", s.compact);
    number(gearbox, "current_gear", s.gear);
    number(gearbox, "gearMode", s.mode ? s.mode : (s.gear ? 14 : 11));
    number(gearbox, "GB", s.compact);
    number(oil, "oilBar_digit", s.oil);
    number(tab, "m_navmap_active", s.section == 3);
    const int tab_ids[] = {1, 4, 5, 7};
    for (int i = 1; i <= 8; i++) {
        char active[] = "tab1_active", line[] = "tab1_line";
        active[3] = line[3] = '0' + i;
        number(tab, active, i == tab_ids[s.section]);
        number(tab, line, i == tab_ids[s.section] ? 0 : -1);
    }
    if (s.section == 3 && s.heading < 3600)
        number(compass, "angle", s.heading / 3600.f);
    if (s.page == 3)
        number(bar, "progress", s.consumption / 1000.f);
    if (s.page && s.sweep < 1000) {
        number(welcome, "welcome", s.sweep < 250 ? s.sweep / 250.f : 1);
        number(welcome, "logo_blend", s.sweep > 750 ? (1000 - s.sweep) / 250.f : 1);
    } else if (s.page == 1 || s.page == 2) {
        const char *names[] = {"co_leftDoorTime",       "co_rightDoorTime", "co_rear_leftDoorTime",
                               "co_rear_rightDoorTime", "co_hoodTime",      "co_hatchTime"};
        for (int i = 0; i < 6; i++)
            number(outline[s.page - 1], names[i], s.openings[i] / 1000.f);
    }
    return 1;
}

/* RGBA rows have the unfiltered PNG prefix. Convert the OpenGL origin and
 * match the display positions of the P3853 PC shell, including compact VIEW. */
static unsigned char rows[HEIGHT][1 + PIXEL_BYTES * WIDTH];
static uint32_t pixels[HEIGHT][WIDTH];
static unsigned char payload[sizeof(rows) + 8192];

static void stamp(int x, int y, int width, int height, int dx, int dy)
{
    for (int i = 0; i < height; i++)
        memcpy(rows[dy + i] + 1 + PIXEL_BYTES * dx, &pixels[HEIGHT - 1 - y - i][x],
               PIXEL_BYTES * width);
}

static void readout(int x, int y, int width, int height, int cx, int cy, int scale)
{
    int w = width * scale / 100, h = height * scale / 100;
    for (int j = 0; j < h; j++)
        for (int i = 0; i < w; i++) {
            uint32_t color = pixels[HEIGHT - 1 - y - j * height / h][x + i * width / w];
            if (color >> 24)
                memcpy(&rows[cy - h / 2 + j][1 + PIXEL_BYTES * (cx - w / 2 + i)], &color, 4);
        }
}
static unsigned draw(Scene *scene)
{
    frame_render(engine, scene->job);
    glBindFramebuffer(0x8d40, 0);
    glReadPixels(0, 0, WIDTH, HEIGHT, 0x1908, 0x1401, pixels); /* GL_RGBA, GL_UNSIGNED_BYTE */
    if (glGetError())
        return 0;
    return frame_count(engine, scene->job);
}

typedef struct {
    uint32_t size, tube_nodes, digit_nodes;
} Frame;

/* The instrument package contains independent scenes. Its preview passes also
 * include secondary readouts for other layouts. Composite just the selected
 * widgets, in output coordinates of the PC display. */
static int widgets(Sample s)
{
    if (!draw(&tabs))
        return 0;
    stamp(616, 70, 688, 72, 616, 70);
    if (!draw(&status))
        return 0;
    readout(230, 586, 180, 38, 960, 657, 140);
    if (s.page && s.sweep < 1000) {
        if (!draw(&logo))
            return 0;
        readout(725, 150, 470, 386, 960, 361, 100);
    } else if (s.page == 1 || s.page == 2) {
        if (!draw(s.page == 1 ? &car : &sedan))
            return 0;
        readout(252, 237, 246, 226, 960, 358, 150);
    } else if (s.page == 3) {
        if (!draw(&board))
            return 0;
        readout(700, 278, 400, 85, 960, 358, 120);
    } else if (s.section == 3 && s.heading < 3600) {
        if (!draw(&board))
            return 0;
        readout(1346, 406, 38, 40, 1130, 657, 140);
    }
    return 1;
}

static Frame render(Sample s)
{
    Frame hh = {0};
    if (!set_instruments(s))
        return hh;
    frame_begin(engine);
    hh.tube_nodes = draw(&tubes);
    if (s.compact) {
        memset(rows, 0, sizeof(rows));
        stamp(190, 185, 370, 370, 137, 319);
        stamp(1360, 185, 370, 370, 1413, 319);
    } else {
        stamp(0, 0, WIDTH, HEIGHT, 0, 0);
    }
    hh.digit_nodes = draw(&digital);
    int x = s.compact ? 322 : 375, y = s.compact ? 505 : 371;

    /* Only these two strips carry the active gear and primary speed. The
     * independent secondary display, shift advice and PRND stay outside. */
    readout(222, s.compact ? 534 : 544, 200, 88, x, y, 100);
    readout(986, 257, 208, 88, WIDTH - x, y, s.compact ? 70 : 100);
    int complete = widgets(s);
    frame_end(engine);
    if (!complete || !hh.tube_nodes || !hh.digit_nodes || glGetError())
        return hh;
    unsigned long bytes = sizeof(payload);
    if (compress2(payload, &bytes, (unsigned char *)rows, sizeof(rows), 1) == 0)
        hh.size = bytes;
    return hh;
}

static int transfer(int fd, void *v, size_t n, int sending)
{
    char *p = v;
    while (n) {
        long chunk = sending ? write(fd, p, n) : read(fd, p, n);
        if (chunk <= 0)
            return 0;
        p += chunk;
        n -= chunk;
    }
    return 1;
}

/* Optional bench stimuli. The two positions use the classic instrument
 * sweep, not a calibration in road speed or engine revolutions. */
static int set_preview_inputs(Scene *scene, const char *point)
{
    if (strlen(point) != 3 || point[0] < '0' || point[0] > '2' ||
        point[1] < '0' || point[1] > '2' || (point[2] != '0' && point[2] != '1'))
        return 0;
    void *control = input(scene, "t_interface_EselExpression");
    if (!control)
        return 0;
    number(control, "t_Engine_States", 2);
    number(control, "t_activeTubes", 1);
    number(control, "t_morph", point[2] - '0');
    number(control, "t_proportionalSpeed", (55.f + 125.f * (point[0] - '0')) / 360.f);
    number(control, "t_proportionalRPM", (55.f + 125.f * (point[1] - '0')) / 360.f);
    return 1;
}

/* An offline export has its own guest and a single render pass. Retain the
 * whole GL surface. Without a test point all scene inputs stay at default. */
static int preview(const char *path, const char *point)
{
    Scene scene = {0};
    if (!load_scene(&scene, path))
        return 4;
    int borrowed = !strcmp(path, "/AU651_Tubes.esel");
    if (borrowed && (!load_scene(&car, "/A3_Sportback_CarOutline.esel") ||
                     !use_classic_camera(&scene, &car)))
        return 4;
    if (*point && !set_preview_inputs(&scene, point))
        return 4;
    clear_color(&scene);
    frame_begin(engine);
    unsigned nodes = draw(&scene);
    frame_end(engine);
    if (!nodes || glGetError())
        return 5;
    stamp(0, 0, WIDTH, HEIGHT, 0, 0);
    unsigned long bytes = sizeof(payload);
    if (compress2(payload, &bytes, (unsigned char *)rows, sizeof(rows), 1))
        return 5;
    uint32_t header[] = {bytes, nodes, borrowed};
    int fd = open("/dev/vport0p1", 1);
    if (fd < 0)
        return 3;
    int ok = transfer(fd, header, sizeof(header), 1) && transfer(fd, payload, bytes, 1);
    close(fd);
    return ok ? 0 : 6;
}

int main(int argc, char **argv)
{
    if (!setup())
        return 2;
    if (argc == 3 && argv[1][0])
        _exit(preview(argv[1], argv[2]));
    if (!load_instruments())
        return 2;
    info("ESEL %s ready", version());
    int fd = open("/dev/vport0p1", 2);
    if (fd < 0)
        return 3;
    Sample sample;
    while (transfer(fd, &sample, sizeof(sample), 0)) {
        if (sample.speed == UINT16_MAX)
            break;
        Frame header = render(sample);
        if (!transfer(fd, &header, sizeof(header), 1) || !transfer(fd, payload, header.size, 1))
            break;
    }
    close(fd);
    ((void **)tubes.pass)[0x70 / sizeof(void *)] = 0;
    reset_result(logo.result);
    reset_result(board.result);
    reset_result(status.result);
    reset_result(tabs.result);
    reset_result(sedan.result);
    reset_result(digital.result);
    reset_result(tubes.result);
    reset_result(car.result);
    release(engine);
    /* The process owns the GL surface. The isolated guest powers off next. */
    _exit(0);
}
