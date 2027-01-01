/* Synthetic dual-display stimulus. Planar 1920x1080 YUV420p, limited range.
 * The caller supplies the presentation clock. No device or network access. */
#include <stdio.h>
#include <string.h>
#include <unistd.h>

enum { W = 1920, H = 1080, Y_SIZE = W * H, MAX_FRAMES = 216000 };
typedef struct { unsigned char y, u, v; } Color;
static const Color black = {16, 128, 128}, white = {235, 128, 128};
static const Color field = {29, 134, 124}, dim = {56, 134, 124};
static const Color accent[] = {{171, 154, 38}, {175, 45, 168}};
static unsigned char pixels[Y_SIZE * 3 / 2];

/* All rectangles have even coordinates and extents for chroma alignment. */
static void rect(int x, int y, int w, int h, Color c)
{
    for (int j = y; j < y + h; j++)
        memset(pixels + j * W + x, c.y, w);
    for (int j = y / 2; j < (y + h) / 2; j++) {
        int offset = Y_SIZE + j * (W / 2) + x / 2;
        memset(pixels + offset, c.u, w / 2);
        memset(pixels + offset + Y_SIZE / 4, c.v, w / 2);
    }
}

static void digit(int x, int n, Color c)
{
    static const unsigned masks[] = {0x3f, 6, 0x5b, 0x4f, 0x66, 0x6d, 0x7d, 7, 0x7f, 0x6f};
    static const int segments[][4] = {
        {12,0,72,12}, {84,12,12,72}, {84,96,12,72}, {12,168,72,12},
        {0,96,12,72}, {0,12,12,72}, {12,84,72,12}
    };
    for (int i = 0; i < 7; i++) {
        const int *s = segments[i];
        rect(x + s[0], 450 + s[1], s[2], s[3], masks[n] & (1u << i) ? c : dim);
    }
}

static void background(int id)
{
    int x = id ? 190 : 0;
    rect(0, 0, W, H, black);
    rect(x, 180, W - 2 * x, 720, accent[id]);
    rect(x + 4, 184, W - 2 * x - 8, 712, field);
    digit(382, id + 1, accent[id]);
    rect(542, 450, 4, 180, accent[id]);
    for (int i = 0; i < 16; i++)
        rect(384 + 72 * i, 320, 72, 32, (Color){16 + i * 14, 128, 128});
}

static void render(int id, int seq)
{
    /* Two ID bits followed by the 18-bit sequence, most significant bit first. */
    unsigned word = ((unsigned)(id + 1) << 18) | (unsigned)seq;
    for (int i = 0; i < 20; i++)
        rect(384 + i * 58, 232, 50, 52, word & (1u << (19 - i)) ? white : black);
    int number = seq;
    for (int i = 0; i < 6; i++, number /= 10)
        digit(1440 - i * 164, number % 10, white);
    for (int y = 236; y <= 844; y += 304)
        rect(256, y - 32, 64, 64, (seq ^ id) & 1 ? white : black);
    /* A moving feature independent of the counter pixels. */
    rect(384, 754, 1152, 60, dim);
    int phase = seq % 72;
    rect(384 + 16 * (id ? 71 - phase : phase), 754, 16, 60, accent[id]);
}

int main(int argc, char **argv)
{
    if (argc != 3 || (strcmp(argv[1], "A") && strcmp(argv[1], "B")) || isatty(STDOUT_FILENO)) {
        fputs("Usage: aura-signals A|B FRAMES > output.yuv\n", stderr);
        return 2;
    }
    int frames = 0;
    for (const char *p = argv[2]; *p; p++) {
        if (*p < '0' || *p > '9')
            return 2;
        frames = frames * 10 + (*p - '0');
        if (frames > MAX_FRAMES)
            return 2;
    }
    if (!frames)
        return 2;
    int id = argv[1][0] == 'B';
    background(id);
    for (int i = 0; i < frames; i++) {
        render(id, i);
        if (fwrite(pixels, 1, sizeof pixels, stdout) != sizeof pixels)
            return 1;
    }
    return fflush(stdout) == EOF;
}
