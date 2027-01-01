//go:build linux && arm

// ARM32 client for the isolated preflight. Exits before ECD is started.
package main

import (
	"os"
	"syscall"
	"unsafe"
)

func check(ok bool) {
	if !ok {
		os.Exit(1)
	}
}

func probe(path string) {
	f, err := os.OpenFile(path, os.O_RDWR, 0)
	check(err == nil)
	defer f.Close()
	var msg [3]uint32
	invoke := func(cmd uintptr) syscall.Errno {
		_, _, e := syscall.Syscall(syscall.SYS_IOCTL, f.Fd(), cmd, uintptr(unsafe.Pointer(&msg)))
		return e
	}
	check(invoke(0x80046501) == 0 && msg[0] == 65536)
	data, err := syscall.Mmap(int(f.Fd()), 0, int(msg[0]), syscall.PROT_READ|syscall.PROT_WRITE, syscall.MAP_SHARED)
	check(err == nil)
	defer syscall.Munmap(data)
	check(invoke(0x6502) == 0)
	msg = [3]uint32{0, 0, 100}
	check(invoke(0x80046506) == 0 && msg[0] == 0 && msg[1] == 7)
	check(string(data[:7]) == "lab-rx\x00")
	check(invoke(0x40046507) == 0)
	check(invoke(0x40046507) == syscall.EINVAL)
	msg = [3]uint32{0, 0, 10}
	check(invoke(0x80046506) == syscall.ETIMEDOUT)
	check(invoke(0x6508) == 0)
}

func main() {
	probe("/dev/HiSIP_IPU1_to_MPU_Queue")
	probe("/dev/HiSIP_IPU2_to_MPU_Queue")
}
