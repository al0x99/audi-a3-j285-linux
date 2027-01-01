/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Keep the original fmaf and binary16 round trips independent in each lane. */
typedef void (*LabPixel8)(const float *p, __m256 wb, __m256 wc,
                          const BxtTexture *images, __m256 *out);

static inline __m256 lab_half8(__m256 x)
{
    return _mm256_cvtph_ps(_mm256_cvtps_ph(x, _MM_FROUND_TO_NEAREST_INT));
}

static inline __m256 lab_abs8(__m256 x)
{
    return _mm256_andnot_ps(_mm256_set1_ps(-0.0f), x);
}

static inline __m256 lab_saturate8(__m256 x)
{
    /* MAXPS selects the second argument for NaN and signed zero. */
    return _mm256_min_ps(_mm256_set1_ps(1.0f), _mm256_max_ps(x, _mm256_setzero_ps()));
}

#include "lab_kernels8.inc"
