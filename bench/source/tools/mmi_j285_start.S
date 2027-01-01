/* Multiboot v1 trampoline for the local 0088 ELF. QEMU places the module
 * past the kernel. Staging both high avoids overwriting the executing
 * option ROM, and leaves room for all eMMCboot segments in low memory. */
.section .text
.code32
.balign 4
.long 0x1badb002, 3, -(0x1badb002 + 3)
.global _start
_start:
    cli
    cld
    cmp $0x2badb002, %eax
    jne stop
    /* The original PT_LOAD covers QEMU's boot info and E820 map.
     * Command line and module list already reside with the high image. */
    mov %ebx, %esi
    mov $boot_info, %edi
    mov $116, %ecx
    rep movsb
    mov $boot_info, %ebx
    testl $0x40, (%ebx)
    jz load
    mov 44(%ebx), %ecx
    cmp $4096, %ecx
    ja stop
    mov 48(%ebx), %esi
    mov $map_info, %edi
    mov %edi, 48(%ebx)
    rep movsb
load:
#ifdef J285_APOLLO
    /* SeaBIOS selects an eMMC at RCA 1. The 0088 board support package
     * expects it already selected at 0x55aa on the Apollo Lake controller.
     * Only use this optional setup in the private emulator, before handoff. */
    mov $0xcf8, %dx
    mov $0x8000e000, %eax
    outl %eax, %dx
    mov $0xcfc, %dx
    inl %dx, %eax
    cmp $0x5acc8086, %eax
    jne stop
    mov $0xcf8, %dx
    mov $0x8000e010, %eax
    outl %eax, %dx
    mov $0xcfc, %dx
    inl %dx, %eax
    and $-16, %eax
    jz stop
    mov %eax, %edi
    movl $-1, 0x30(%edi)
    movl $0, 0x08(%edi)
    movl $0x07000000, 0x0c(%edi)
    movl $-1, 0x30(%edi)
    movl $0x55aa0000, 0x08(%edi)
    movl $0x031a0000, 0x0c(%edi)
    movl $-1, 0x30(%edi)
    movl $0x55aa0000, 0x08(%edi)
    movl $0x071b0000, 0x0c(%edi)
    movl $-1, 0x30(%edi)
    mov $0xcf8, %dx
    xor %eax, %eax
    outl %eax, %dx
#endif
    /* Copy the original file-backed bytes, clear BSS and enter the ELF. */
    mov $kernel, %esi
    xor %edi, %edi
    mov $0x9080, %ecx
    rep movsb
    xor %eax, %eax
    mov $(0x11af0 - 0x9080), %ecx
    rep stosb
    mov $0x2badb002, %eax
    mov $0x403f, %ecx
    jmp *%ecx
stop:
    hlt
    jmp stop
.balign 16
kernel:
.incbin "stage.elf", 0, 0x9080

.section .bss
.balign 16
boot_info:
.space 128
map_info:
.space 4096
