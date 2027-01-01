//go:build linux && arm64

// Runs as the navigation user in an isolated diagnostic guest.
package main

import (
	"encoding/binary"
	"fmt"
	"os"
	"os/exec"
	"syscall"
	"time"
)

func main() {
	fd, err := syscall.InotifyInit1(syscall.IN_NONBLOCK | syscall.IN_CLOEXEC)
	watches := map[int]string{}
	if err == nil {
		defer syscall.Close(fd)
		for _, file := range []string{"main_configuration.json", "common_configuration.json", "navcore_configuration.json", "maploader_configuration.json", "basemapinstall_configuration.json", "mapupdate_configuration.json"} {
			if wd, e := syscall.InotifyAddWatch(fd, "/opt/navigation/config/"+file, syscall.IN_OPEN); e == nil {
				watches[wd] = file
			}
		}
	}
	configCount := len(watches)
	if err == nil {
		if wd, e := syscall.InotifyAddWatch(fd, "/var/navdb/database/ROOT.NDS", syscall.IN_OPEN); e == nil {
			watches[wd] = "ROOT.NDS"
		}
	}
	fmt.Println("HERE config watches", configCount, "| ROOT.NDS watch", len(watches) > configCount)
	cmd := exec.Command("/opt/navigation/bin/navStartup")
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	if cmd.Start() != nil {
		fmt.Println("HERE launch failed")
		os.Exit(127)
	}
	// The diagnostic guest can report before navStartup exits.
	done := make(chan struct{})
	go func() {
		_ = cmd.Wait()
		close(done)
	}()
	tick := time.NewTicker(250 * time.Millisecond)
	stopped := false
	for len(watches) > 0 && !stopped {
		select {
		case <-done:
			stopped = true
		case <-tick.C:
		}
		var event [16]byte
		for {
			n, e := syscall.Read(fd, event[:])
			if e != nil || n != len(event) {
				break
			}
			wd := int(binary.LittleEndian.Uint32(event[:4]))
			if file, ok := watches[wd]; ok && binary.LittleEndian.Uint32(event[4:8])&syscall.IN_OPEN != 0 {
				// navStartup shares this output and can leave an unterminated line.
				fmt.Printf("\nHERE opened %s\n", file)
				delete(watches, wd)
			}
		}
	}
	tick.Stop()
	<-done
	status := cmd.ProcessState.Sys().(syscall.WaitStatus)
	if status.Signaled() {
		fmt.Println("HERE termination signal", int(status.Signal()))
		os.Exit(128 + int(status.Signal()))
	}
	fmt.Println("HERE normal exit", status.ExitStatus())
	os.Exit(status.ExitStatus())
}
