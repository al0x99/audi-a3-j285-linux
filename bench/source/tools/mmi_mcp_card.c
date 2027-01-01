/* P3853 display manager, inside the offline ARM64 graphics guest only.
 * Route the Exynos card selection to the sole virtio scanout. All device
 * capabilities, buffer allocations and atomic commits come from Linux. */
extern int open(const char *, int, ...);
extern int close(int);
extern int strcmp(const char *, const char *);
extern int drmSetClientCap(int, unsigned long, unsigned long);
extern void *eglGetProcAddress(const char *);
extern void abort(void);

enum { O_RDWR = 2, O_CLOEXEC = 02000000, DRM_CLIENT_CAP_UNIVERSAL_PLANES = 2 };

int drmOpen(const char *driver, const char *bus) {
    if (!driver || strcmp(driver, "exynos") || !bus || strcmp(bus, "platform:exynos-drm:00"))
        return -1;
    int fd = open("/dev/dri/card0", O_RDWR | O_CLOEXEC);
    /* virtio has a primary and a cursor plane. Neither is an overlay. */
    if (fd >= 0 && drmSetClientCap(fd, DRM_CLIENT_CAP_UNIVERSAL_PLANES, 1) != 0) {
        close(fd);
        return -1;
    }
    return fd;
}

/* The Mali library exports this GLES extension directly. GLVND uses EGL. */
void glEGLImageTargetTexture2DOES(unsigned target, void *image) {
    void (*import)(unsigned, void *) = eglGetProcAddress("glEGLImageTargetTexture2DOES");
    if (!import || import == glEGLImageTargetTexture2DOES)
        abort();
    import(target, image);
}

