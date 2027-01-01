/* Display-only adapter for the pinned P3853 ESEL ABI. The guest has no network
 * or host mounts. It gets numeric inputs from the bench over one virtio port.
 * The application, scenes and GPU driver run entirely inside this ARM64 VM. */
#pragma once
#include <stdint.h>
#include <stddef.h>

#define WIDTH 1920
#define HEIGHT 720
#define PIXEL_BYTES 4

/* Keep the guest independent of the host SDK and C++ runtime. */
__asm__(".text\n.global _start\n.type _start,%function\n_start:\n"
        "mov x29, xzr\nmov x30,xzr\nmov x5,x0\nldr x1,[sp]\nadd x2,sp,#8\nmov x6,sp\n"
        "adrp x0,main\nadd x0,x0,:lo12:main\nmov x3,xzr\nmov x4,xzr\nbl __libc_start_main\nbrk #0\n");
extern int printf(const char *, ...);
extern int fflush(void *);
extern void *fopen(const char *, const char *);
extern int fclose(void *);
extern unsigned long fread(void *, unsigned long, unsigned long, void *);
extern void *calloc(unsigned long, unsigned long);
extern void free(void *);
extern const char *version(void) asm("_ZN4esel7CEngine16getVersionStringEv");
#define info(...)                                                                                      \
    do {                                                                                               \
        printf(__VA_ARGS__);                                                                           \
        printf("\n");                                                                                  \
        fflush(0);                                                                                     \
    } while (0)

extern long read(int, void *, size_t);
extern long write(int, const void *, size_t);
extern int open(const char *, int, ...);
extern int close(int);
extern void *memcpy(void *, const void *, size_t);
extern void *memset(void *, int, size_t);
extern int compress2(unsigned char *, unsigned long *, const unsigned char *, unsigned long, int);
extern int strcmp(const char *, const char *);
extern _Noreturn void _exit(int);
extern void *eglGetDisplay(void *);
extern unsigned eglInitialize(void *, int *, int *);
extern unsigned eglChooseConfig(void *, const int *, void **, int, int *);
extern void *eglCreatePbufferSurface(void *, void *, const int *);
extern void *eglCreateContext(void *, void *, void *, const int *);
extern unsigned eglMakeCurrent(void *, void *, void *, void *);
extern unsigned eglGetError(void);
extern const unsigned char *glGetString(unsigned);
extern void glReadPixels(int, int, int, int, unsigned, unsigned, void *);
extern unsigned glGetError(void);

/* ESEL takes references to short std::string names and uses the ARM64
 * libstdc++ string ABI. No C++ objects are copied into another process. */
extern void frame_begin(void *) asm("_ZN4esel7CEngine10beginFrameEv");
extern void frame_end(void *) asm("_ZN4esel7CEngine8endFrameEv");
extern void frame_render(void *, void *) asm("_ZN4esel7CEngine6renderERKNS_10CRenderjobE");
extern unsigned frame_count(void *,
                            void *) asm("_ZN4esel7CEngine19getNumRenderedNodesERKNS_10CRenderjobE");
typedef struct {
    const char *data;
    unsigned long length;
    char buf[16];
} Name;
extern void *lookup(void *, const Name *,
                    void *) asm("_ZNK4esel15CProjectManager18getRenderjobByNameERKNSt7__cxx1112basic_"
                                "stringIcSt11char_traitsIcESaIcEEEPKNS_8CProjectE");
extern void *expression(void *, const Name *,
                        void *) asm("_ZNK4esel15CProjectManager19getExpressionByNameERKNSt7__"
                                    "cxx1112basic_stringIcSt11char_traitsIcESaIcEEEPKNS_8CProjectE");
extern void *pass_by_name(void *, const Name *,
                          void *) asm("_ZNK4esel15CProjectManager19getRenderpassByNameERKNSt7__"
                                      "cxx1112basic_stringIcSt11char_traitsIcESaIcEEEPKNS_8CProjectE");
extern int get_prop(void *, const char *, void **,
                    void **) asm("_ZNK4esel7IObject23getObjectPropertyByNameEPKcPPNS_"
                                 "19IPropertyDefinitionEPPNS_18CPropertyContainerE");
extern int field_offset(void *) asm("_ZNK4esel19IPropertyDefinition9getOffsetEv");
extern unsigned long strlen(const char *);
extern int get_pass_prop(void *, const char *, void **,
                         void **) asm("_ZNK4esel11CRenderpass23getObjectPropertyByNameEPKcPPNS_"
                                      "19IPropertyDefinitionEPPNS_18CPropertyContainerE");
extern void dirty(void *,
                  void *) asm("_ZN4esel18CPropertyContainer8setDirtyEPKNS_19IPropertyDefinitionE");
extern void m_platform(void *) asm("_ZN4esel9CPlatformC1Ev");
extern void w_params(void *) asm("_ZN4esel8Platform15WindowParameterC1Ev");
extern void c_params(void *) asm("_ZN4esel8Platform16ContextParameterC1Ev");
extern void *
new_window(void *,
           const void *) asm("_ZN4esel9CPlatform12createWindowERKNS_8Platform15WindowParameterE");
extern void *
new_context(void *,
            const void *) asm("_ZN4esel9CPlatform13createContextERKNS_8Platform16ContextParameterE");
extern void w_handle(void *, void *) asm("_ZN4esel15CExternalWindow18updateWindowHandleEPv");
extern void w_back(void *, void *) asm("_ZN4esel15CExternalWindow22updateBackbufferHandleEPv");
extern void w_resize(void *, unsigned, unsigned) asm("_ZN4esel15CExternalWindow6resizeEjj");
extern void reset_result(void *) asm("_ZN4esel8data_mgt12CAssetReader7CResultD1Ev");
extern void reader_init(void *) asm("_ZN4esel8data_mgt15CAssetReaderIAAC1Ev");
extern void reader_destroy(void *) asm("_ZN4esel8data_mgt15CAssetReaderIAAD1Ev");
extern void cfg(void *) asm("_ZN4esel13SEngineConfigC1Ev");
extern void *instance(void) asm("_ZN4esel7CEngine8instanceEv");
extern int init(void *, const void *) asm("_ZN4esel7CEngine4initERKNS_13SEngineConfigE");
extern void release(void *) asm("_ZN4esel7CEngine7releaseEv");
extern int readscene(void *, void *, const void *, unsigned, void **,
                     const void *) asm("_ZN4esel8data_mgt15CAssetReaderIAA4readEPNS_7CEngineEPKhjRPNS0_"
                                       "12CAssetReader7CResultERKNS6_8SOptionsE");
extern void *register_project(void *,
                              const char *) asm("_ZN4esel15CProjectManager15registerProjectEPKc");

extern void glBindFramebuffer(unsigned, unsigned);
