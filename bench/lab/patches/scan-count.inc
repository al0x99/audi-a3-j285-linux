/* SPDX-License-Identifier: GPL-2.0-or-later */
/* The DMA path has already unpacked A1 into a contiguous BGRX buffer.
 * Only RGB participates in these two tests. CRCs still cover all four bytes. */
typedef struct {
    unsigned different;
    bool changed;
} LabScanCount;

#if defined(__x86_64__) || defined(__i386__)
__attribute__((target("avx2")))
static LabScanCount lab_scan_avx2(const uint8_t *src, const uint8_t *prev,
                                  unsigned pixels, uint32_t initial)
{
    const __m256i mask = _mm256_set1_epi32(0xffffff);
    const __m256i first = _mm256_set1_epi32(initial & 0xffffff);
    __m256i equal = _mm256_setzero_si256();
    __m256i delta = _mm256_setzero_si256();
    unsigned left = pixels;

    /* Include pixel zero for the previous-frame test. It matches itself
     * in the spatial count. Subtracting each equality mask adds one per
     * match. OR keeps every changed bit until the final RGB mask. */
    while (left >= 8) {
        __m256i v = _mm256_loadu_si256((const __m256i_u *)src);
        __m256i rgb = _mm256_and_si256(v, mask);
        equal = _mm256_sub_epi32(equal, _mm256_cmpeq_epi32(rgb, first));
        if (prev) {
            __m256i old = _mm256_loadu_si256((const __m256i_u *)prev);
            delta = _mm256_or_si256(delta, _mm256_xor_si256(v, old));
            prev += 32;
        }
        src += 32;
        left -= 8;
    }

    LabScanCount result = {
        .different = pixels - left,
        .changed = !_mm256_testz_si256(delta, mask),
    };
    uint32_t lanes[8];
    _mm256_storeu_si256((__m256i_u *)lanes, equal);
    for (unsigned i = 0; i < 8; ++i) {
        result.different -= lanes[i];
    }
    for (unsigned i = 0; i < left; ++i) {
        uint32_t v, old;
        memcpy(&v, src + 4 * i, sizeof(v));
        result.different += ((v ^ initial) & 0xffffff) != 0;
        if (prev) {
            memcpy(&old, prev + 4 * i, sizeof(old));
            result.changed |= ((v ^ old) & 0xffffff) != 0;
        }
    }
    return result;
}
#endif

static bool lab_scan_try(const void *src, const void *prev, unsigned pixels,
                         uint32_t initial, LabScanCount *result)
{
#if defined(__x86_64__) || defined(__i386__)
    if (__builtin_cpu_supports("avx2")) {
        *result = lab_scan_avx2(src, prev, pixels, initial);
        return true;
    }
#endif
    return false;
}

static bool lab_scan_sample(uint64_t scans)
{
    return scans <= 2 || !(scans % 1024);
}

static void lab_scan_report(unsigned mode, uint64_t scans, uint32_t frame,
                            const LabScanCount *simd, unsigned different,
                            bool changed, int64_t avx2_us)
{
    if (mode == 1 && simd &&
        (different != simd->different || changed != simd->changed)) {
        fprintf(stderr, "APL scancount mode=1 scans=%" PRIu64 " frame=%u"
                " result=mismatch different=%u changed=%d"
                " avx2_different=%u avx2_changed=%d\n",
                scans, frame, different, changed,
                simd->different, simd->changed);
    } else if (lab_scan_sample(scans)) {
        const char *result = !simd ? "scalar-fallback" :
                             mode == 1 ? "avx2-verified" : "avx2-used";
        fprintf(stderr, "APL scancount mode=%u scans=%" PRIu64 " frame=%u"
                " result=%s different=%u changed=%d avx2_us=%" PRId64 "\n",
                mode, scans, frame, result, different, changed, avx2_us);
    }
}
